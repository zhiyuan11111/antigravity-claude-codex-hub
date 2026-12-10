#!/usr/bin/env python3
"""Persistent `agy.exe` stream-json bridge for embedded Antigravity Commander orchestration.

Runs Antigravity CLI in `--input-format stream-json --output-format stream-json` mode
with session-only `--settings` overrides (never mutating ~/.gemini/antigravity-cli/settings.json).
Strictly enforces default model locking (`gemini-4-neon-high`) and zero silent fallback.
"""

from __future__ import annotations

from collections import deque
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

from hub_store import DEFAULT_AG_MODEL, DEFAULT_CWD, HubStore, dispatch_role_error, extract_mentions, now_ms, room_roles


FALLBACK_AG_MODELS: list[dict[str, Any]] = [
    {"id": "gemini-4-neon-high", "displayName": "Gemini 4 Neon (High)", "isDefault": True, "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"id": "gemini-4-neon-xhigh", "displayName": "Gemini 4 Neon (XHigh)", "isDefault": False, "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"id": "gemini-4-neon-medium", "displayName": "Gemini 4 Neon (Medium)", "isDefault": False, "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"id": "gemini-4-neon-low", "displayName": "Gemini 4 Neon (Low)", "isDefault": False, "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"id": "gemini-4-carbon-high", "displayName": "Gemini 4 Carbon (High)", "isDefault": False, "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"id": "gemini-4-carbon-medium", "displayName": "Gemini 4 Carbon (Medium)", "isDefault": False, "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"id": "gemini-4-carbon-low", "displayName": "Gemini 4 Carbon (Low)", "isDefault": False, "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"id": "gemini-4-hydrogen-xhigh", "displayName": "Gemini 4 Hydrogen (XHigh)", "isDefault": False, "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"id": "gemini-4-hydrogen-high", "displayName": "Gemini 4 Hydrogen (High)", "isDefault": False, "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"id": "gemini-4-hydrogen-medium", "displayName": "Gemini 4 Hydrogen (Medium)", "isDefault": False, "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"id": "gemini-4-hydrogen-low", "displayName": "Gemini 4 Hydrogen (Low)", "isDefault": False, "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"id": "gemini-pro-orchestrator-neon", "displayName": "Orchestrator (Neon)", "isDefault": False, "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"id": "gemini-pro-orchestrator", "displayName": "Orchestrator (Carbon)", "isDefault": False, "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"id": "gemini-pro-orchestrator-argon", "displayName": "Orchestrator (Argon)", "isDefault": False, "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"id": "claude-opus-5-5-high", "displayName": "Claude Opus 5.5 (High)", "isDefault": False, "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"id": "claude-opus-5-5-medium", "displayName": "Claude Opus 5.5 (Medium)", "isDefault": False, "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"id": "claude-opus-5-5-low", "displayName": "Claude Opus 5.5 (Low)", "isDefault": False, "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"id": "claude-sonnet-5-5-high", "displayName": "Claude Sonnet 5.5 (High)", "isDefault": False, "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"id": "claude-sonnet-5-5-medium", "displayName": "Claude Sonnet 5.5 (Medium)", "isDefault": False, "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"id": "claude-sonnet-5-5-low", "displayName": "Claude Sonnet 5.5 (Low)", "isDefault": False, "efforts": ["low", "medium", "high", "xhigh", "max"]},
]

_MODELS_LOCK = threading.Lock()
_CACHED_AG_MODELS: list[dict[str, Any]] | None = None
_AG_MODELS_IN_FLIGHT = False

_QUOTA_LOCK = threading.Lock()
_CACHED_AG_QUOTA: dict[str, Any] | None = None
_AG_QUOTA_FETCHED_MONO = 0.0
_AG_QUOTA_IN_FLIGHT = False
_AG_QUOTA_TTL_SEC = 300.0


def _parse_iso_epoch(raw: str | None) -> int:
    if not raw or not isinstance(raw, str):
        return 0
    try:
        from datetime import datetime
        s = raw.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        ts = int(datetime.fromisoformat(s).timestamp())
        return ts if ts > 86400 else 0
    except Exception:
        return 0


def _parse_agy_usage_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    cmd = payload.get("command") if isinstance(payload.get("command"), dict) else {}
    data = cmd.get("data") if isinstance(cmd.get("data"), dict) else {}
    groups = data.get("groups") if isinstance(data.get("groups"), list) else []
    if not groups:
        return None
    out: dict[str, Any] = {"updatedAtMs": now_ms()}
    for grp in groups:
        if not isinstance(grp, dict):
            continue
        gname = str(grp.get("name") or "").lower()
        buckets = grp.get("buckets") if isinstance(grp.get("buckets"), list) else []
        target_key = "gemini" if "gemini" in gname else "thirdParty"
        entry: dict[str, Any] = {"label": str(grp.get("name") or target_key)}
        for b in buckets:
            if not isinstance(b, dict):
                continue
            win = str(b.get("window") or b.get("id") or "").lower()
            frac = b.get("remaining_fraction")
            if frac is None:
                continue
            try:
                pct = round(max(0.0, min(100.0, float(frac) * 100.0)), 1)
            except (ValueError, TypeError):
                continue
            reset_ts = _parse_iso_epoch(b.get("reset_time"))
            if "week" in win or "7d" in win:
                entry["weeklyRemainingPct"] = pct
                entry["weeklyResetsAt"] = reset_ts
            else:
                entry["fiveHourRemainingPct"] = pct
                entry["fiveHourResetsAt"] = reset_ts
        if len(entry) > 1:
            out[target_key] = entry
    return out if ("gemini" in out or "thirdParty" in out) else None


def _fetch_agy_quota_sync() -> dict[str, Any] | None:
    try:
        binary = resolve_agy_binary()
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": 12,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0
            kwargs["startupinfo"] = si
        res = subprocess.run(
            [binary, "--settings", json.dumps({"modelProvider": None}), "usage", "--json"],
            **kwargs,
        )
        if res.returncode == 0 and res.stdout.strip():
            parsed = json.loads(res.stdout.strip())
            if isinstance(parsed, dict):
                return _parse_agy_usage_payload(parsed)
    except Exception as exc:
        _log(f"fetch agy quota failed: {exc}")
    return None


def get_agy_quota_cached(force_refresh: bool = False, wait_sec: float = 0.0) -> dict[str, Any] | None:
    """Return cached Antigravity quota (5-min TTL) without blocking fast polling unless wait_sec > 0."""
    global _CACHED_AG_QUOTA, _AG_QUOTA_FETCHED_MONO, _AG_QUOTA_IN_FLIGHT
    now_m = time.monotonic()
    need_fetch = False
    with _QUOTA_LOCK:
        stale = (now_m - _AG_QUOTA_FETCHED_MONO) >= _AG_QUOTA_TTL_SEC or _CACHED_AG_QUOTA is None
        if (force_refresh or stale) and not _AG_QUOTA_IN_FLIGHT:
            _AG_QUOTA_IN_FLIGHT = True
            need_fetch = True
        cached_snap = dict(_CACHED_AG_QUOTA) if _CACHED_AG_QUOTA is not None else None

    if need_fetch:
        done_ev = threading.Event()

        def _worker() -> None:
            global _CACHED_AG_QUOTA, _AG_QUOTA_FETCHED_MONO, _AG_QUOTA_IN_FLIGHT
            try:
                fresh = _fetch_agy_quota_sync()
                with _QUOTA_LOCK:
                    if fresh is not None:
                        _CACHED_AG_QUOTA = fresh
                    _AG_QUOTA_FETCHED_MONO = time.monotonic()
            finally:
                with _QUOTA_LOCK:
                    _AG_QUOTA_IN_FLIGHT = False
                done_ev.set()

        threading.Thread(target=_worker, daemon=True, name="agy-quota-refresh").start()
        if wait_sec > 0:
            done_ev.wait(timeout=wait_sec)
            with _QUOTA_LOCK:
                return dict(_CACHED_AG_QUOTA) if _CACHED_AG_QUOTA is not None else None

    return cached_snap


def _log(msg: str) -> None:
    sys.stderr.write(f"[agy-bridge] {msg}\n")
    sys.stderr.flush()


def resolve_agy_binary() -> str:
    env_bin = os.environ.get("AGY_CLI_PATH")
    if env_bin and Path(env_bin).is_file():
        return env_bin
    for name in ("agy.exe", "agy"):
        found = shutil.which(name)
        if found:
            return found
    local_bin = Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
    if local_bin.is_file():
        return str(local_bin)
    raise FileNotFoundError(
        "Cannot locate `agy.exe` on PATH or under AppData\\Local\\agy\\bin\\agy.exe."
    )


def build_agy_stream_command(
    binary: str,
    model: str,
    *,
    conversation_id: str = "",
    effort: str = "",
    mode: str = "",
) -> list[str]:
    cmd = [binary, "--input-format", "stream-json", "--output-format", "stream-json", "--model", model]
    if mode:
        cmd.extend(["--mode", mode])
    if effort in ("low", "medium", "high", "xhigh", "max"):
        cmd.extend(["--effort", effort])
    if conversation_id:
        cmd.extend(["--conversation", conversation_id])
    return cmd


def encode_agy_user_prompt(prompt: str) -> str:
    return json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"


def _fetch_agy_models_sync() -> list[dict[str, Any]] | None:
    try:
        binary = resolve_agy_binary()
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": 10,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0
            kwargs["startupinfo"] = si
        res = subprocess.run(
            [binary, "--settings", '{"modelProvider": null}', "models"],
            **kwargs,
        )
        parsed: list[dict[str, Any]] = []
        if res.returncode == 0 and res.stdout:
            for raw_line in res.stdout.splitlines():
                line = raw_line.strip()
                if not line or line.startswith("Available") or line.startswith("-"):
                    continue
                parts = line.split(None, 1)
                if not parts:
                    continue
                slug = parts[0].strip()
                if not slug or " " in slug or slug.startswith("*"):
                    continue
                display = parts[1].strip() if len(parts) > 1 else slug
                parsed.append(
                    {
                        "id": slug,
                        "displayName": display,
                        "isDefault": slug == DEFAULT_AG_MODEL,
                        "efforts": ["low", "medium", "high", "xhigh", "max"],
                    }
                )
        if parsed:
            # Always keep locked default model first for UX clarity.
            parsed.sort(key=lambda item: (0 if item["id"] == DEFAULT_AG_MODEL else 1))
            return parsed
    except Exception as exc:
        _log(f"list_agy_models failed, using static fallback: {exc}")
    return None


def list_agy_models(force_refresh: bool = False, blocking: bool = False) -> list[dict[str, Any]]:
    global _CACHED_AG_MODELS, _AG_MODELS_IN_FLIGHT
    need_fetch = False
    with _MODELS_LOCK:
        if _CACHED_AG_MODELS is not None and not force_refresh:
            return [dict(m) for m in _CACHED_AG_MODELS]
        cached_snap = [dict(m) for m in _CACHED_AG_MODELS] if _CACHED_AG_MODELS is not None else None
        if not blocking:
            if not _AG_MODELS_IN_FLIGHT:
                _AG_MODELS_IN_FLIGHT = True
                need_fetch = True
            if not need_fetch:
                return cached_snap if cached_snap is not None else [dict(m) for m in FALLBACK_AG_MODELS]

    if not blocking:
        def _bg_refresh() -> None:
            global _CACHED_AG_MODELS, _AG_MODELS_IN_FLIGHT
            try:
                fresh = _fetch_agy_models_sync()
                if fresh:
                    with _MODELS_LOCK:
                        _CACHED_AG_MODELS = fresh
            finally:
                with _MODELS_LOCK:
                    _AG_MODELS_IN_FLIGHT = False

        threading.Thread(target=_bg_refresh, daemon=True, name="agy-models-refresh").start()
        return cached_snap if cached_snap is not None else [dict(m) for m in FALLBACK_AG_MODELS]

    fresh = _fetch_agy_models_sync()
    if fresh:
        with _MODELS_LOCK:
            _CACHED_AG_MODELS = fresh
        return [dict(m) for m in fresh]
    return cached_snap if cached_snap is not None else [dict(m) for m in FALLBACK_AG_MODELS]


def _build_session_settings_json(perm_mode: str) -> tuple[str, bool]:
    """Return (session_settings_json, skip_permissions) without touching user settings.json."""
    if perm_mode == "full_access":
        return (
            json.dumps(
                {
                    "modelProvider": None,
                    "allowNonWorkspaceAccess": True,
                },
                ensure_ascii=False,
            ),
            True,
        )

    # Default: readonly_commander — hard-deny write_file(*) via Deny > Ask > Allow precedence.
    settings_obj = {
        "modelProvider": None,
        "agentMode": "auto",
        "allowNonWorkspaceAccess": True,
        "permissions": {
            "allow": [
                "read_file(*)",
                "mcp(codex-app-bridge/*)",
                "mcp(*)",
                "read_url(*)",
                "command(regex:(git\\s+(status|diff|log|show|branch|rev-parse)|rg|dir|Get-ChildItem|Get-Content|Select-String).*)",
            ],
            "deny": [
                "write_file(*)",
            ],
        },
    }
    return json.dumps(settings_obj, ensure_ascii=False), False


build_agy_session_settings_json = _build_session_settings_json


def _build_commander_prompt(
    user_prompt: str,
    room: dict[str, Any],
    claude_online: bool,
    blueprint_summary: str = "",
) -> str:
    room_id = str(room.get("id") or "default")
    cwd = str(room.get("cwd") or DEFAULT_CWD)
    orch_mode = str(room.get("agOrchestrateMode") or "auto_orchestrate")
    perm_mode = str(room.get("agPermMode") or "readonly_commander")
    codex_tid = str(room.get("codexThreadId") or "")

    if orch_mode == "confirm_before_dispatch":
        orch_rule = (
            "- 当前处于【确认后派发 (`confirm_before_dispatch`)】模式："
            "如需安排 Claude 规划或 Codex 实施，请调用 `director_dispatch_task(..., wait=false)` 生成确认卡片，"
            "随后简明扼要地向用户说明拆单安排并立即结束本轮休眠，等待用户点击确认。"
        )
    else:
        orch_rule = (
            "- 当前处于【全自动总包 · Swarm 零轮询唤醒 (`auto_orchestrate`)】模式：\n"
            "  1. 简单问答或纯只读分析可直接回复；凡涉及改代码、跑构建或测试的任务，先只读了解必要上下文，"
            "再调用 `director_dispatch_task(roomId=..., target=\"codex\"|\"claude\", prompt=..., wait=false)` 异步派单。\n"
            "  2. **严禁轮询或长时间等待**：派单返回后，向用户发 1~2 句简明派单说明并**立刻结束本轮休眠（零额度空耗）**；"
            "不要反复调用 `director_get_team_state` 或 sleep！对方完成任务后，宿主会自动发 `@Antigravity` 将结果推送唤醒你继续验收。\n"
            "  3. 当全部任务验收通过、准备向用户结项汇报时，回复中**不要**出现 `@codex` 或 `@claude`（避免误触发再次唤醒），让全员保持零消耗休眠。"
        )

    if perm_mode == "readonly_commander":
        perm_rule = (
            "- 当前处于【只读审阅 + 专职指挥 (`readonly_commander`)】权限："
            "引擎已硬性禁止直接修改/写入文件，严禁尝试自己改写项目源码；所有代码修改、编译和测试验证一律通过 "
            "`director_dispatch_task(target=\"codex\", ...)` 委派给 Codex 执行。"
        )
    else:
        perm_rule = (
            "- 当前处于【全权限可改代码 (`full_access`)】权限："
            "你既可以通过 `director_dispatch_task` 指挥 Claude/Codex，也可以在必要时直接读写文件或运行命令。"
        )

    header = (
        "[多端协同台 · 总指挥上下文]\n"
        f"- roomId: {room_id}\n"
        f"- cwd: {cwd}\n"
        f"- orchestrateMode: {orch_mode}\n"
        f"- permMode: {perm_mode}\n"
        f"- claudeOnline: {'true' if claude_online else 'false'}\n"
        f"- codexThreadId: {codex_tid or '(自动绑定)'}\n"
        "- 编排工具：查询团队动态用 `director_get_team_state(roomId)`；指挥 Claude 或 Codex 干活一律用 "
        "`director_dispatch_task(roomId, target=\"claude\"|\"codex\", prompt, kind, contextFiles, wait)`"
        "（不要绕过队列直接调底层 `codex_send_turn`）。\n"
        + (
            f"- 蜂群默认蓝图（当用户要求「开会派群 / 用默认蜂群开工」时可直接调用 `hub_swarm(action=\"kickoff\", roomId=\"{room_id}\", goal=...)`）：\n"
            f"  {blueprint_summary}\n"
            if blueprint_summary
            else ""
        )
        + f"{orch_rule}\n"
        f"{perm_rule}\n"
        "[/多端协同台 · 总指挥上下文]\n\n"
        f"{user_prompt}"
    )
    return header


def format_agy_tool_step(tool_name: str, tool_info: dict[str, Any] | None) -> tuple[str, str]:
    info = tool_info if isinstance(tool_info, dict) else {}
    raw_name = str(info.get("name") or tool_name or "tool")
    params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
    output = str(info.get("output") or "")
    err = info.get("error")

    short_name = raw_name.split("/")[-1]
    file_header_lines: list[str] = []
    if short_name == "director_dispatch_task":
        target = str(params.get("target") or "codex").lower()
        target_lbl = "Claude" if target == "claude" else "Codex"
        p_preview = " ".join(str(params.get("prompt") or "").split())[:72]
        title = f"派单给 {target_lbl}: {p_preview}" if p_preview else f"派单给 {target_lbl}"
    elif short_name in ("read_file", "view_file", "view_file_outline"):
        raw_p = str(params.get("Path") or params.get("AbsolutePath") or params.get("path") or "")
        base = Path(raw_p).name if raw_p else ""
        s_ln = params.get("StartLine") or params.get("start_line") or params.get("offset")
        e_ln = params.get("EndLine") or params.get("end_line")
        if s_ln is not None and e_ln is None and params.get("limit") is not None:
            try:
                e_ln = int(s_ln) + int(params["limit"]) - 1
            except Exception:
                e_ln = None
        range_tag = ""
        if s_ln is not None and e_ln is not None:
            range_tag = f" (L{s_ln}-L{e_ln})"
        elif s_ln is not None:
            range_tag = f" (L{s_ln}+)"
        title = f"读取文件: {base}{range_tag}" if base else f"读取文件: {short_name}"
        if raw_p:
            file_header_lines.append(f"路径: {raw_p}")
            if range_tag:
                file_header_lines.append(f"行段: {range_tag.strip(' ()')}")
    elif short_name in ("write_file", "write_to_file", "create_file"):
        raw_p = str(params.get("Path") or params.get("TargetFile") or params.get("path") or "")
        base = Path(raw_p).name if raw_p else ""
        title = f"文件写入: {base}" if base else f"文件写入: {short_name}"
        if raw_p:
            file_header_lines.append(f"路径: {raw_p}")
    elif short_name in ("edit_file", "replace_file_content", "multi_replace_file_content"):
        raw_p = str(params.get("Path") or params.get("TargetFile") or params.get("path") or "")
        base = Path(raw_p).name if raw_p else ""
        title = f"文件编辑: {base}" if base else f"文件编辑: {short_name}"
        if raw_p:
            file_header_lines.append(f"路径: {raw_p}")
    elif short_name == "call_mcp_tool":
        mcp_tool = str(params.get("ToolName") or params.get("tool_name") or params.get("tool") or "").strip()
        mcp_srv = str(params.get("ServerName") or params.get("server_name") or params.get("server") or "").strip()
        if mcp_tool:
            title = f"MCP: {mcp_tool}"
        elif mcp_srv:
            title = f"MCP: {mcp_srv}"
        else:
            title = "工具: call_mcp_tool"
    elif short_name in ("run_command",):
        cmd = " ".join(str(params.get("CommandLine") or params.get("command") or "").split())[:84]
        title = f"命令: {cmd}" if cmd else "命令执行"
    elif short_name in ("grep_search", "find_by_name", "list_dir"):
        q = str(params.get("Query") or params.get("Pattern") or params.get("DirectoryPath") or "")[:64]
        title = f"检索: {q}" if q else f"工具: {short_name}"
    else:
        title = f"工具: {short_name}"

    body_parts: list[str] = []
    if file_header_lines:
        body_parts.append("\n".join(file_header_lines))
    if params:
        try:
            body_parts.append("参数:\n" + json.dumps(params, ensure_ascii=False, indent=2)[:800])
        except Exception:
            pass
    if isinstance(err, dict) and err:
        body_parts.append(f"错误: {err.get('type') or ''} {err.get('message') or json.dumps(err, ensure_ascii=False)}")
    elif output:
        trimmed = output[:1200] + (f"\n... (truncated {len(output) - 1200} chars)" if len(output) > 1200 else "")
        body_parts.append("输出:\n" + trimmed)

    return title, "\n\n".join(body_parts) if body_parts else f"tool={raw_name}"


def _format_quota_or_model_error(model: str, raw_err: str, stderr_lines: list[str]) -> str:
    detail = (raw_err or "").strip()
    tail = "\n".join(l for l in stderr_lines[-6:] if l.strip()).strip()
    combined = "\n".join(p for p in (detail, tail) if p) or "未知执行错误"
    low = combined.lower()
    is_quota_or_model = any(
        kw in low
        for kw in (
            "quota",
            "exhausted",
            "resource_exhausted",
            "429",
            "rate limit",
            "unavailable",
            "not recognized",
            "invalid model",
            "capacity",
        )
    )
    msg = f"当前锁定模型 `{model}` 执行失败：\n\n```\n{combined[:1500]}\n```"
    if is_quota_or_model:
        msg += (
            "\n\n⚠️ 根据模型锁定规则，系统**不会**静默降级或自动切换其他模型。"
            "请在右上角「设置 → 模型与客户端 → Antigravity 模型」中手动选择要切换的模型后重试。"
        )
    return msg


class AgyRoomRunner:
    """Manages a room conversation across generation-scoped agy stream-json runs."""

    def __init__(self, hub: HubStore, room_id: str) -> None:
        self._hub = hub
        self._room_id = room_id
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[str] | None = None
        self._run_gen = 0
        self._resume_id = ""
        self._stderr_tail: deque[str] = deque(maxlen=30)

        # Cumulative usage counters for the current agy process
        self._cum_usage = {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0}
        self._last_step_cum_gross = 0

        # Active turn tracking
        self._running = False
        self._interrupted = False
        self._active_task_id = ""
        self._active_model = DEFAULT_AG_MODEL
        self._active_prompt = ""
        self._active_claude_online = False
        self._retried_stale_conv = False
        self._active_prompt_title = ""
        self._active_cwd = ""
        self._started_wall_ms = 0
        self._first_delta_mono = 0.0
        self._last_delta_mono = 0.0
        self._burst_start_mono = 0.0
        self._burst_cjk = 0
        self._burst_other = 0
        self._cjk_chars = 0
        self._other_chars = 0
        self._gen_duration_sec = 0.0
        self._last_context_tokens = 0
        self._step_texts: dict[int, str] = {}
        self._flushed_steps: set[int] = set()
        self._live_items: dict[str, dict[str, Any]] = {}

    def _close_proc_unlocked(self, terminate: bool = False) -> None:
        proc = self._proc
        self._proc = None
        self._resume_id = ""
        self._cum_usage = {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0}
        self._last_step_cum_gross = 0
        if proc is None or proc.poll() is not None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        if terminate:
            try:
                proc.terminate()
                proc.wait(timeout=2.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _start_proc_unlocked(self, room: dict[str, Any], perm_mode: str, run_gen: int) -> subprocess.Popen[str]:
        model = str(room.get("agModel") or DEFAULT_AG_MODEL).strip() or DEFAULT_AG_MODEL
        effort = str(room.get("agEffort") or "").strip().lower()
        cwd = str(room.get("cwd") or DEFAULT_CWD).strip() or DEFAULT_CWD
        conv_id = str(room.get("agConversationId") or "").strip()

        # The event stream carries no request identifier. One child per run keeps
        # trailing events tied to their original task; the conversation ID preserves context.
        self._close_proc_unlocked()
        self._stderr_tail.clear()

        binary = resolve_agy_binary()
        settings_json, skip_perms = _build_session_settings_json(perm_mode)
        cmd = build_agy_stream_command(binary, model, conversation_id=conv_id, effort=effort)
        cmd[1:1] = ["--settings", settings_json]
        if skip_perms:
            cmd.append("--dangerously-skip-permissions")

        run_cwd = cwd if Path(cwd).is_dir() else None
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
            "cwd": run_cwd,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0
            popen_kwargs["startupinfo"] = si

        proc = subprocess.Popen(cmd, **popen_kwargs)
        self._proc = proc
        self._resume_id = conv_id
        self._cum_usage = {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0}
        self._last_step_cum_gross = 0

        threading.Thread(
            target=self._read_stdout_loop,
            args=(proc, run_gen),
            daemon=True,
            name=f"agy-stdout-{self._room_id}",
        ).start()
        threading.Thread(
            target=self._read_stderr_loop,
            args=(proc, run_gen),
            daemon=True,
            name=f"agy-stderr-{self._room_id}",
        ).start()
        return proc

    def _is_stale_conversation_error(self, raw_err: str, stderr_lines: list[str]) -> bool:
        combined = f"{raw_err}\n" + "\n".join(stderr_lines[-10:])
        low = combined.lower()
        return ("trajectory not found" in low) or ("conversation not found" in low)

    def _build_recovery_prompt(self, orig_prompt: str) -> str:
        recent = self._hub.read_messages(self._room_id, after_seq=0, limit=16)
        dialogue = [
            m for m in recent
            if m.get("kind") in ("assistant", "user", "plan") and str(m.get("text") or "").strip()
        ][-6:]
        ctx_lines: list[str] = []
        n_items = len(dialogue)
        for idx, m in enumerate(dialogue):
            sn = str(m.get("senderName") or m.get("sender") or "")
            cap = 2000 if idx >= n_items - 3 else 600
            raw_txt = str(m.get("text") or "").strip()
            txt = raw_txt if len(raw_txt) <= cap else (raw_txt[:cap].rstrip() + "…")
            ctx_lines.append(f"- #{m.get('seq')} {sn}: {txt}")
        history_block = "\n".join(ctx_lines)
        return (
            "[系统自动续接：原 Antigravity 会话因服务重启已过期，已自动使用同一锁定模型重建新会话]\n"
            + (f"最近频道记录：\n{history_block}\n\n" if history_block else "\n")
            + orig_prompt
        )

    def _recover_stale_conversation_async(
        self, task_id: str, orig_prompt: str, claude_online: bool, run_gen: int,
    ) -> None:
        self._active_task_id = task_id
        self._running = True

        def _worker() -> None:
            with self._lock:
                if self._run_gen != run_gen or self._active_task_id != task_id:
                    return
                try:
                    self._hub.update_room(self._room_id, agConversationId="", agContextTokens=0)
                    rec_prompt = self._build_recovery_prompt(orig_prompt)
                    self._running = False
                    self.send_prompt(rec_prompt, task_id=task_id, claude_online=claude_online, _is_stale_retry=True)
                except Exception as exc:
                    self._running = False
                    self._active_task_id = ""
                    _log(f"Stale conversation auto-recovery failed for {self._room_id}: {exc}")
                    self._hub.fail_task(task_id, f"会话重建失败: {exc}")

        threading.Thread(target=_worker, daemon=True, name=f"agy-recover-{self._room_id}").start()

    def send_prompt(
        self,
        prompt: str,
        task_id: str,
        claude_online: bool = False,
        *,
        _is_stale_retry: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            if self._running:
                raise RuntimeError("Antigravity 总指挥当前正在执行任务，请等待完成或先点击「中断」。")
            room = self._hub.get_or_create_room(self._room_id)
            task = self._hub.get_task(task_id)
            if (task is None or task["roomId"] != self._room_id or task["target"] != "antigravity"
                    or task["status"] not in ("pending", "in_progress")):
                raise ValueError("Antigravity task is no longer available in this room")
            kind = str(task["kind"])
            error = dispatch_role_error(room, "antigravity", kind)
            if error:
                self._hub.fail_task(task_id, error)
                raise ValueError(error)
            commander, _ = room_roles(room)
            bp_sum = ""
            try:
                bp_sum = str(self._hub.resolve_room_swarm_blueprint(self._room_id).get("summary") or "")
            except Exception:
                bp_sum = ""
            if kind == "implement":
                perm_mode = "full_access"
                wrapped = (
                    f"[Antigravity 实施任务 · 频道 {self._room_id}]\n"
                    "请直接在当前工作区按方案实施并验证；需要指挥端协助时仅请求方案或复核。\n\n" + prompt
                )
            elif commander == "antigravity" and kind not in ("plan", "review"):
                perm_mode = str(room.get("agPermMode") or "readonly_commander")
                wrapped = _build_commander_prompt(prompt, room, claude_online=claude_online, blueprint_summary=bp_sum)
            else:
                perm_mode = "readonly_commander"
                wrapped = "请以只读权限完成本次方案或复核，保持工作区原样。\n\n" + prompt
                if commander == "antigravity" and kind == "review":
                    wrapped = _build_commander_prompt(prompt, {**room, "agPermMode": perm_mode}, claude_online=claude_online, blueprint_summary=bp_sum)
            model = str(room.get("agModel") or DEFAULT_AG_MODEL).strip() or DEFAULT_AG_MODEL
            cwd = str(room.get("cwd") or DEFAULT_CWD).strip() or DEFAULT_CWD
            self._run_gen += 1
            proc = self._start_proc_unlocked(room, perm_mode, self._run_gen)
            if proc.stdin is None:
                raise RuntimeError("agy subprocess stdin is unavailable")

            self._running = True
            self._interrupted = False
            self._active_task_id = task_id
            self._active_model = model
            self._active_prompt = prompt
            self._active_claude_online = claude_online
            self._retried_stale_conv = _is_stale_retry
            self._active_prompt_title = " ".join(prompt.split())[:64]
            self._active_cwd = cwd
            self._started_wall_ms = now_ms()
            self._first_delta_mono = 0.0
            self._last_delta_mono = 0.0
            self._burst_start_mono = 0.0
            self._burst_cjk = 0
            self._burst_other = 0
            self._cjk_chars = 0
            self._other_chars = 0
            self._gen_duration_sec = 0.0
            self._last_context_tokens = 0
            self._step_texts = {}
            self._flushed_steps = set()
            self._live_items = {}

            try:
                proc.stdin.write(encode_agy_user_prompt(wrapped))
                proc.stdin.flush()
            except Exception as exc:
                self._running = False
                self._active_task_id = ""
                self._close_proc_unlocked(terminate=True)
                self._hub.fail_task(task_id, f"写入 agy stdin 失败: {exc}")
                raise

            self._hub.mark_task_in_progress(task_id)
            return {
                "ok": True,
                "roomId": self._room_id,
                "taskId": task_id,
                "model": model,
                "startedAtMs": self._started_wall_ms,
            }

    def try_send_wake_prompt(
        self, prompt: str, create_task: Callable[[], str], claude_online: bool = False,
    ) -> dict[str, Any] | None:
        with self._lock:
            if self._running:
                return None
            return self.send_prompt(prompt, create_task(), claude_online=claude_online)

    def _flush_earlier_agent_steps_unlocked(self, before_step_idx: int) -> None:
        task_id = self._active_task_id
        for idx in sorted(self._step_texts.keys()):
            if idx >= before_step_idx or idx in self._flushed_steps:
                continue
            txt = (self._step_texts.get(idx) or "").strip()
            self._flushed_steps.add(idx)
            self._live_items.pop(f"aglive:msg:{task_id}:{idx}", None)
            if txt:
                self._hub.add_message(
                    self._room_id,
                    "antigravity",
                    "Antigravity",
                    "assistant",
                    "Antigravity",
                    txt,
                    meta=task_id,
                    task_id=f"agmsg:{task_id}:{idx}",
                )

    def _read_stderr_loop(self, proc: subprocess.Popen[str], run_gen: int) -> None:
        if not proc.stderr:
            return
        for raw in proc.stderr:
            line = raw.rstrip()
            if line:
                with self._lock:
                    if self._proc is proc and self._run_gen == run_gen:
                        self._stderr_tail.append(line)
                _log(f"[{self._room_id}] {line}")

    def _read_stdout_loop(self, proc: subprocess.Popen[str], run_gen: int) -> None:
        if not proc.stdout:
            return
        try:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(ev, dict):
                    try:
                        self._handle_event(proc, run_gen, ev)
                    except Exception as exc:
                        _log(f"Could not apply agy event for {self._room_id}: {exc}")
        finally:
            with self._lock:
                is_current = self._proc is proc and self._run_gen == run_gen
                had_conv_id = bool(self._resume_id)
                if is_current:
                    self._proc = None
                    self._resume_id = ""
                if is_current and self._running:
                    was_interrupted = self._interrupted
                    task_id = self._active_task_id
                    model = self._active_model
                    orig_prompt = self._active_prompt
                    orig_cl_online = self._active_claude_online
                    already_retried = self._retried_stale_conv
                    stderr_copy = list(self._stderr_tail)
                    self._running = False
                    self._active_task_id = ""
                    self._live_items.clear()
                    if not was_interrupted and task_id:
                        if had_conv_id and not already_retried and self._is_stale_conversation_error("", stderr_copy):
                            _log(f"[{self._room_id}] Detected stale AG conversation trajectory; rebuilding same-model session...")
                            self._recover_stale_conversation_async(task_id, orig_prompt, orig_cl_online, run_gen)
                            return
                        rc = proc.poll()
                        err_text = _format_quota_or_model_error(
                            model,
                            f"Antigravity 进程意外退出 (exit={rc})",
                            stderr_copy,
                        )
                        self._hub.add_message(
                            self._room_id,
                            "antigravity",
                            "Antigravity",
                            "error",
                            f"Antigravity 执行中断 ({model})",
                            err_text,
                            meta=task_id,
                            task_id=task_id,
                        )
                        self._hub.fail_task(task_id, err_text)

    def _handle_event(self, proc: subprocess.Popen[str], run_gen: int, ev: dict[str, Any]) -> None:
        with self._lock:
            if self._run_gen != run_gen or self._proc is not proc or not self._running:
                return
            self._apply_event_unlocked(ev, run_gen)

    def _apply_event_unlocked(self, ev: dict[str, Any], run_gen: int) -> None:
        etype = str(ev.get("event") or "")
        if etype == "init":
            conv_id = str(ev.get("conversation_id") or "").strip()
            if conv_id:
                title = self._active_prompt_title
                model = self._active_model
                cwd = self._active_cwd
                try:
                    self._hub.update_room(self._room_id, agConversationId=conv_id)
                    self._hub.upsert_ag_session(
                        conv_id,
                        room_id=self._room_id,
                        title=title,
                        model=model,
                        cwd=cwd,
                    )
                except Exception as exc:
                    _log(f"Persist ag init session failed: {exc}")
            return

        if etype == "step_update":
            su = ev.get("step_update")
            if not isinstance(su, dict):
                return
            st_type = str(su.get("step_type") or "")
            state = str(su.get("state") or "")
            s_idx = int(su.get("step_index") or 0)
            ts_now = now_ms()

            if not self._running or not self._active_task_id:
                return
            task_id = self._active_task_id

            if st_type == "agent_response":
                delta = su.get("text_delta")
                if isinstance(delta, str) and delta:
                    now_mono = time.monotonic()
                    if not self._first_delta_mono:
                        self._first_delta_mono = now_mono
                    if not self._burst_start_mono or (self._last_delta_mono > 0 and now_mono - self._last_delta_mono > 2.5):
                        self._burst_start_mono = now_mono
                        self._burst_cjk = 0
                        self._burst_other = 0
                    self._last_delta_mono = now_mono
                    cjk_n = sum(1 for ch in delta if "\u4e00" <= ch <= "\u9fff")
                    other_n = len(delta) - cjk_n
                    self._cjk_chars += cjk_n
                    self._other_chars += other_n
                    self._burst_cjk += cjk_n
                    self._burst_other += other_n
                    self._step_texts[s_idx] = self._step_texts.get(s_idx, "") + delta

                cur_txt = self._step_texts.get(s_idx, "")
                if cur_txt.strip():
                    live_msg_key = f"aglive:msg:{task_id}:{s_idx}"
                    prev_live = self._live_items.get(live_msg_key)
                    self._live_items[live_msg_key] = {
                        "key": live_msg_key,
                        "kind": "assistant",
                        "sender": "antigravity",
                        "senderName": "Antigravity",
                        "title": "Antigravity",
                        "meta": "streaming" if state != "DONE" else task_id,
                        "taskId": task_id,
                        "tsMs": prev_live["tsMs"] if prev_live else ts_now,
                        "text": cur_txt,
                        "running": state != "DONE",
                    }

                if state == "DONE":
                    dur_s = float(su.get("duration_seconds") or 0.0)
                    if dur_s > 0:
                        self._gen_duration_sec += dur_s
                    step_u = su.get("usage")
                    if isinstance(step_u, dict):
                        gross = int(step_u.get("input_tokens") or 0) + int(step_u.get("cache_read_tokens") or 0)
                        if gross > 0:
                            self._last_context_tokens = gross

            elif st_type == "tool":
                # Flush completed earlier assistant explanation before tool execution so timeline stays chronological.
                self._flush_earlier_agent_steps_unlocked(s_idx)
                tool_name = str(su.get("tool_name") or "")
                tool_info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                title, body = format_agy_tool_step(tool_name, tool_info)
                live_key = f"aglive:tool:{task_id}:{s_idx}"

                if state != "DONE":
                    self._live_items[live_key] = {
                        "key": live_key,
                        "kind": "tool",
                        "sender": "antigravity",
                        "senderName": "Antigravity",
                        "title": title,
                        "meta": "running",
                        "taskId": f"agstep:{task_id}:{s_idx}",
                        "tsMs": ts_now,
                        "text": body,
                        "running": True,
                    }
                else:
                    self._live_items.pop(live_key, None)
                    has_err = bool(isinstance(tool_info.get("error"), dict) and tool_info.get("error"))
                    self._hub.add_message(
                        self._room_id,
                        "antigravity",
                        "Antigravity",
                        "tool",
                        title,
                        body,
                        meta="error" if has_err else "done",
                        task_id=f"agstep:{task_id}:{s_idx}",
                    )
            return

        if etype == "result":
            res = ev.get("result")
            if not isinstance(res, dict):
                return
            task_id = self._active_task_id
            model = self._active_model
            was_interrupted = self._interrupted
            gen_sec = self._gen_duration_sec
            ctx_toks = self._last_context_tokens
            stderr_copy = list(self._stderr_tail)
            started_wall_ms = self._started_wall_ms

            # Compute per-turn usage delta from session-cumulative result.usage (persisted across child restarts)
            u = res.get("usage") if isinstance(res.get("usage"), dict) else {}
            cum_in = int(u.get("input_tokens") or 0)
            cum_cache = int(u.get("cache_read_tokens") or 0)
            cum_out = int(u.get("output_tokens") or 0)
            conv_id = str(res.get("conversation_id") or self._resume_id or "").strip()

            if conv_id and (cum_in + cum_cache + cum_out) > 0:
                try:
                    gross_in, d_cache, d_out = self._hub.consume_ag_usage_delta(
                        conv_id,
                        room_id=self._room_id,
                        model=model,
                        cum_uncached_in=cum_in,
                        cum_cache_read=cum_cache,
                        cum_out=cum_out,
                    )
                except Exception:
                    d_in = max(0, cum_in - self._cum_usage["input_tokens"])
                    d_cache = max(0, cum_cache - self._cum_usage["cache_read_tokens"])
                    d_out = max(0, cum_out - self._cum_usage["output_tokens"])
                    gross_in = d_in + d_cache
            else:
                d_in = max(0, cum_in - self._cum_usage["input_tokens"])
                d_cache = max(0, cum_cache - self._cum_usage["cache_read_tokens"])
                d_out = max(0, cum_out - self._cum_usage["output_tokens"])
                gross_in = d_in + d_cache

            self._cum_usage = {
                "input_tokens": max(self._cum_usage["input_tokens"], cum_in),
                "cache_read_tokens": max(self._cum_usage["cache_read_tokens"], cum_cache),
                "output_tokens": max(self._cum_usage["output_tokens"], cum_out),
            }
            self._last_step_cum_gross = max(self._last_step_cum_gross, cum_in + cum_cache)

            remaining_parts: list[str] = []
            for idx in sorted(self._step_texts.keys()):
                if idx not in self._flushed_steps:
                    part = (self._step_texts.get(idx) or "").strip()
                    if part:
                        remaining_parts.append(part)
                    self._flushed_steps.add(idx)

            flushed_any = len(self._flushed_steps) > 0 and any(
                bool((self._step_texts.get(idx) or "").strip()) for idx in self._flushed_steps
            )

            self._live_items.clear()
            self._running = False
            self._active_task_id = ""
            self._started_wall_ms = 0

            if not task_id:
                return

            if conv_id:
                try:
                    self._hub.update_room(self._room_id, agConversationId=conv_id)
                    self._hub.upsert_ag_session(
                        conv_id,
                        room_id=self._room_id,
                        title=self._active_prompt_title,
                        model=model,
                        cwd=self._active_cwd,
                    )
                except Exception:
                    pass

            if gross_in + d_out > 0:
                eff_sec = gen_sec if gen_sec > 0.05 else float(res.get("duration_seconds") or 1.0)
                dur_ms = max(250, int(eff_sec * 1000))
                try:
                    self._hub.record_token_ledger(
                        room_id=self._room_id,
                        task_id=task_id,
                        provider="antigravity",
                        model=model,
                        input_tokens=gross_in,
                        cached_input_tokens=d_cache,
                        output_tokens=d_out,
                        duration_ms=dur_ms,
                        session_id=conv_id,
                    )
                except Exception as exc:
                    _log(f"record_token_ledger failed: {exc}")

            if ctx_toks > 0:
                try:
                    self._hub.update_room(self._room_id, agContextTokens=ctx_toks)
                except Exception:
                    pass
            elif gross_in > 0:
                try:
                    self._hub.update_room(self._room_id, agContextTokens=gross_in)
                except Exception:
                    pass

            status = str(res.get("status") or "ERROR").upper()
            resp_text = str(res.get("response") or "").strip()

            if status == "SUCCESS":
                final_bubble = "\n\n".join(remaining_parts).strip()
                if not final_bubble and not flushed_any and resp_text:
                    final_bubble = resp_text
                posted_seq = 0
                if final_bubble:
                    posted = self._hub.add_message(
                        self._room_id,
                        "antigravity",
                        "Antigravity",
                        "assistant",
                        "Antigravity",
                        final_bubble,
                        meta=task_id,
                        task_id=task_id,
                    )
                    posted_seq = int(posted.get("seq") or 0)
                self._hub.complete_task(task_id, resp_text or final_bubble)

                # Explicit @claude / @codex mentions in AG's final reply wake target if not already dispatched this turn
                reply_for_mentions = final_bubble or resp_text
                mentions = extract_mentions(reply_for_mentions, exclude_sender="antigravity")
                if mentions:
                    recent_tasks = self._hub.list_recent_tasks(self._room_id, limit=6)
                    already_dispatched = {
                        str(t.get("target") or "")
                        for t in recent_tasks
                        if t.get("sender") == "antigravity_director"
                        and int(t.get("createdAtMs") or 0) >= started_wall_ms
                    }
                    for tgt in mentions:
                        if tgt in already_dispatched:
                            continue
                        self._hub.enqueue_wake_event(
                            self._room_id,
                            "antigravity",
                            tgt,
                            reason="explicit_mention",
                            summary_text=reply_for_mentions[:12000],
                            task_id=task_id,
                            msg_seq=posted_seq,
                            dedup_key=f"ag_mention:{task_id}:{tgt}",
                        )
            elif not was_interrupted:
                raw_err = str(res.get("error") or f"status={status}")
                orig_prompt = self._active_prompt
                orig_cl_online = self._active_claude_online
                already_retried = self._retried_stale_conv
                had_conv_id = bool(self._resume_id)
                if had_conv_id and not already_retried and self._is_stale_conversation_error(raw_err, stderr_copy):
                    _log(f"[{self._room_id}] Result reported stale AG trajectory; auto-rebuilding same-model session...")
                    self._close_proc_unlocked(terminate=True)
                    self._recover_stale_conversation_async(task_id, orig_prompt, orig_cl_online, run_gen)
                    return
                err_body = _format_quota_or_model_error(
                    model,
                    raw_err,
                    stderr_copy,
                )
                self._hub.add_message(
                    self._room_id,
                    "antigravity",
                    "Antigravity",
                    "error",
                    f"Antigravity 执行中断 ({model})",
                    err_body,
                    meta=task_id,
                    task_id=task_id,
                )
                self._hub.fail_task(task_id, err_body)

    def interrupt(self) -> dict[str, Any]:
        with self._lock:
            was_running = self._running
            task_id = self._active_task_id
            self._run_gen += 1
            self._interrupted = True
            self._running = False
            self._active_task_id = ""
            self._started_wall_ms = 0
            self._live_items.clear()
            self._close_proc_unlocked(terminate=True)
        if was_running and task_id:
            self._hub.add_message(
                self._room_id,
                "antigravity",
                "Antigravity",
                "reasoning",
                "已手动中断当前轮次",
                "用户主动中断了 Antigravity 总指挥的执行，会话上下文已保留，下一条消息将继续衔接。",
                meta=task_id,
                task_id=f"agint:{task_id}",
            )
            self._hub.fail_task(task_id, "Interrupted by user", status="cancelled")
        return {"ok": True, "interrupted": was_running, "taskId": task_id}

    def reset_session(self) -> dict[str, Any]:
        with self._lock:
            task_id = self._active_task_id
            self._run_gen += 1
            self._interrupted = True
            self._running = False
            self._active_task_id = ""
            self._started_wall_ms = 0
            self._live_items.clear()
            if task_id:
                self._hub.fail_task(task_id, "Antigravity 会话已重置。", status="cancelled")
            self._close_proc_unlocked(terminate=True)
            updated = self._hub.update_room(self._room_id, agConversationId="", agContextTokens=0)
        return {"ok": True, "room": updated}

    def get_health(self) -> dict[str, Any]:
        room = self._hub.get_or_create_room(self._room_id)
        try:
            resolve_agy_binary()
            ready = True
        except Exception:
            ready = False
        with self._lock:
            running = self._running
            active_tid = self._active_task_id
            started_ms = self._started_wall_ms if running else 0
            connected = self._proc is not None and self._proc.poll() is None
        return {
            "ready": ready,
            "connected": connected,
            "running": running,
            "activeTaskId": active_tid or None,
            "activeStartedAtMs": started_ms or None,
            "model": room.get("agModel") or DEFAULT_AG_MODEL,
            "effort": room.get("agEffort") or "",
            "conversationId": room.get("agConversationId") or "",
            "permMode": room.get("agPermMode") or "readonly_commander",
            "orchestrateMode": room.get("agOrchestrateMode") or "auto_orchestrate",
        }

    def get_live_state(self) -> dict[str, Any]:
        with self._lock:
            if not self._running:
                return {
                    "running": False,
                    "activeTaskId": None,
                    "activeStartedAtMs": None,
                    "liveItems": [],
                    "liveTurnUsage": None,
                }
            items = [dict(v) for v in self._live_items.values()]
            est_out = int(round(self._cjk_chars * 0.72 + self._other_chars / 3.6))
            burst_out = int(round(self._burst_cjk * 0.72 + self._burst_other / 3.6))
            now_mono = time.monotonic()
            rate = 0.0
            if burst_out >= 14 and self._burst_start_mono > 0 and (now_mono - self._last_delta_mono) <= 3.0:
                burst_dt = self._last_delta_mono - self._burst_start_mono
                if burst_dt >= 0.45:
                    cand = round(burst_out / burst_dt, 1)
                    if 2.0 <= cand <= 400.0:
                        rate = cand
            live_usage: dict[str, Any] | None = None
            if est_out > 0 or rate > 0 or self._started_wall_ms > 0:
                live_usage = {
                    "provider": "antigravity",
                    "model": self._active_model,
                    "turnId": self._active_task_id,
                    "totalTokens": est_out,
                    "outputTokens": est_out,
                    "tokPerSec": rate,
                    "startedAtMs": self._started_wall_ms,
                    "running": True,
                }
            return {
                "running": True,
                "activeTaskId": self._active_task_id,
                "activeStartedAtMs": self._started_wall_ms or None,
                "liveItems": items,
                "liveTurnUsage": live_usage,
            }

    def close(self) -> None:
        with self._lock:
            self._interrupted = True
            self._running = False
            self._live_items.clear()
            self._close_proc_unlocked(terminate=True)


class AgyBridgeManager:
    """Thread-safe pool of per-room `AgyRoomRunner` instances."""

    def __init__(self, hub: HubStore) -> None:
        self._hub = hub
        self._lock = threading.RLock()
        self._runners: dict[str, AgyRoomRunner] = {}

    def _get_runner(self, room_id: str) -> AgyRoomRunner:
        rid = (room_id or "default").strip() or "default"
        with self._lock:
            r = self._runners.get(rid)
            if r is None:
                r = AgyRoomRunner(self._hub, rid)
                self._runners[rid] = r
            return r

    def send_prompt(self, room_id: str, prompt: str, task_id: str, claude_online: bool = False) -> dict[str, Any]:
        return self._get_runner(room_id).send_prompt(prompt=prompt, task_id=task_id, claude_online=claude_online)

    def try_send_wake_prompt(
        self, room_id: str, prompt: str, create_task: Callable[[], str], claude_online: bool = False,
    ) -> dict[str, Any] | None:
        return self._get_runner(room_id).try_send_wake_prompt(prompt, create_task, claude_online=claude_online)

    def interrupt(self, room_id: str) -> dict[str, Any]:
        return self._get_runner(room_id).interrupt()

    def reset_room_session(self, room_id: str) -> dict[str, Any]:
        return self._get_runner(room_id).reset_session()

    def get_health(self, room_id: str) -> dict[str, Any]:
        return self._get_runner(room_id).get_health()

    def get_live_state(self, room_id: str) -> dict[str, Any]:
        return self._get_runner(room_id).get_live_state()

    def close_all(self) -> None:
        with self._lock:
            runners = list(self._runners.values())
            self._runners.clear()
        for r in runners:
            try:
                r.close()
            except Exception:
                pass
