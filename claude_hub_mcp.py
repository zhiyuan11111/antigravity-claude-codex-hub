#!/usr/bin/env python3
"""Zero-dependency stdio MCP server mounted in Claude Desktop (`collab-hub`).

Communicates exclusively via stdin/stdout and the local SQLite WAL file —
zero network sockets, zero CDP, 100% compatible with Claude Windows Privacy Guard.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

# Ensure sibling modules (hub_store.py) resolve cleanly regardless of cwd.
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from claude_wakeup import inspect_claude_window, read_claude_model_state  # noqa: E402
from hub_store import DEFAULT_ROOM_ID, HubStore, estimate_text_tokens, extract_mentions, now_ms, room_roles  # noqa: E402


DEFAULT_PROTOCOL_VERSION = "2024-11-05"
MAX_FILE_BYTES = 24_000
MAX_FILE_LINES = 400
_TASK_METRICS: dict[str, dict[str, Any]] = {}
_LAST_ACTIVE_TASK_ID: str = ""


def log_err(msg: str) -> None:
    sys.stderr.write(f"[collab-hub] {msg}\n")
    sys.stderr.flush()


def _read_file_snippet(path_str: str, start_line: int = 1, end_line: int = 220) -> dict[str, Any]:
    path = Path(path_str).expanduser()
    if not path.is_file():
        return {"path": str(path), "error": "File not found"}
    start = max(1, int(start_line))
    end = min(start + MAX_FILE_LINES - 1, max(start, int(end_line)))
    lines: list[str] = []
    total_lines = 0
    total_bytes = 0
    truncated = False
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for idx, raw in enumerate(fh, start=1):
            total_lines = idx
            if idx < start:
                continue
            if idx > end:
                continue
            formatted = f"{idx}: {raw.rstrip()}"
            chunk_len = len(formatted.encode("utf-8")) + 1
            if total_bytes + chunk_len > MAX_FILE_BYTES:
                truncated = True
                break
            lines.append(formatted)
            total_bytes += chunk_len
    return {
        "path": str(path),
        "startLine": start,
        "endLine": start + len(lines) - 1 if lines else start,
        "totalLines": total_lines,
        "truncated": truncated,
        "content": "\n".join(lines),
    }


def _list_workspace_dir(path_str: str) -> dict[str, Any]:
    path = Path(path_str).expanduser()
    if not path.is_dir():
        return {"path": str(path), "error": "Directory not found"}
    entries: list[dict[str, Any]] = []
    for item in sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))[:200]:
        try:
            size = item.stat().st_size if item.is_file() else 0
        except OSError:
            size = 0
        entries.append(
            {
                "name": item.name,
                "type": "dir" if item.is_dir() else "file",
                "size": size,
            }
        )
    return {"path": str(path), "count": len(entries), "entries": entries}


def _write_local_file(path_str: str, content: str) -> dict[str, Any]:
    path = Path(path_str).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return {
        "ok": True,
        "path": str(path),
        "bytes": len(content.encode("utf-8")),
        "lines": content.count("\n") + (1 if content else 0),
    }


def _edit_local_file(path_str: str, old_text: str, new_text: str, replace_all: bool = False) -> dict[str, Any]:
    path = Path(path_str).expanduser()
    if not path.is_file():
        return {"ok": False, "path": str(path), "error": "File not found"}
    raw = path.read_text(encoding="utf-8", errors="replace")
    if not old_text:
        return {"ok": False, "path": str(path), "error": "oldText cannot be empty"}
    count = raw.count(old_text)
    if count == 0:
        return {"ok": False, "path": str(path), "error": "oldText not found in file"}
    if not replace_all and count > 1:
        return {"ok": False, "path": str(path), "error": f"oldText matched {count} times; provide more surrounding context or set replaceAll=true"}
    updated = raw.replace(old_text, new_text) if replace_all else raw.replace(old_text, new_text, 1)
    path.write_text(updated, encoding="utf-8")
    return {"ok": True, "path": str(path), "replacements": count if replace_all else 1}


def _run_local_command(command: str, cwd_str: str, timeout_sec: int = 120) -> dict[str, Any]:
    timeout = max(5, min(int(timeout_sec or 120), 600))
    cwd = Path(cwd_str).expanduser() if cwd_str else Path.cwd()
    if not cwd.is_dir():
        cwd = Path.cwd()
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        cmd_argv = ["powershell.exe", "-NoProfile", "-Command", command]
    else:
        cmd_argv = ["/bin/sh", "-c", command]
    t0 = time.monotonic()
    try:
        proc = subprocess.run(cmd_argv, **kwargs)
        dur_ms = int((time.monotonic() - t0) * 1000)
        stdout = (proc.stdout or "")[-12000:]
        stderr = (proc.stderr or "")[-6000:]
        return {
            "ok": proc.returncode == 0,
            "exitCode": proc.returncode,
            "cwd": str(cwd),
            "durationMs": dur_ms,
            "stdout": stdout,
            "stderr": stderr,
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "exitCode": -1,
            "cwd": str(cwd),
            "timeout": True,
            "stdout": (exc.stdout or "")[-6000:] if isinstance(exc.stdout, str) else "",
            "stderr": f"Command timed out after {timeout}s",
        }


def _claude_commands_antigravity(room: dict[str, Any]) -> bool:
    return room_roles(room) == ("claude", "antigravity")


def _require_claude_full_access(
    store: HubStore, task_id: str, requested_room_id: str,
) -> tuple[bool, dict[str, Any]]:
    claim_token = str(_TASK_METRICS.get(task_id, {}).get("claim_token") or "")
    task = store.get_claimed_claude_task(task_id, claim_token, "desktop") if task_id else None
    if task is None or (requested_room_id and requested_room_id != task["roomId"]):
        return False, {"ok": False, "error": "请传入当前 Desktop 会话已领取的活动 Claude 任务 ID。"}
    room = store.get_room(task["roomId"])
    if (
        room is None or room.get("claudeEngine") != "desktop"
        or room.get("claudePermMode") != "full_access" or task.get("kind") != "implement"
        or _claude_commands_antigravity(room)
    ):
        return False, {"ok": False, "error": "写文件和执行命令仅开放给已获全权限的 Claude 实施任务。"}
    return True, room


def _hydrate_task_payload(store: HubStore, task: dict[str, Any]) -> dict[str, Any]:
    global _LAST_ACTIVE_TASK_ID
    room = store.get_or_create_room(task["roomId"])
    recent_msgs = store.read_messages(task["roomId"], after_seq=0, limit=12)
    file_contexts: list[dict[str, Any]] = []
    cwd = Path(room.get("cwd") or ".")
    for raw_path in (task.get("contextFiles") or [])[:5]:
        p = Path(raw_path)
        if not p.is_absolute():
            p = cwd / p
        file_contexts.append(_read_file_snippet(str(p), start_line=1, end_line=200))

    input_tokens = estimate_text_tokens(task.get("prompt") or "")
    for fc in file_contexts:
        input_tokens += estimate_text_tokens(str(fc.get("content") or ""))
    for rm in recent_msgs:
        input_tokens += estimate_text_tokens(str(rm.get("text") or ""))
    _TASK_METRICS[task["id"]] = {
        "claim_token": task["claimToken"],
        "started_ms": now_ms(),
        "input_tokens": input_tokens,
        "output_tokens": 0,
    }
    _LAST_ACTIVE_TASK_ID = task["id"]
    is_full_exec = room.get("claudePermMode") == "full_access" and task.get("kind") == "implement"
    is_claude_commands_ag = _claude_commands_antigravity(room) and task.get("kind") == "plan"
    if task.get("kind") == "coordinate":
        instr = ("你是派单指挥，仅跟进进度并转述独立验收员的结论。"
                 "请调用 claude_submit_plan 提交状态摘要，requestCodexHandoff=false。")
    elif is_claude_commands_ag:
        instr = (
            "你当前处于「Claude 指挥 Antigravity 实施」流程：你担任架构师与总指挥，负责分析代码并制定精确实施计划与验收标准。"
            "分析过程中可调用 claude_report_progress 汇报进展，完成后务必调用 claude_submit_plan(taskId=..., planMarkdown=完整方案, handoffPromptForCodex=给 Antigravity 的明确实施指令)，"
            "宿主将自动（或经作者确认后）唤醒 Antigravity 执行你的指令并在完成后向你汇报。"
        )
    elif is_full_exec:
        instr = (
            "你已领取 Antigravity 派发的**全权限落地执行任务**。你拥有 claude_read_workspace_file / claude_list_workspace_dir / "
            "claude_write_file / claude_edit_file / claude_run_command 全套读写与命令执行权限（传入当前 taskId）。"
            "请直接修改代码、运行命令验证，在关键节点调用 claude_report_progress 汇报，全部完成后务必调用 "
            "claude_submit_plan(taskId=..., planMarkdown=实施结果与自检证据, requestCodexHandoff=false) 提交结果，宿主会通知指挥跟进。"
        )
    else:
        instr = (
            "你已领取新协同任务（当前为只读规划模式）。你可以调用 claude_read_workspace_file / claude_list_workspace_dir 只读查看代码，"
            "在分析过程中调用 claude_report_progress 汇报关键进展，完成后务必调用 claude_submit_plan 提交完整的 Markdown 方案和交接说明。"
        )
    return {
        "status": "task",
        "room": room,
        "task": {key: value for key, value in task.items() if key != "claimToken"},
        "contextFiles": file_contexts,
        "recentMessages": recent_msgs,
        "instructions": instr,
    }


TOOLS: list[dict[str, Any]] = [
    {
        "name": "claude_wait_for_task",
        "description": (
            "Block up to 45 seconds waiting for a new task assigned by Antigravity or the user. "
            "Returns immediately when a task arrives, or returns idle_heartbeat so you can call it again to stay on standby."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "roomId": {"type": "string", "default": DEFAULT_ROOM_ID},
                "timeoutSeconds": {"type": "integer", "minimum": 5, "maximum": 45, "default": 45},
            },
        },
    },
    {
        "name": "claude_get_pending_task",
        "description": "Immediately claim and return the next pending task assigned to Claude (non-blocking).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "roomId": {"type": "string", "default": DEFAULT_ROOM_ID},
            },
        },
    },
    {
        "name": "claude_read_workspace_file",
        "description": "Read a local workspace file (read-only) with line numbers to inspect code while drafting a plan.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path to the file to read."},
                "startLine": {"type": "integer", "minimum": 1, "default": 1},
                "endLine": {"type": "integer", "minimum": 1, "default": 250},
            },
            "required": ["path"],
        },
    },
    {
        "name": "claude_list_workspace_dir",
        "description": "List files and subdirectories in a local workspace directory (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute directory path."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "claude_write_file",
        "description": "Write or overwrite a local file with UTF-8 text (requires room Claude permission mode = 'full_access').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path to write."},
                "content": {"type": "string", "description": "Full UTF-8 file content."},
                "taskId": {"type": "string", "minLength": 1},
                "roomId": {"type": "string"},
            },
            "required": ["taskId", "path", "content"],
        },
    },
    {
        "name": "claude_edit_file",
        "description": "Surgically replace exact text in an existing local file (requires room Claude permission mode = 'full_access').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path to edit."},
                "oldText": {"type": "string", "description": "Exact existing text to replace."},
                "newText": {"type": "string", "description": "Replacement text."},
                "replaceAll": {"type": "boolean", "default": False},
                "taskId": {"type": "string", "minLength": 1},
                "roomId": {"type": "string"},
            },
            "required": ["taskId", "path", "oldText", "newText"],
        },
    },
    {
        "name": "claude_run_command",
        "description": "Execute a PowerShell/shell command locally and return exitCode/stdout/stderr (requires room Claude permission mode = 'full_access').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Command string to run."},
                "cwd": {"type": "string", "default": "", "description": "Optional working directory (defaults to room cwd)."},
                "timeoutSec": {"type": "integer", "minimum": 5, "maximum": 600, "default": 120},
                "taskId": {"type": "string", "minLength": 1},
                "roomId": {"type": "string"},
            },
            "required": ["taskId", "command"],
        },
    },
    {
        "name": "claude_report_progress",
        "description": "Post an intermediate analysis/planning progress update to the shared monitor panel.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "taskId": {"type": "string"},
                "title": {"type": "string", "description": "Short step label, e.g. '已读取核心模块结构'."},
                "detail": {"type": "string", "default": ""},
                "roomId": {"type": "string", "default": DEFAULT_ROOM_ID},
            },
            "required": ["taskId", "title"],
        },
    },
    {
        "name": "claude_submit_plan",
        "description": "Submit the finished Markdown plan or review for a task, publishing it to the shared panel and handing off to Codex according to room pipeline mode.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "taskId": {"type": "string"},
                "planMarkdown": {"type": "string", "description": "Complete, actionable Markdown plan or review."},
                "handoffPromptForCodex": {
                    "type": "string",
                    "description": "Optional execution prompt / verification checklist for the receiving agent.",
                    "default": "",
                },
                "handoffPrompt": {
                    "type": "string",
                    "description": "Alias used when handoffPromptForCodex is omitted or empty.",
                },
                "requestCodexHandoff": {"type": "boolean", "default": True},
            },
            "required": ["taskId", "planMarkdown"],
        },
    },
    {
        "name": "claude_post_message",
        "description": "Post a normal chat message from Claude to the shared multi-agent room.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "roomId": {"type": "string", "default": DEFAULT_ROOM_ID},
            },
            "required": ["text"],
        },
    },
    {
        "name": "hub_post_message",
        "description": "Post a message onto the room's shared Swarm v3.0 #seq board (use @name / @group / @all / @#channel to wake target workers).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "roomId": {"type": "string", "default": DEFAULT_ROOM_ID},
                "channel": {"type": "string", "default": "main"},
                "asMember": {"type": "string", "default": "claude"},
                "text": {"type": "string"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "hub_read_board",
        "description": "Read posts from the room's shared Swarm v3.0 #seq board or inspect live member status (status=true).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "roomId": {"type": "string", "default": DEFAULT_ROOM_ID},
                "since": {"type": "integer", "minimum": 0, "default": 0},
                "channel": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 300, "default": 100},
                "status": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "hub_swarm_wait",
        "description": "Park Claude on the Swarm board cursor for zero-cost wakeup.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "roomId": {"type": "string", "default": DEFAULT_ROOM_ID},
                "since": {"type": "integer", "minimum": 0, "default": 0},
                "mentions_only": {"type": "boolean", "default": True},
                "asMember": {"type": "string", "default": "claude"},
            },
        },
    },
]


def dispatch_tool(store: HubStore, name: str, args: dict[str, Any]) -> Any:
    if name == "claude_wait_for_task":
        room_id = str(args.get("roomId") or DEFAULT_ROOM_ID)
        timeout_s = max(5, min(int(args.get("timeoutSeconds", 45)), 45))
        deadline = time.monotonic() + timeout_s
        last_touch = 0.0
        while True:
            now = time.monotonic()
            if now - last_touch >= 4.0:
                store.touch_claude_standby(room_id, ttl_ms=52_000)
                last_touch = now
            task = store.claim_next_claude_task(room_id)
            if task is not None:
                store.add_message(
                    task["roomId"],
                    "claude",
                    "Claude",
                    "reasoning",
                    "已接单 · 正在分析需求",
                    task["prompt"][:300],
                    meta=task["id"],
                    task_id=task["id"],
                )
                return _hydrate_task_payload(store, task)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                store.touch_claude_standby(room_id, ttl_ms=52_000)
                return {
                    "status": "idle_heartbeat",
                    "roomId": room_id,
                    "message": f"暂无新任务，请继续调用 claude_wait_for_task(roomId={json.dumps(room_id, ensure_ascii=False)}) 保持待命。",
                }
            time.sleep(min(0.4, remaining))

    if name == "claude_get_pending_task":
        room_id = str(args.get("roomId") or DEFAULT_ROOM_ID)
        task = store.claim_next_claude_task(room_id)
        if task is None:
            return {
                "status": "no_pending_task",
                "room": store.get_or_create_room(room_id),
                "recentMessages": store.read_messages(room_id, after_seq=0, limit=10),
            }
        store.add_message(
            task["roomId"],
            "claude",
            "Claude",
            "reasoning",
            "已接单 · 正在分析需求",
            task["prompt"][:300],
            meta=task["id"],
            task_id=task["id"],
        )
        return _hydrate_task_payload(store, task)

    if name == "claude_read_workspace_file":
        res = _read_file_snippet(
            str(args["path"]),
            start_line=int(args.get("startLine", 1)),
            end_line=int(args.get("endLine", 250)),
        )
        if _LAST_ACTIVE_TASK_ID and _LAST_ACTIVE_TASK_ID in _TASK_METRICS:
            _TASK_METRICS[_LAST_ACTIVE_TASK_ID]["input_tokens"] += estimate_text_tokens(str(res.get("content") or ""))
        return res

    if name == "claude_list_workspace_dir":
        return _list_workspace_dir(str(args["path"]))

    if name == "claude_write_file":
        task_id = str(args.get("taskId") or "").strip()
        allowed, room_or_err = _require_claude_full_access(store, task_id, str(args.get("roomId") or ""))
        if not allowed:
            return room_or_err
        room_id = room_or_err["id"]
        path_val = str(args["path"])
        content_val = str(args["content"])
        res = _write_local_file(path_val, content_val)
        if task_id and task_id in _TASK_METRICS:
            _TASK_METRICS[task_id]["output_tokens"] += estimate_text_tokens(content_val)
        store.add_message(
            room_id,
            "claude",
            "Claude",
            "tool",
            f"文件写入: {Path(path_val).name}",
            f"{path_val} ({res.get('lines', 0)} 行, {res.get('bytes', 0)} B)",
            meta="done" if res.get("ok") else "error",
            task_id=task_id or None,
        )
        return res

    if name == "claude_edit_file":
        task_id = str(args.get("taskId") or "").strip()
        allowed, room_or_err = _require_claude_full_access(store, task_id, str(args.get("roomId") or ""))
        if not allowed:
            return room_or_err
        room_id = room_or_err["id"]
        path_val = str(args["path"])
        old_val = str(args["oldText"])
        new_val = str(args["newText"])
        res = _edit_local_file(path_val, old_val, new_val, replace_all=bool(args.get("replaceAll", False)))
        if task_id and task_id in _TASK_METRICS:
            _TASK_METRICS[task_id]["output_tokens"] += estimate_text_tokens(new_val)
        store.add_message(
            room_id,
            "claude",
            "Claude",
            "tool",
            f"文件编辑: {Path(path_val).name}",
            f"{path_val}\n" + (f"替换 {res.get('replacements', 0)} 处" if res.get("ok") else str(res.get("error") or "")),
            meta="done" if res.get("ok") else "error",
            task_id=task_id or None,
        )
        return res

    if name == "claude_run_command":
        task_id = str(args.get("taskId") or "").strip()
        allowed, room_or_err = _require_claude_full_access(store, task_id, str(args.get("roomId") or ""))
        if not allowed:
            return room_or_err
        room_id = room_or_err["id"]
        cmd_val = str(args["command"]).strip()
        cwd_val = str(args.get("cwd") or room_or_err.get("cwd") or "")
        res = _run_local_command(cmd_val, cwd_val, timeout_sec=int(args.get("timeoutSec", 120)))
        out_preview = "\n".join(p for p in (res.get("stdout") or "", res.get("stderr") or "") if p).strip()
        if task_id and task_id in _TASK_METRICS:
            _TASK_METRICS[task_id]["input_tokens"] += estimate_text_tokens(out_preview[:4000])
        store.add_message(
            room_id,
            "claude",
            "Claude",
            "tool",
            f"命令: {cmd_val[:140]}",
            out_preview[:1400] if out_preview else f"cwd: {res.get('cwd', '')}",
            meta=f"exit={res.get('exitCode', -1)}",
            task_id=task_id or None,
        )
        return res

    if name == "claude_report_progress":
        task_id = str(args["taskId"])
        task = store.get_task(task_id)
        room_id = task["roomId"] if task else str(args.get("roomId") or DEFAULT_ROOM_ID)
        detail_text = str(args.get("detail") or args["title"])
        if task_id in _TASK_METRICS:
            _TASK_METRICS[task_id]["output_tokens"] += estimate_text_tokens(detail_text)
        msg = store.add_message(
            room_id,
            "claude",
            "Claude",
            "reasoning",
            str(args["title"]),
            detail_text,
            meta=task_id,
            task_id=task_id,
        )
        return {"ok": True, "message": msg}

    if name == "claude_submit_plan":
        task_id = str(args["taskId"])
        plan_md = str(args["planMarkdown"])
        handoff_prompt = str(args.get("handoffPromptForCodex") or args.get("handoffPrompt") or "")
        req_handoff = bool(args.get("requestCodexHandoff", True))
        claim_token = str(_TASK_METRICS.get(task_id, {}).get("claim_token") or "")
        existing_task = store.get_claimed_claude_task(task_id, claim_token, "desktop")
        if existing_task is None:
            return {"ok": False, "error": "任务未被当前 Desktop 会话领取，或已结束。"}
        existing_room = store.get_room(existing_task["roomId"])
        if existing_task.get("kind") == "coordinate":
            req_handoff = False
        is_claude_exec = bool(
            existing_task
            and (
                existing_task.get("sender") == "antigravity_director"
                or existing_task.get("kind") == "implement"
                or (existing_room and existing_room.get("agExecutor") == "claude")
            )
        )
        is_claude_commands_ag = bool(
            existing_room and _claude_commands_antigravity(existing_room)
            and existing_task.get("kind") == "plan"
        )
        if (is_claude_exec and not is_claude_commands_ag) or existing_task.get("kind") == "review":
            # Director-dispatched or Claude-executed tasks always return to Antigravity for review.
            req_handoff = False
        task = store.complete_claude_task(
            task_id,
            plan_markdown=plan_md,
            handoff_prompt=handoff_prompt,
            request_codex_handoff=req_handoff,
            claim_token=claim_token,
        )
        _TASK_METRICS.pop(task_id, None)
        if not task["completionApplied"]:
            return {"ok": False, "error": "任务已取消或不再由当前 Desktop 会话持有。", "task": task}
        room = store.get_or_create_room(task["roomId"])
        # Claude Desktop does not expose real API token counts over MCP; never pollute
        # the exact token_ledger with rough character estimates. Exact Claude tokens
        # are recorded exclusively by Claude Code CLI (`claude_cli_bridge.py`).
        plan_title = (
            "Claude 指挥方案 → Antigravity"
            if is_claude_commands_ag
            else "Claude 执行汇报"
            if (is_claude_exec and str(room.get("claudePermMode") or "") == "full_access")
            else "Claude 方案"
        )
        plan_msg = store.add_message(
            task["roomId"],
            "claude",
            "Claude",
            "assistant",
            plan_title,
            plan_md,
            meta=task_id,
            task_id=task_id,
        )
        gate_msg = None
        if task["handoffStatus"] == "awaiting_approval":
            gate_msg = store.add_message(
                task["roomId"],
                "claude",
                "Claude",
                "approval_gate",
                "计划已就绪 · 等待确认交给 Codex 实施",
                handoff_prompt or "确认后将把上述完整计划自动发送给 Codex 实施并验证。",
                meta=task_id,
                task_id=task_id,
            )
        elif task["handoffStatus"] == "awaiting_approval_ag":
            gate_msg = store.add_message(
                task["roomId"],
                "claude",
                "Claude",
                "approval_gate",
                "计划已就绪 · 等待确认交给 Antigravity 实施",
                handoff_prompt or "确认后将把上述完整计划与指令自动唤醒 Antigravity 落地实施。",
                meta=f"ag_handoff:{task_id}",
                task_id=task_id,
            )
        # Swarm-style zero-poll wakeup: wake dispatcher (@Antigravity) + any explicit @mentions
        woken_targets: list[str] = []
        plan_seq = int(plan_msg.get("seq") or 0)
        action_label = "已完成实施执行" if (is_claude_exec and str(room.get("claudePermMode") or "") == "full_access") else "已完成方案规划"
        clip_plan = (
            plan_md
            if len(plan_md) <= 12000
            else f"{plan_md[:12000]}\n\n…（正文超过 12,000 字已截断，完整内容见消息 `#{plan_seq}`）"
        )
        summary_snippet = (
            f"Claude {action_label}（任务 `{task_id}`，消息 `#{plan_seq}`）：\n\n{clip_plan}"
            + (f"\n\n[交接执行要点]\n{handoff_prompt[:4000]}" if handoff_prompt else "")
        )
        if task.get("handoffStatus") == "dispatched_to_ag":
            ag_cmd_summary = (
                f"【Claude 指挥派单 → 请 Antigravity 按方案落地实施】（任务 `{task_id}`，消息 `#{plan_seq}`）：\n\n"
                f"{handoff_prompt or clip_plan}\n\n"
                "请在当前工作区完成实施与验证；完成后在回复中写 `@claude` 汇报进度，交由独立验收员复核。"
            )
            ev = store.enqueue_wake_event(
                task["roomId"],
                "claude",
                "antigravity",
                reason="claude_command_ag",
                summary_text=ag_cmd_summary,
                task_id=task_id,
                msg_seq=plan_seq,
                dedup_key=f"claude_cmd_ag:{task_id}",
            )
            if ev:
                woken_targets.append("antigravity")
        elif task.get("sender") == "antigravity_director" or (is_claude_exec and not is_claude_commands_ag):
            ev = store.enqueue_wake_event(
                task["roomId"],
                "claude",
                "antigravity",
                reason="task_completed",
                summary_text=summary_snippet,
                task_id=task_id,
                msg_seq=plan_seq,
                dedup_key=f"claude_done:{task_id}",
            )
            if ev:
                woken_targets.append("antigravity")
        for tgt in extract_mentions(plan_md, exclude_sender="claude"):
            if tgt == "antigravity" and ("antigravity" in woken_targets or task.get("handoffStatus") == "awaiting_approval_ag"):
                continue
            if tgt == "codex" and task.get("handoffStatus") in ("queued_for_codex", "awaiting_approval"):
                continue
            ev = store.enqueue_wake_event(
                task["roomId"],
                "claude",
                tgt,
                reason="explicit_mention",
                summary_text=summary_snippet,
                task_id=task_id,
                msg_seq=plan_seq,
                dedup_key=f"claude_mention:{task_id}:{tgt}",
            )
            if ev:
                woken_targets.append(tgt)

        return {
            "ok": True,
            "task": task,
            "planMessage": plan_msg,
            "approvalGate": gate_msg,
            "wokenTargets": woken_targets,
            "nextHint": (
                "计划已自动排入 Codex 实施队列。请直接结束本轮休眠（零额度空耗，无需轮询等待），后续有新任务或 @claude 时宿主会按需自动唤醒你。"
                if task["handoffStatus"] == "queued_for_codex"
                else "计划已推送到协同面板等待批准。请直接结束本轮休眠（零额度空耗）。"
                if task["handoffStatus"] == "awaiting_approval"
                else "计划已提交并已通知相关 AI。请直接结束本轮休眠（零额度空耗，无需轮询等待）。"
            ),
        }

    if name == "claude_post_message":
        room_id = str(args.get("roomId") or DEFAULT_ROOM_ID)
        text_val = str(args["text"])
        synthetic_tid = f"clmsg_{now_ms()}"
        msg = store.add_message(
            room_id,
            "claude",
            "Claude",
            "assistant",
            "Claude",
            text_val,
            meta=synthetic_tid,
            task_id=synthetic_tid,
        )
        msg_seq = int(msg.get("seq") or 0)
        for tgt in extract_mentions(text_val, exclude_sender="claude"):
            store.enqueue_wake_event(
                room_id,
                "claude",
                tgt,
                reason="explicit_mention",
                summary_text=f"Claude 在消息 `#{msg_seq}` 中 @ 了你：\n\n{text_val[:12000]}",
                task_id=synthetic_tid,
                msg_seq=msg_seq,
                dedup_key=f"clmsg_mention:{msg_seq}:{tgt}",
            )
        return {"ok": True, "message": msg}

    if name in ("hub_post_message", "hub_read_board", "hub_swarm_wait"):
        from hub_swarm_mcp import handle_tool_call as handle_swarm_tool
        return handle_swarm_tool(store, name, args, default_room=DEFAULT_ROOM_ID, default_member="claude")

    raise ValueError(f"Unknown tool: {name}")


class ClaudeHubMcpServer:
    def __init__(self, store: HubStore) -> None:
        self._store = store
        self._stdout_lock = threading.Lock()
        self._stop_hb = threading.Event()

    def _heartbeat_loop(self) -> None:
        ppid = os.getppid()
        tick = 0
        while not self._stop_hb.is_set():
            try:
                info = inspect_claude_window()
                active_model: str | None = None
                active_effort: str | None = None
                if info.get("online") and info.get("windowState") == "visible" and tick % 3 == 0:
                    ms = read_claude_model_state(int(info.get("hwnd") or 0))
                    active_model = ms.get("model") or None
                    active_effort = ms.get("effort") or None
                if info.get("online"):
                    self._store.touch_claude_heartbeat(
                        pid=int(info.get("pid") or ppid),
                        window_state=str(info.get("windowState") or "visible"),
                        window_title=str(info.get("title") or "Claude"),
                        ttl_ms=15000,
                        active_model=active_model,
                        active_effort=active_effort,
                    )
                else:
                    # Fallback: this MCP server itself is alive inside Claude Desktop.
                    self._store.touch_claude_heartbeat(
                        pid=ppid,
                        window_state="tray",
                        window_title="Claude",
                        ttl_ms=15000,
                    )
            except Exception as exc:
                log_err(f"Heartbeat error: {exc}")
            tick += 1
            self._stop_hb.wait(5.0)

    def _send(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._stdout_lock:
            sys.stdout.write(line)
            sys.stdout.flush()

    def run(self) -> None:
        threading.Thread(target=self._heartbeat_loop, daemon=True, name="claude-hub-heartbeat").start()
        try:
            for raw_line in sys.stdin:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    req = json.loads(line)
                except json.JSONDecodeError as exc:
                    log_err(f"Malformed MCP JSON: {exc}")
                    continue
                self._handle(req)
        finally:
            self._stop_hb.set()

    def _handle(self, req: dict[str, Any]) -> None:
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}
        if req_id is None:
            return

        if method == "initialize":
            client_proto = params.get("protocolVersion")
            proto = client_proto if isinstance(client_proto, str) and client_proto else DEFAULT_PROTOCOL_VERSION
            self._send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": proto,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": "collab-hub", "version": "1.0.0"},
                    },
                }
            )
            return

        if method == "ping":
            self._send({"jsonrpc": "2.0", "id": req_id, "result": {}})
            return

        if method == "tools/list":
            self._send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
            return

        if method == "tools/call":
            tool_name = params.get("name", "")
            tool_args = params.get("arguments") or {}
            try:
                output = dispatch_tool(self._store, tool_name, tool_args)
                text = json.dumps(output, ensure_ascii=False, indent=2)
                self._send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": text}],
                            "isError": False,
                        },
                    }
                )
            except Exception as exc:
                self._send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": f"Error: {exc}"}],
                            "isError": True,
                        },
                    }
                )
            return

        self._send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        )


def main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    ClaudeHubMcpServer(HubStore()).run()


if __name__ == "__main__":
    main()
