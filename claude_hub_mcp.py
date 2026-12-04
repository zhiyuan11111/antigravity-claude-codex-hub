#!/usr/bin/env python3
"""Zero-dependency stdio MCP server mounted in Claude Desktop (`collab-hub`).

Communicates exclusively via stdin/stdout and the local SQLite WAL file —
zero network sockets, zero CDP, 100% compatible with Claude Windows Privacy Guard.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any

# Ensure sibling modules (hub_store.py) resolve cleanly regardless of cwd.
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from claude_wakeup import inspect_claude_window, read_claude_model_state  # noqa: E402
from hub_store import DEFAULT_ROOM_ID, HubStore, estimate_text_tokens, extract_mentions, now_ms  # noqa: E402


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
        "started_ms": now_ms(),
        "input_tokens": input_tokens,
        "output_tokens": 0,
    }
    _LAST_ACTIVE_TASK_ID = task["id"]
    return {
        "status": "task",
        "room": room,
        "task": task,
        "contextFiles": file_contexts,
        "recentMessages": recent_msgs,
        "instructions": (
            "你已领取新协同任务。你可以调用 claude_read_workspace_file / claude_list_workspace_dir 只读查看代码，"
            "在分析过程中调用 claude_report_progress 汇报关键进展，完成后务必调用 claude_submit_plan 提交完整的 Markdown 方案和给 Codex 的交接指令。"
        ),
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
                    "description": "Optional concrete execution prompt / verification checklist for Codex.",
                    "default": "",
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
                    "message": "暂无新任务，请继续调用 claude_wait_for_task 保持待命。",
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
        handoff_prompt = str(args.get("handoffPromptForCodex") or "")
        req_handoff = bool(args.get("requestCodexHandoff", True))
        existing_task = store.get_task(task_id)
        if existing_task and existing_task.get("sender") == "antigravity_director":
            # Director-dispatched Claude tasks always return to Antigravity Commander for review.
            req_handoff = False
        task = store.complete_claude_task(
            task_id,
            plan_markdown=plan_md,
            handoff_prompt=handoff_prompt,
            request_codex_handoff=req_handoff,
        )
        metrics = _TASK_METRICS.pop(task_id, None) or {}
        room = store.get_or_create_room(task["roomId"])
        cl_status = store.get_claude_status()
        cl_model = room.get("claudeModel") or cl_status.get("activeModel") or "Claude Sonnet 5.5"
        inp_tok = int(metrics.get("input_tokens") or estimate_text_tokens(task.get("prompt") or ""))
        out_tok = int(metrics.get("output_tokens") or 0) + estimate_text_tokens(plan_md + "\n" + handoff_prompt)
        dur_ms = max(500, now_ms() - int(metrics.get("started_ms") or task.get("createdAtMs") or now_ms()))
        store.record_token_ledger(
            room_id=task["roomId"],
            task_id=task_id,
            provider="claude",
            model=cl_model,
            input_tokens=inp_tok,
            output_tokens=out_tok,
            duration_ms=dur_ms,
        )
        plan_msg = store.add_message(
            task["roomId"],
            "claude",
            "Claude",
            "assistant",
            "Claude 方案",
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
        # Swarm-style zero-poll wakeup: wake dispatcher (@Antigravity) + any explicit @mentions
        woken_targets: list[str] = []
        plan_seq = int(plan_msg.get("seq") or 0)
        summary_snippet = (
            f"Claude 已完成方案规划（任务 `{task_id}`，消息 `#{plan_seq}`）：\n\n{plan_md[:1400]}"
            + (f"\n\n[交接给 Codex 的执行要点]\n{handoff_prompt[:600]}" if handoff_prompt else "")
        )
        if task.get("sender") == "antigravity_director":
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
            if tgt == "antigravity" and "antigravity" in woken_targets:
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
        room = store.get_or_create_room(room_id)
        cl_status = store.get_claude_status()
        cl_model = room.get("claudeModel") or cl_status.get("activeModel") or "Claude Sonnet 5.5"
        out_tok = estimate_text_tokens(text_val)
        synthetic_tid = f"clmsg_{now_ms()}"
        store.record_token_ledger(
            room_id=room_id,
            task_id=synthetic_tid,
            provider="claude",
            model=cl_model,
            input_tokens=max(64, out_tok),
            output_tokens=out_tok,
            duration_ms=max(600, int(out_tok / 65.0 * 1000)),
        )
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
                summary_text=f"Claude 在消息 `#{msg_seq}` 中 @ 了你：\n\n{text_val[:1400]}",
                task_id=synthetic_tid,
                msg_seq=msg_seq,
                dedup_key=f"clmsg_mention:{msg_seq}:{tgt}",
            )
        return {"ok": True, "message": msg}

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
