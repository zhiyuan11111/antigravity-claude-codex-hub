#!/usr/bin/env python3
"""Zero-dependency MCP stdio server + MCP App UI bridging Antigravity to `codex app-server`."""

from __future__ import annotations

import base64
from contextlib import nullcontext
import hashlib
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
import io
import json
import mimetypes
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import tomllib
from typing import Any
from urllib.parse import unquote
import uuid

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from agy_bridge import AgyBridgeManager, DEFAULT_AG_MODEL, list_agy_models  # noqa: E402
from claude_cli_bridge import ClaudeCliBridgeManager  # noqa: E402
from claude_wakeup import (  # noqa: E402
    focus_claude_desktop,
    inspect_claude_window,
    new_claude_chat,
    read_claude_model_state,
    set_claude_model_state,
    wake_claude_desktop,
)
from hub_http_server import _UI_INTENT, _require_panel  # noqa: E402
from hub_store import (  # noqa: E402
    DEFAULT_CWD, DEFAULT_ROOM_ID, SWARM_MAX_WORKERS, SWARM_COORDINATION_RULE, VALID_CODEX_SERVICE_TIERS, HubStore, default_task_kind, dispatch_role_error,
    estimate_text_tokens, extract_mentions, ide_wake_marker, plan_handoff_status, room_roles,
)
from ide_bridge import IdeConversationBridge  # noqa: E402
from codex_cli_bridge import CodexCliBridge, codex_config_defaults, codex_coordinator_prompt, swarm_tool_policy  # noqa: E402
from dot_bridge import DotBridgeManager  # noqa: E402
from gemini_web_bridge import GeminiWebBridgeManager  # noqa: E402
from git_checkpoint_service import (  # noqa: E402
    checkpoint_binding_error,
    cleanup_tab_worktree,
    commit_git_changes,
    create_git_checkpoint,
    create_tab_worktree,
    get_git_file_diff,
    get_git_status_and_summary,
    merge_tab_worktree,
    restore_git_checkpoint,
)
from remote_hub_mcp import RemoteMcpManager  # noqa: E402
from swarm_engine import SwarmEngine  # noqa: E402


CODEX_HOME = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
DEFAULT_MONITOR_TURN_LIMIT = 6
DEFAULT_THREAD_HISTORY_LIMIT = 8
MAX_EVENT_BUFFER = 5000
MAX_HISTORY_TEXT_LEN = 6000

MONITOR_APP_URI = "ui://codex-app-bridge/monitor.html"
MONITOR_MIME_TYPE = "text/html;profile=mcp-app"
DEFAULT_MONITOR_HTML = Path(__file__).with_name("monitor.html")
MCP_PLUGIN_SERVER_NAME = "codex-app-bridge_codex"


def _read_disk_plugin_version() -> str:
    try:
        raw = json.loads((_HERE / "plugin.json").read_text(encoding="utf-8-sig"))
        ver = str(raw.get("version") or "").strip()
        return ver or "0.0.0"
    except Exception:
        return "0.0.0"


BOOT_PLUGIN_VERSION = _read_disk_plugin_version()


def log_err(msg: str) -> None:
    """Write diagnostics to stderr without polluting MCP stdout."""
    sys.stderr.write(f"[codex-app-bridge] {msg}\n")
    sys.stderr.flush()


def validate_codex_config() -> None:
    """Validate ~/.codex/config.toml syntax if present (speed tiers are user-configurable in Settings)."""
    config_path = CODEX_HOME / "config.toml"
    if not config_path.is_file():
        return
    try:
        with config_path.open("rb") as fh:
            tomllib.load(fh)
    except Exception as exc:
        log_err(f"Warning: could not parse {config_path}: {exc}")


def read_codex_config_defaults() -> dict[str, str]:
    """Read default model, reasoning effort, approval policy, and sandbox mode from ~/.codex/config.toml safely."""
    return codex_config_defaults(CODEX_HOME)


def _to_sandbox_policy_obj(sandbox: str | None) -> dict[str, Any] | None:
    s = str(sandbox or "").strip().lower()
    if s in ("danger-full-access", "dangerfullaccess"):
        return {"type": "dangerFullAccess"}
    if s in ("workspace-write", "workspacewrite"):
        return {"type": "workspaceWrite"}
    if s in ("read-only", "readonly"):
        return {"type": "readOnly"}
    return None


def _can_resume_swarm_commander(room: dict[str, Any]) -> bool:
    return (
        bool(room.get("swarmEnabled")) and not room.get("swarmDone")
        and room.get("agOrchestrateMode") == "auto_orchestrate"
        and default_task_kind(room, "codex", coordinator_turn=True) == "orchestrate"
    )


def _apply_codex_task_kind(params: dict[str, Any], kind: str) -> None:
    if kind in ("plan", "review"):
        params["approvalPolicy"] = "never"
        params["sandboxPolicy"] = {"type": "readOnly"}
        instruction = (
            "请在只读权限下审阅并提供复核结论，保持工作区原样。"
            if kind == "review" else "请在只读权限下给出可执行方案及验收方法，保持工作区原样。"
        )
        params["input"][0]["text"] = instruction + "\n\n" + params["input"][0]["text"]


def _room_for_codex_thread(hub: HubStore, thread_id: str, room_id: str = "") -> dict[str, Any] | None:
    if room_id:
        room = hub.get_room(room_id)
        if room is None or room.get("codexThreadId") != thread_id:
            raise ValueError("Codex thread does not belong to the requested room")
        return room
    return hub.find_room_by_codex_thread(thread_id)


def resolve_codex_binary() -> str:
    """Locate the newest Codex CLI executable/shim safely (auto-prefers newer Codex Desktop AppX vs npm)."""
    try:
        from codex_cli_bridge import resolve_codex_cli_binary

        found = resolve_codex_cli_binary()
        if found:
            return found
    except Exception:
        pass
    env_bin = os.environ.get("CODEX_CLI_PATH")
    if env_bin and Path(env_bin).exists():
        return env_bin
    for name in ("codex.exe", "codex.cmd", "codex"):
        found = shutil.which(name)
        if found:
            return found
    npm_cmd = Path.home() / "AppData" / "Roaming" / "npm" / "codex.cmd"
    if npm_cmd.exists():
        return str(npm_cmd)
    raise FileNotFoundError(
        "Cannot locate `codex` CLI on PATH, WindowsApps Codex Desktop, or AppData\\Roaming\\npm\\codex.cmd."
    )


def _extract_thread_turn(params: Any) -> tuple[str | None, str | None]:
    if not isinstance(params, dict):
        return None, None
    thread_id = params.get("threadId")
    if not thread_id and isinstance(params.get("thread"), dict):
        thread_id = params["thread"].get("id")
    turn_id = params.get("turnId")
    if not turn_id and isinstance(params.get("turn"), dict):
        turn_id = params["turn"].get("id")
    return thread_id, turn_id


def _truncate_text(text: str, limit: int = MAX_HISTORY_TEXT_LEN) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... (truncated {len(text) - limit} chars)"


def _extract_user_inputs_text(content: Any) -> str:
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for c in content:
        if not isinstance(c, dict):
            continue
        ctype = c.get("type")
        if ctype == "text" and isinstance(c.get("text"), str):
            parts.append(c["text"])
        elif ctype in ("image", "localImage"):
            raw_ref = str(c.get("path") or c.get("url") or c.get("fileId") or "").strip()
            if ctype == "localImage" and raw_ref:
                p_obj = Path(raw_ref)
                parts.append(f"![{p_obj.name or 'image'}]({p_obj.as_posix()})")
            else:
                parts.append(f"[image: {raw_ref}]")
        elif ctype in ("skill", "mention"):
            parts.append(f"[{ctype}: {c.get('name') or c.get('path') or ''}]")
    return "\n".join(p for p in parts if p)


def _resolve_codex_sender_name(thread_meta: dict[str, Any] | None) -> str:
    return "Codex"


def _resolve_default_user_sender(thread_meta: dict[str, Any] | None) -> tuple[str, str]:
    if isinstance(thread_meta, dict):
        originator = str(thread_meta.get("originator") or "").lower()
        source = str(thread_meta.get("source") or "").lower()
        if "cli" in originator or source == "cli":
            return "cli", "用户 (CLI)"
        if "exec" in originator or source == "exec":
            return "exec", "用户 (Exec)"
    return "desktop", "用户 (桌面端)"


def _compact_cmd_title(cmd: str, fallback: str) -> str:
    one_line = " ".join(cmd.split())
    if not one_line:
        return fallback
    if len(one_line) > 160:
        one_line = one_line[:157] + "..."
    return f"命令: {one_line}"


def normalize_turn_items(
    turns: list[dict[str, Any]],
    thread_meta: dict[str, Any] | None = None,
    turn_senders: dict[str, str] | None = None,
    turns_usage: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Convert raw app-server Turn objects into compact UI feed items."""
    out: list[dict[str, Any]] = []
    codex_name = _resolve_codex_sender_name(thread_meta)
    default_sender, default_sender_name = _resolve_default_user_sender(thread_meta)

    for turn in turns:
        if not isinstance(turn, dict):
            continue
        turn_id = str(turn.get("id") or "")
        turn_short = turn_id[:8] if turn_id else ""
        turn_ts_s = turn.get("completedAt") or turn.get("startedAt")
        turn_ts_ms = int(turn_ts_s * 1000) if isinstance(turn_ts_s, (int, float)) else None
        recorded_sender = (turn_senders or {}).get(turn_id)
        items = turn.get("items") or []
        turn_entries: list[dict[str, Any]] = []
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "")
            item_id = str(item.get("id") or f"{turn_id}:{idx}")
            item_ts = item.get("completedAtMs") or item.get("startedAtMs") or turn_ts_ms

            if itype == "userMessage":
                text = _extract_user_inputs_text(item.get("content"))
                if text:
                    client_id = str(item.get("clientId") or "")
                    if client_id.startswith("panel:") or recorded_sender == "panel":
                        sender, sender_name = "panel", "我"
                    elif client_id.startswith("antigravity:") or recorded_sender == "antigravity":
                        sender, sender_name = "antigravity", "Antigravity"
                    else:
                        sender, sender_name = default_sender, default_sender_name
                    entry: dict[str, Any] = {
                        "key": f"user:{turn_id}:{item_id}",
                        "kind": "user",
                        "sender": sender,
                        "senderName": sender_name,
                        "title": sender_name,
                        "meta": turn_short,
                        "tsMs": item_ts,
                        "text": _truncate_text(text),
                    }
                    if ":hub_" in client_id or ":handoff_" in client_id:
                        entry["fromHub"] = True
                    turn_entries.append(entry)
            elif itype == "reasoning":
                summary_parts = [s for s in (item.get("summary") or []) if isinstance(s, str)]
                content_parts = [c for c in (item.get("content") or []) if isinstance(c, str)]
                text = "\n".join(summary_parts or content_parts)
                if text.strip():
                    turn_entries.append({
                        "key": f"reason:{turn_id}:{item_id}",
                        "kind": "reasoning",
                        "sender": "codex",
                        "senderName": codex_name,
                        "title": "思考过程",
                        "meta": turn_short,
                        "tsMs": item_ts,
                        "text": _truncate_text(text, 800),
                    })
            elif itype == "agentMessage":
                text = str(item.get("text") or "")
                if text:
                    turn_entries.append({
                        "key": f"msg:{turn_id}:{item_id}",
                        "kind": "assistant",
                        "sender": "codex",
                        "senderName": codex_name,
                        "title": codex_name,
                        "meta": turn_short,
                        "tsMs": item_ts,
                        "text": _truncate_text(text),
                    })
            elif itype == "commandExecution":
                cmd = str(item.get("command") or "")
                output = str(item.get("aggregatedOutput") or "")
                exit_code = item.get("exitCode")
                status = str(item.get("status") or "")
                meta = f"exit={exit_code}" if exit_code is not None else status or turn_short
                turn_entries.append({
                    "key": f"cmd:{turn_id}:{item_id}",
                    "kind": "tool",
                    "sender": "codex",
                    "senderName": codex_name,
                    "title": _compact_cmd_title(cmd, f"命令: {item_id}"),
                    "meta": meta,
                    "tsMs": item_ts,
                    "text": _truncate_text(output, 600) if output else f"cwd: {item.get('cwd') or ''}",
                })
            elif itype == "fileChange":
                changes = item.get("changes") or []
                lines: list[str] = []
                for ch in changes[:15]:
                    if isinstance(ch, dict):
                        lines.append(f"{ch.get('kind', '')} {ch.get('path', '')}".strip())
                turn_entries.append({
                    "key": f"file:{turn_id}:{item_id}",
                    "kind": "tool",
                    "sender": "codex",
                    "senderName": codex_name,
                    "title": f"文件变更 ({len(changes)})",
                    "meta": str(item.get("status") or turn_short),
                    "tsMs": item_ts,
                    "text": "\n".join(lines) if lines else "file changes",
                })
            elif itype == "plan":
                text = str(item.get("text") or "")
                if text:
                    turn_entries.append({
                        "key": f"plan:{turn_id}:{item_id}",
                        "kind": "reasoning",
                        "sender": "codex",
                        "senderName": codex_name,
                        "title": "计划",
                        "meta": turn_short,
                        "tsMs": item_ts,
                        "text": _truncate_text(text, 2000),
                    })
            elif itype in ("mcpToolCall", "dynamicToolCall"):
                tool_name = str(item.get("tool") or item.get("name") or itype)
                server = str(item.get("server") or item.get("namespace") or "")
                label = f"{server}.{tool_name}" if server else tool_name
                turn_entries.append({
                    "key": f"mcp:{turn_id}:{item_id}",
                    "kind": "tool",
                    "sender": "codex",
                    "senderName": codex_name,
                    "title": f"工具: {label}",
                    "meta": str(item.get("status") or turn_short),
                    "tsMs": item_ts,
                    "text": _truncate_text(json.dumps(item.get("arguments", {}), ensure_ascii=False), 800),
                })

        if turn.get("error"):
            turn_entries.append({
                "key": f"turnerr:{turn_id}",
                "kind": "error",
                "sender": "codex",
                "senderName": codex_name,
                "title": "轮次错误",
                "meta": turn_short,
                "tsMs": turn_ts_ms,
                "text": _truncate_text(json.dumps(turn["error"], ensure_ascii=False), 2000),
            })

        # Attach exact per-turn token usage & speed to all Codex assistant bubbles of this turn
        t_usage = (turns_usage or {}).get(turn_id)
        if t_usage and turn_entries:
            attached = False
            for e in turn_entries:
                if e.get("sender") == "codex" and e.get("kind") == "assistant":
                    e["turnUsage"] = t_usage
                    attached = True
            if not attached:
                for e in reversed(turn_entries):
                    if e.get("sender") == "codex":
                        e["turnUsage"] = t_usage
                        break

        # Cap intermediate tool/reasoning steps per turn to latest 15 while preserving 100% of user/assistant/error bubbles.
        step_idxs = [i for i, e in enumerate(turn_entries) if e.get("kind") in ("tool", "reasoning")]
        if len(step_idxs) > 15:
            drop_set = set(step_idxs[:-15])
            first_kept_idx = step_idxs[-15]
            dropped = len(drop_set)
            summary_entry = {
                "key": f"summary:{turn_id}",
                "kind": "reasoning",
                "sender": "codex",
                "senderName": codex_name,
                "title": f"已折叠更早的 {dropped} 项中间操作",
                "meta": turn_short,
                "tsMs": turn_entries[first_kept_idx].get("tsMs") or turn_ts_ms,
                "text": f"本轮共执行 {len(step_idxs)} 项命令/思考步骤，已保留最近 15 项详情。",
            }
            for i, e in enumerate(turn_entries):
                if i in drop_set:
                    continue
                if i == first_kept_idx:
                    out.append(summary_entry)
                out.append(e)
        else:
            out.extend(turn_entries)
    return out


class CodexRpcError(RuntimeError):
    def __init__(self, method: str, error: Any) -> None:
        self.error = error
        super().__init__(f"app-server error for {method}: {json.dumps(error, ensure_ascii=False)}")


class AppServerBridge:
    """Thread-safe JSONL client managing a persistent `codex app-server --stdio` child."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._connect_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._conn_gen = 0
        self._connection_threads: dict[int, dict[str, str]] = {}
        self._room_thread_locks: dict[str, Any] = {}
        self._event_cond = threading.Condition()
        self._proc: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self._initialized = False
        self._next_id = 0
        self._pending: dict[int, dict[str, Any]] = {}
        self._events: deque[dict[str, Any]] = deque(maxlen=MAX_EVENT_BUFFER)
        self._seq = 0
        self._pending_server_requests: dict[str, dict[str, Any]] = {}
        self._active_turns: dict[str, tuple[int, str]] = {}
        self._turn_generations: dict[str, int] = {}
        self._disconnected_turns: dict[str, str] = {}
        self._approval_first_gen: dict[str, int] = {}
        self._last_active_thread_id: str | None = None
        self._last_activity_seq: int = 0
        self._turn_senders: dict[str, str] = {}
        self._cached_models: list[dict[str, Any]] | None = None
        self._claude_probe_cache: tuple[float, dict[str, Any]] = (0.0, {})
        self._claude_model_cache: tuple[float, dict[str, str]] = (0.0, {"model": "", "effort": ""})
        self._ide_convs_cache: tuple[float, list[dict[str, Any]]] = (0.0, [])
        self._room_status_cache: tuple[float, dict[str, dict[str, Any]]] = (0.0, {})
        self._swarm_status_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._telemetry_cache: dict[tuple[str, ...], tuple[int, dict[str, Any]]] = {}
        self._telemetry_refreshing: set[tuple[str, ...]] = set()
        self._token_map_sent_ts: dict[str, float] = {}
        self._live_stream_stats: dict[str, dict[str, Any]] = {}
        self.hub = HubStore()
        self.agy = AgyBridgeManager(self.hub)
        self.claude_cli = ClaudeCliBridgeManager(self.hub)
        self.codex_cli = CodexCliBridge(self.hub, codex_home=CODEX_HOME)
        self._is_ui_host = False
        self.dot = DotBridgeManager(self.hub, is_ui_host_fn=lambda: self._is_ui_host)
        self.gemini_web = GeminiWebBridgeManager(self.hub)
        self.remote_mcp = RemoteMcpManager(self.hub)
        self.swarm = SwarmEngine(self.hub, self.codex_cli, is_ui_host_fn=lambda: self._is_ui_host)
        self.ide = IdeConversationBridge()
        self.telemetry = self.codex_cli.telemetry
        self._codex_turn_to_task: dict[str, str] = {}
        self._codex_turn_rooms: dict[str, str] = {}
        self._pending_turn_starts: dict[str, dict[str, Any]] = {}
        self._codex_turn_texts: dict[str, list[str]] = {}
        self._codex_turn_steps: dict[str, list[str]] = {}
        self._all_codex_turn_texts: dict[str, list[str]] = {}
        self._seen_completed_codex_turns: dict[str, str] = {}
        self._recent_started_threads: dict[str, dict[str, Any]] = {}
        self._last_ext_check_mono: float = 0.0
        self._handoff_orphan_since: float = 0.0
        self._gateway_boot_started: bool = False
        self._handoff_stop = threading.Event()
        self._handoff_thread: threading.Thread | None = None

    def mark_ui_host(self) -> None:
        self._is_ui_host = True
        try:
            self.hub.touch_ui_bridge_heartbeat(os.getpid(), ttl_ms=6000)
        except Exception:
            pass
        try:
            self.swarm.start_background_loop()
        except Exception:
            pass
        if not self._gateway_boot_started and not os.environ.get("COLLAB_DESKTOP_HOME"):
            with self._lock:
                if not self._gateway_boot_started:
                    self._gateway_boot_started = True
                    threading.Thread(
                        target=self._auto_start_gateway_bg,
                        name="hub-gateway-autostart",
                        daemon=True,
                    ).start()

    def _auto_start_gateway_bg(self) -> None:
        try:
            from hub_http_server import ensure_standalone_http_server
            ensure_standalone_http_server(
                self,
                dispatch_tool,
                load_monitor_html,
                version=BOOT_PLUGIN_VERSION,
            )
        except Exception as exc:
            log_err(f"Auto-start standalone HTTP/WS server skipped: {exc}")
        try:
            rm_cfg = self.remote_mcp.engine.get_config()
            self.dot.ensure_gateway_running(
                remote_mcp_enabled=bool(rm_cfg.get("enabled", True)),
                remote_mcp_port=int(rm_cfg.get("port") or 8766),
            )
            # Warm cached health states once gateway is up so first UI poll stays instant
            self.dot.get_health(force=True)
            self.remote_mcp.get_status(force=True)
        except Exception as exc:
            log_err(f"Auto-start merged gateway skipped/failed: {exc}")

    def record_started_thread(self, thread_obj: Any, fallback_cwd: str = "") -> None:
        """Remember newly started (still-empty) Codex threads so thread/list shows them immediately."""
        if not isinstance(thread_obj, dict):
            return
        tid = str(thread_obj.get("id") or "").strip()
        if not tid:
            return
        now_s = int(time.time())
        entry = {
            "id": tid,
            "name": str(thread_obj.get("name") or "").strip() or f"新空白会话 · {tid[:8]}",
            "preview": str(thread_obj.get("preview") or ""),
            "cwd": str(thread_obj.get("cwd") or fallback_cwd or ""),
            "createdAt": int(thread_obj.get("createdAt") or now_s),
            "updatedAt": int(thread_obj.get("updatedAt") or now_s),
            "ephemeral": bool(thread_obj.get("ephemeral", False)),
            "_recordedAt": time.time(),
        }
        with self._lock:
            self._recent_started_threads[tid] = entry
            if len(self._recent_started_threads) > 24:
                oldest = sorted(self._recent_started_threads.items(), key=lambda kv: float(kv[1].get("_recordedAt") or 0))
                for old_id, _ in oldest[: len(self._recent_started_threads) - 24]:
                    self._recent_started_threads.pop(old_id, None)

    def list_codex_threads(self, limit: int, sort_key: str = "updated_at", cursor: str = "") -> Any:
        """Keep native pagination intact when temporary empty threads occupy the first page."""
        if os.environ.get("COLLAB_DESKTOP_HOME") and not any(r.get("codexEngine")=="app_server" for r in self.hub.list_rooms()):
            return {"data":[], "nextCursor": None}
        limit = max(1, min(100, limit))
        native_cursor = cursor or None
        inserted: list[str] = []
        if cursor.startswith("bridge:"):
            try:
                native_cursor, inserted = json.loads(base64.urlsafe_b64decode(cursor[7:]))
                if (native_cursor is not None and not isinstance(native_cursor, str)) or (
                    not isinstance(inserted, list) or not all(isinstance(tid, str) for tid in inserted)
                ):
                    raise ValueError("invalid cursor payload")
            except (ValueError, TypeError) as exc:
                raise ValueError("Invalid Codex thread cursor") from exc

        def native_page(size: int, position: str | None) -> Any:
            params: dict[str, Any] = {"limit": size, "sortKey": sort_key}
            if position:
                params["cursor"] = position
            return self.request("thread/list", params)

        result = native_page(limit, native_cursor)
        if not isinstance(result, dict):
            return result
        data = result.get("data")
        entries = [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []
        native_next = result.get("nextCursor")
        synthetic: list[dict[str, Any]] = []
        if not cursor:
            seen = {str(row.get("id") or "") for row in entries}
            expired = time.time() - 14400
            with self._lock:
                for tid, rec in list(self._recent_started_threads.items()):
                    if tid in seen or rec["_recordedAt"] < expired:
                        del self._recent_started_threads[tid]
                    else:
                        synthetic.append({k: v for k, v in rec.items() if k != "_recordedAt"})
            synthetic.sort(key=lambda row: int(row["updatedAt"]), reverse=True)
            synthetic = synthetic[:limit]
            inserted = [row["id"] for row in synthetic]
            remaining = limit - len(synthetic)
            if remaining == 0 and (entries or native_next):
                # The first page contained only synthetic entries. Start native paging at the beginning.
                native_next = ""
            elif 0 < remaining < len(entries):
                trimmed = native_page(remaining, None)
                if not isinstance(trimmed, dict):
                    raise RuntimeError("Could not page Codex threads")
                data = trimmed.get("data")
                entries = [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []
                native_next = trimmed.get("nextCursor")
        blocked = set(inserted)
        entries = [row for row in entries if row.get("id") not in blocked]
        if native_next is not None and inserted:
            encoded = base64.urlsafe_b64encode(json.dumps([native_next or None, inserted]).encode("utf-8")).decode("ascii")
            native_next = f"bridge:{encoded}"
        return {**result, "data": (synthetic + entries)[:limit], "nextCursor": native_next}

    def get_claude_health(self, room_id: str = DEFAULT_ROOM_ID) -> dict[str, Any]:
        room = self.hub.get_or_create_room(room_id)
        if str(room.get("claudeEngine") or "desktop") == "cli":
            return self.claude_cli.get_health(room_id)
        st = self.hub.get_claude_status()
        standby = self.hub.is_claude_standing_by(room_id)
        active_model = str(st.get("activeModel") or "")
        active_effort = str(st.get("activeEffort") or "")

        if st.get("online"):
            online = True
            win_state = str(st.get("windowState") or "visible")
            title = str(st.get("title") or "Claude")
            pid = int(st.get("pid") or 0)
            hwnd = 0
        else:
            now = time.monotonic()
            cached_ts, cached_info = self._claude_probe_cache
            if now - cached_ts > 3.0 or not cached_info:
                try:
                    cached_info = inspect_claude_window()
                except Exception as exc:
                    log_err(f"inspect_claude_window failed: {exc}")
                    cached_info = {"online": False, "windowState": "offline", "pid": 0, "title": "", "hwnd": 0}
                self._claude_probe_cache = (now, cached_info)
            online = bool(cached_info.get("online"))
            win_state = str(cached_info.get("windowState") or "offline")
            title = str(cached_info.get("title") or "")
            pid = int(cached_info.get("pid") or 0)
            hwnd = int(cached_info.get("hwnd") or 0)

        if online and win_state == "visible" and not active_model:
            now_m = time.monotonic()
            m_ts, m_val = self._claude_model_cache
            if now_m - m_ts > 15.0:
                try:
                    m_val = read_claude_model_state(hwnd)
                except Exception:
                    m_val = {"model": "", "effort": ""}
                self._claude_model_cache = (now_m, m_val)
            active_model = m_val.get("model") or ""
            active_effort = m_val.get("effort") or ""

        return {
            "online": online,
            "engine": "desktop",
            "permMode": str(room.get("claudePermMode") or "readonly_plan"),
            "windowState": win_state,
            "title": title,
            "standingBy": standby,
            "pid": pid,
            "activeModel": active_model,
            "activeEffort": active_effort,
        }

    @staticmethod
    def _new_live_stat(baseline_total: int = 0) -> dict[str, Any]:
        return {
            "started_ts": time.monotonic(),
            "started_wall_ms": int(time.time() * 1000),
            "first_delta_ts": 0.0,
            "last_delta_ts": 0.0,
            "burst_start_ts": 0.0,
            "burst_cjk_chars": 0,
            "burst_other_chars": 0,
            "cjk_chars": 0,
            "other_chars": 0,
            "baseline_total": int(baseline_total or 0),
            "rpc_turn_total": 0,
            "rpc_last_total": 0,
        }

    def get_live_turn_override(self, thread_id: str | None) -> dict[str, Any] | None:
        if not thread_id:
            return None
        with self._event_cond:
            active_turn = self._active_turn_id(thread_id)
            stat = dict(self._live_stream_stats.get(active_turn) or {}) if active_turn else {}

        ext_info: dict[str, Any] | None = None
        if not active_turn:
            ext_info = self.telemetry.get_external_active_turn(thread_id)
            if not ext_info:
                return None
            active_turn = str(ext_info["turnId"])

        tail = self.telemetry.get_rollout_tail_info(thread_id)
        cjk = int(stat.get("cjk_chars") or 0)
        other = int(stat.get("other_chars") or 0)
        est_out = int(round(cjk * 0.72 + other / 3.6))

        rtu = tail.get("latestTurnUsage") if tail.get("latestTurnId") == active_turn else None
        if not isinstance(rtu, dict):
            rtu = None

        estimated = False
        if rtu and int(rtu.get("total_tokens") or 0) > 0:
            total_tokens = int(rtu["total_tokens"])
        elif int(stat.get("rpc_turn_total") or 0) > 0:
            total_tokens = int(stat["rpc_turn_total"])
        elif int(stat.get("rpc_last_total") or 0) > 0:
            # The last call alone is only a lower bound for a multi-call turn.
            estimated = True
            total_tokens = int(stat["rpc_last_total"])
        elif est_out >= 10:
            estimated = True
            total_tokens = est_out
        else:
            total_tokens = 0

        # Use current uninterrupted text burst for live streaming rate so minutes of tool/command
        # execution inside a long turn never dilute tok/s down to 0.7 tok/s.
        now_mono = time.monotonic()
        burst_start = float(stat.get("burst_start_ts") or 0.0)
        last_ts = float(stat.get("last_delta_ts") or 0.0)
        burst_cjk = int(stat.get("burst_cjk_chars") or 0)
        burst_other = int(stat.get("burst_other_chars") or 0)
        burst_toks = int(round(burst_cjk * 0.72 + burst_other / 3.6))
        tail_rate = float(tail.get("recentTokPerSec") or 0.0) if rtu else 0.0

        rate = 0.0
        if burst_toks >= 18 and burst_start > 0 and (now_mono - last_ts) <= 3.0:
            burst_dt = last_ts - burst_start
            if burst_dt >= 0.45:
                cand = round(burst_toks / burst_dt, 1)
                if 2.0 <= cand <= 350.0:
                    rate = cand
        if rate <= 0:
            rate = tail_rate

        wall_ms = int(stat.get("started_wall_ms") or 0)
        db_start_ms = int(ext_info["startedAtMs"]) if ext_info else self.telemetry.get_turn_start_ms(thread_id, active_turn)
        if db_start_ms > 0 and (wall_ms <= 0 or db_start_ms < wall_ms):
            started_ms = db_start_ms
        else:
            started_ms = wall_ms

        inp = int(rtu.get("input_tokens") or 0) if rtu else 0
        cached = int(rtu.get("cached_input_tokens") or 0) if rtu else 0
        out_toks = int(rtu.get("output_tokens") or 0) if rtu else est_out
        t_ctx_map = self.telemetry.get_turns_model_map(thread_id, [active_turn])
        t_ctx = t_ctx_map.get(active_turn) or {}
        live_model = str(t_ctx.get("model") or tail.get("lastModel") or "")
        live_effort = str(t_ctx.get("effort") or tail.get("lastEffort") or "")
        return {
            "provider": "codex",
            "turnId": active_turn,
            "model": live_model,
            "effort": live_effort,
            "totalTokens": total_tokens,
            "estimated": estimated,
            "inputTokens": inp,
            "uncachedInputTokens": max(0, inp - cached),
            "cachedInputTokens": cached,
            "outputTokens": out_toks,
            "cacheHitPct": round(cached / inp * 100.0, 1) if inp > 0 else 0.0,
            "tokPerSec": rate,
            "startedAtMs": started_ms,
            "running": True,
        }

    def get_thread_permissions(self, thread_id: str | None, room: dict[str, Any] | None = None) -> dict[str, str]:
        base = self.telemetry.get_thread_permissions(thread_id or "")
        if room:
            if room.get("codexApprovalPolicy"):
                base["approvalPolicy"] = str(room["codexApprovalPolicy"])
            if room.get("codexSandbox"):
                base["sandbox"] = str(room["codexSandbox"])
        return base

    @staticmethod
    def _telemetry_key(
        thread_id: str | None, room_id: str, tz_mode: str, room: dict[str, Any],
    ) -> tuple[str, ...]:
        # The same room/thread can be displayed alone or with the full team.
        return (thread_id or "", room_id, tz_mode or "utc8", *(
            str(room.get(k) or "") for k in (
                "viewMode", "codexThreadId", "codexCliSessionId", "claudeCliSessionId",
                "agEngine", "agIdeConversationId", "defaultTarget",
            )
        ))

    def _compute_telemetry_summary(
        self,
        thread_id: str | None,
        room_id: str,
        tz_mode: str,
        room: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        room = room or self.hub.get_room(room_id)
        if not room:
            return {}
        cache_key = self._telemetry_key(thread_id, room_id, tz_mode, room)
        # Windows monotonic() can return the same tick for two independent requests.
        started = time.perf_counter_ns()
        try:
            ag_live_raw = self.agy.get_live_state(room_id).get("liveTurnUsage")
            ag_live = ag_live_raw if isinstance(ag_live_raw, dict) else None
            codex_live = self.get_live_turn_override(thread_id)
            res = self.telemetry.get_summary(
                active_thread_id=thread_id or "",
                room_id=room_id,
                hub_store=self.hub,
                live_override=codex_live,
                ag_live_override=ag_live,
                tz_mode=tz_mode or "utc8",
                room=room,
            )
            with self._lock:
                # A slower poll may finish after a newer manual refresh.
                previous = self._telemetry_cache.get(cache_key)
                if previous and previous[0] > started:
                    res = previous[1]
                else:
                    self._telemetry_cache[cache_key] = (started, res)
                    if len(self._telemetry_cache) > 128:
                        oldest = min(self._telemetry_cache, key=lambda k: self._telemetry_cache[k][0])
                        self._telemetry_cache.pop(oldest, None)
                self._telemetry_refreshing.discard(cache_key)
            return res
        except Exception as exc:
            with self._lock:
                self._telemetry_refreshing.discard(cache_key)
            log_err(f"Telemetry summary failed: {exc}")
            return {}

    def get_telemetry_summary(
        self,
        thread_id: str | None,
        room_id: str = DEFAULT_ROOM_ID,
        tz_mode: str = "utc8",
        *,
        force: bool = False,
        room: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        room = room or self.hub.get_room(room_id)
        if not room:
            return {}
        cache_key = self._telemetry_key(thread_id, room_id, tz_mode, room)
        now_ns = time.perf_counter_ns()
        if not force:
            with self._lock:
                hit = self._telemetry_cache.get(cache_key)
                refreshing = cache_key in self._telemetry_refreshing
            if hit is not None:
                ttl = 2.5 if hit[1].get("liveTurn") or hit[1].get("agLiveTurn") else 15.0
                if now_ns - hit[0] >= ttl * 1_000_000_000 and not refreshing:
                    with self._lock:
                        if cache_key not in self._telemetry_refreshing:
                            self._telemetry_refreshing.add(cache_key)
                            threading.Thread(
                                target=self._compute_telemetry_summary,
                                args=(thread_id, room_id, tz_mode or "utc8", room),
                                name="hub-telemetry-refresh",
                                daemon=True,
                            ).start()
                return hit[1]
            # Cold cache on UI poll: warm asynchronously so poll never stalls 3.5s!
            if not refreshing:
                with self._lock:
                    if cache_key not in self._telemetry_refreshing:
                        self._telemetry_refreshing.add(cache_key)
                        threading.Thread(
                            target=self._compute_telemetry_summary,
                            args=(thread_id, room_id, tz_mode or "utc8", room),
                            name="hub-telemetry-warm",
                            daemon=True,
                        ).start()
            return {}
        return self._compute_telemetry_summary(thread_id, room_id, tz_mode or "utc8", room)

    def get_codex_health(self) -> dict[str, Any]:
        with self._lock:
            proc_alive = self._proc is not None and self._proc.poll() is None and self._initialized
            active_turns = len(self._active_turns)
        if proc_alive:
            return {"ready": True, "connected": True, "activeTurns": active_turns}
        try:
            resolve_codex_binary()
            return {"ready": True, "connected": False, "activeTurns": active_turns}
        except Exception:
            return {"ready": False, "connected": False, "activeTurns": 0}

    def get_effective_ag_health(self, room_id: str = DEFAULT_ROOM_ID) -> dict[str, Any]:
        room = self.hub.get_or_create_room(room_id)
        engine = str(room.get("agEngine") or "ide_chat")
        if engine == "agy_cli":
            h = dict(self.agy.get_health(room_id))
            h["engine"] = "agy_cli"
            return h
        ide_cid = str(room.get("agIdeConversationId") or "").strip()
        st = self.ide.get_conversation_status(ide_cid) if ide_cid else {
            "conversationId": "",
            "exists": False,
            "running": False,
            "activeStartedAtMs": 0,
            "title": "",
            "model": "",
            "contextTokens": 0,
        }
        is_running = bool(st.get("running"))
        started_ms = int(st.get("activeStartedAtMs") or 0) if is_running else 0
        return {
            "ready": True,
            "connected": bool(st.get("exists")),
            "running": is_running,
            "activeTaskId": None,
            "activeStartedAtMs": started_ms if started_ms > 0 else None,
            "engine": "ide_chat",
            "ideConversationId": ide_cid,
            "ideTitle": str(st.get("title") or ""),
            "model": str(st.get("model") or room.get("agModel") or DEFAULT_AG_MODEL),
            "effort": str(room.get("agEffort") or ""),
            "conversationId": ide_cid,
            "permMode": str(room.get("agPermMode") or "readonly_commander"),
            "orchestrateMode": str(room.get("agOrchestrateMode") or "auto_orchestrate"),
            "canCreateIdeConversation": bool(
                os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
                and os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
            ),
        }

    def get_rooms_live_status(self, *, force: bool = False) -> dict[str, dict[str, Any]]:
        """Compute live execution, queue and approval indicators for all rooms."""
        now_m = time.monotonic()
        if not force:
            c_ts, c_val = self._room_status_cache
            if c_val and (now_m - c_ts) < 1.2:
                return c_val
        rooms = self.hub.list_rooms()
        meta_map = self.hub.get_rooms_summary_meta()
        pending_ide_wakes = self.hub.list_pending_ide_wakes()
        pending_ide_rooms = {w["roomId"] for w in pending_ide_wakes}
        remote_app_rooms = {str(a.get("roomId") or "") for a in self.remote_mcp.list_pending_approvals()}
        remote_app_rooms.update(self.hub.swarm_approval_rooms())
        with self._event_cond:
            active_turns = {tid: turn for tid, (_, turn) in self._active_turns.items()}
            live_stats = {k: int((v or {}).get("started_wall_ms") or 0) for k, v in self._live_stream_stats.items()}
            pending_reqs = list(self._pending_server_requests.values())
            disconnected = dict(self._disconnected_turns)
        pending_scopes = {(r.get("roomId"), r.get("threadId")) for r in pending_reqs}

        out: dict[str, dict[str, Any]] = {}
        for rm in rooms:
            rid = rm["id"]
            ctid = str(rm.get("codexThreadId") or "")
            m = meta_map.get(rid) or {}
            ag_h = self.get_effective_ag_health(rid)
            if not ag_h.get("running") and rm.get("agEngine") != "agy_cli":
                ag_h = self.agy.get_live_state(rid)
            running_agents: list[str] = []
            start_candidates: list[int] = []
            if ag_h.get("running"):
                running_agents.append("antigravity")
                ag_start = int(ag_h.get("activeStartedAtMs") or 0)
                if ag_start > 0:
                    start_candidates.append(ag_start)
            cl_cli_live = self.claude_cli.get_live_state(rid)
            if m.get("hasActiveClaude") or (cl_cli_live and cl_cli_live.get("running")):
                running_agents.append("claude")
                cl_start = int(
                    (cl_cli_live.get("activeStartedAtMs") if cl_cli_live and cl_cli_live.get("running") else 0)
                    or m.get("activeClaudeStartedAtMs")
                    or 0
                )
                if cl_start > 0:
                    start_candidates.append(cl_start)
            if ctid:
                if ctid in active_turns and self._codex_event_room(ctid, active_turns[ctid]) == rid:
                    running_agents.append("codex")
                    t_id = active_turns[ctid]
                    s_wall = live_stats.get(t_id, 0)
                    s_db = self.telemetry.get_turn_start_ms(ctid, t_id)
                    cx_start = s_db if (s_db > 0 and (s_wall <= 0 or s_db < s_wall)) else s_wall
                    if cx_start > 0:
                        start_candidates.append(cx_start)
                else:
                    ext = self.telemetry.get_external_active_turn(ctid)
                    if ext and ext["turnId"] != disconnected.get(ctid) and self._codex_event_room(ctid, str(ext["turnId"])) == rid:
                        running_agents.append("codex")
                        if int(ext.get("startedAtMs") or 0) > 0:
                            start_candidates.append(int(ext["startedAtMs"]))
            cli_start = self.codex_cli.active_started_at_ms(rid)
            if cli_start is not None:
                if "codex" not in running_agents:
                    running_agents.append("codex")
                start_candidates.append(cli_start)
            dot_live = self.dot.get_live_state(rid)
            if dot_live and dot_live.get("running"):
                running_agents.append("dot")
                dot_start = int(dot_live.get("activeStartedAtMs") or 0)
                if dot_start > 0:
                    start_candidates.append(dot_start)
            gem_live = self.gemini_web.get_live_state(rid)
            if gem_live and gem_live.get("running"):
                running_agents.append("gemini")
                gem_start = int(gem_live.get("activeStartedAtMs") or 0)
                if gem_start > 0:
                    start_candidates.append(gem_start)
            pending_app = (
                bool(m.get("hasPendingApproval"))
                or (bool(ctid) and (rid, ctid) in pending_scopes)
                or (rid in remote_app_rooms)
            )
            out[rid] = {
                "latestSeq": int(m.get("latestSeq") or 0),
                "swarmSignals": m.get("swarmSignals", []),
                "running": len(running_agents) > 0,
                "pending": bool(m.get("hasPendingTask")),
                "pendingApproval": pending_app,
                "pendingIdeWake": rid in pending_ide_rooms,
                "runningAgents": running_agents,
                "activeStartedAtMs": min(start_candidates) if start_candidates else None,
            }
        self._room_status_cache = (time.monotonic(), out)
        return out

    def list_available_models(self, force_refresh: bool = False) -> list[dict[str, Any]]:
        if os.environ.get("COLLAB_DESKTOP_HOME") and not force_refresh and not any(r.get("codexEngine")=="app_server" for r in self.hub.list_rooms()):
            return []
        now = time.monotonic()
        with self._lock:
            cached_ts = float(getattr(self, "_cached_models_ts", 0.0) or 0.0)
            if self._cached_models is not None and not force_refresh and (now - cached_ts) < 300.0:
                return list(self._cached_models)
        try:
            res = self.request("model/list", {})
            raw_models = res.get("data", []) if isinstance(res, dict) else []
            out: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            for m in raw_models:
                if not isinstance(m, dict) or m.get("hidden"):
                    continue
                mid = str(m.get("id") or m.get("model") or "").strip()
                if not mid or mid in seen_ids:
                    continue
                seen_ids.add(mid)
                raw_efforts = m.get("supportedReasoningEfforts") or []
                efforts = [
                    str(e.get("reasoningEffort")).strip()
                    for e in raw_efforts
                    if isinstance(e, dict) and e.get("reasoningEffort")
                ]
                out.append(
                    {
                        "id": mid,
                        "displayName": str(m.get("displayName") or mid),
                        "description": str(m.get("description") or ""),
                        "isDefault": bool(m.get("isDefault")),
                        "defaultEffort": str(m.get("defaultReasoningEffort") or ""),
                        "efforts": efforts,
                    }
                )
            cfg_model = read_codex_config_defaults().get("model", "")
            if cfg_model and cfg_model not in seen_ids:
                out.insert(
                    0,
                    {
                        "id": cfg_model,
                        "displayName": cfg_model.upper().replace("GPT-", "GPT-").replace("-ASTRA", "-Astra").replace("-SOL", "-Sol"),
                        "description": "来自 ~/.codex/config.toml 默认配置",
                        "isDefault": True,
                        "defaultEffort": read_codex_config_defaults().get("effort", "") or "high",
                        "efforts": ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"],
                    },
                )
            with self._lock:
                self._cached_models = out
                self._cached_models_ts = time.monotonic()
            return list(out)
        except Exception as exc:
            log_err(f"model/list failed: {exc}")
            return []

    def start_handoff_watcher(self) -> None:
        with self._lock:
            if self._handoff_thread is not None and self._handoff_thread.is_alive():
                return
            self._handoff_stop.clear()
            self._handoff_thread = threading.Thread(
                target=self._codex_handoff_loop,
                daemon=True,
                name="collab-codex-handoff",
            )
            self._handoff_thread.start()

    def ensure_room_codex_thread(self, room_id: str = DEFAULT_ROOM_ID, cwd: str | None = None) -> tuple[dict[str, Any], str]:
        with self._lock:
            provision_lock = self._room_thread_locks.setdefault(room_id, threading.Lock())
        with provision_lock:
            room = self.hub.get_or_create_room(room_id, cwd=cwd)
            tid = str(room.get("codexThreadId") or "").strip()
            effective_cwd = cwd or room.get("cwd") or DEFAULT_CWD
            cfg_def = read_codex_config_defaults()
            approval = room.get("codexApprovalPolicy") or cfg_def.get("approvalPolicy") or "on-request"
            sandbox = room.get("codexSandbox") or cfg_def.get("sandbox") or "workspace-write"
            params = {"approvalPolicy": approval, "sandbox": sandbox}
            if tid:
                try:
                    self.request("thread/resume", {**params, "threadId": tid})
                    return room, tid
                except CodexRpcError as exc:
                    error = exc.error
                    message = str(error.get("message") or "") if isinstance(error, dict) else str(error)
                    if not re.search(
                        r"\bthread(?: [\w-]+)? (?:was )?not found\b|\bno rollout found for thread(?: id)?\b",
                        message, re.IGNORECASE,
                    ):
                        raise
                    log_err(f"Codex thread {tid} is missing, starting a replacement")
            start_params = {**params, "cwd": effective_cwd}
            if room.get("codexModel"):
                start_params["model"] = room["codexModel"]
            started = self.request("thread/start", start_params)
            thread = started.get("thread") if isinstance(started, dict) else None
            new_tid = str(thread.get("id") or "") if isinstance(thread, dict) else ""
            if not new_tid:
                raise RuntimeError("Codex did not return a new thread ID")
            self.record_started_thread(thread, effective_cwd)
            room = self.hub.bind_started_codex_thread(room_id, tid, new_tid, effective_cwd)
            return room, str(room.get("codexThreadId") or "")

    def _dispatch_handoff_item(self, item: dict[str, Any]) -> None:
        task = item["task"]
        room_id = task["roomId"]
        room_info = self.hub.get_room(room_id)
        if not room_info:
            return
        cwd = room_info.get("cwd") or DEFAULT_CWD
        is_director_codex = task.get("target") == "codex"
        dispatch_id = task["id"] if is_director_codex else ""
        kind = str(task.get("kind") or "implement") if is_director_codex else "implement"
        try:
            if task["relayRound"] != room_info["relayRound"]:
                if is_director_codex:
                    self.hub.fail_task(task["id"], "任务属于已结束的接力轮次。", status="cancelled")
                return
            error = dispatch_role_error(room_info, "codex", kind)
            if error:
                raise ValueError(error)
            if (not is_director_codex or (kind == "implement" and task["sender"] == "claude")) and (
                plan_handoff_status(room_info, "claude") not in ("queued_for_codex", "awaiting_approval")
            ):
                raise ValueError("频道已切换分工，原 Claude 方案不再交给 Codex。")
            if is_director_codex and kind == "orchestrate" and task["sender"].startswith("wake:"):
                # Resume the same commander after the planning meeting. A short meeting
                # can finish before the CLI that called kickoff has released its slot.
                if not _can_resume_swarm_commander(room_info):
                    self.hub.fail_task(task["id"], "频道总指挥或分工已变更。", status="cancelled")
                    return
            images = _collect_valid_local_images(task.get("contextFiles"))
            if is_director_codex:
                combined_prompt = str(task.get("prompt") or "").strip()
                if task.get("handoffPrompt"):
                    combined_prompt = (combined_prompt + "\n\n补充说明：\n" + str(task["handoffPrompt"])).strip()
                client_msg_id = f"antigravity:hub_{task['id']}"
            else:
                parts = [
                    "请严格按以下 Claude 制定的实施计划执行任务并验证：",
                    "",
                    f"## 原始需求\n{task['prompt']}",
                    "",
                    f"## Claude 实施计划\n{task['resultText']}",
                ]
                if task.get("handoffPrompt"):
                    parts.append(f"\n## 交接执行说明\n{task['handoffPrompt']}")
                combined_prompt = "\n".join(parts)
                client_msg_id = f"antigravity:handoff_{task['id']}"
                # Preserve the completed Claude plan. Track the implementation independently.
                child = self.hub.create_task(
                    room_id, "codex", kind, "claude", combined_prompt, context_files=task.get("contextFiles"),
                    handoff_status="dispatched_to_codex", relay_round=task["relayRound"],
                )
                dispatch_id = child["id"]

            combined_prompt = _codex_context(combined_prompt, task.get("contextFiles") or [], images)
            if room_info.get("codexEngine") == "cli":
                result = self.codex_cli.send_prompt(
                    room_id=room_id, prompt=combined_prompt, task_id=dispatch_id, kind=kind,
                    cwd=cwd, images=images,
                )
                if result.get("busy"):
                    self.hub.requeue_codex_dispatch(dispatch_id)
                    return
                if not result.get("ok"):
                    raise RuntimeError(result.get("error") or "Codex CLI 派发失败")
                if not is_director_codex:
                    self.hub.add_message(
                        room_id, "antigravity", "协同调度", "user", "已交棒给 Codex 实施",
                        f"已将任务 {task['id']} 的 Claude 计划交给 Codex CLI。", meta=task["id"], task_id=dispatch_id,
                    )
                return
            _, tid = self.ensure_room_codex_thread(room_id, cwd=cwd)
            if not tid:
                raise RuntimeError("Failed to obtain a Codex threadId for handoff")
            self.note_thread_activity(tid)
            turn_params: dict[str, Any] = {
                "threadId": tid,
                "clientUserMessageId": client_msg_id,
                "input": _codex_inputs(combined_prompt, images),
            }
            if room_info.get("codexServiceTier"):
                turn_params["serviceTier"] = room_info["codexServiceTier"]
            if room_info.get("codexModel"):
                turn_params["model"] = room_info["codexModel"]
            if room_info.get("codexEffort"):
                turn_params["effort"] = room_info["codexEffort"]
            if room_info.get("codexApprovalPolicy"):
                turn_params["approvalPolicy"] = room_info["codexApprovalPolicy"]
            sb_obj = _to_sandbox_policy_obj(room_info.get("codexSandbox"))
            if sb_obj is not None:
                turn_params["sandboxPolicy"] = sb_obj
            _apply_codex_task_kind(turn_params, kind)
            self.start_codex_turn(
                turn_params, room_id, "antigravity" if is_director_codex else "claude", dispatch_id,
                relay_round=int(task["relayRound"]),
            )
            if not is_director_codex:
                self.hub.add_message(
                    room_id, "antigravity", "协同调度", "user", "已交棒给 Codex 实施",
                    f"已将任务 {task['id']} 的 Claude 计划交给 Codex（会话 {tid[:8]}）。",
                    meta=task["id"], task_id=dispatch_id,
                )
        except Exception as exc:
            log_err(f"Codex handoff dispatch failed for {task.get('id')}: {exc}")
            if dispatch_id:
                self.hub.fail_task(dispatch_id, str(exc))
            self.hub.add_message(
                room_id,
                "codex",
                "Codex",
                "error",
                "派发 Codex 失败",
                str(exc),
                meta=task.get("id", ""),
                task_id=task.get("id"),
            )

    @staticmethod
    def _agent_display_name(agent: str) -> str:
        low = (agent or "").strip().lower()
        if low in ("ag", "antigravity", "antigravity_director"):
            return "Antigravity"
        if low == "claude":
            return "Claude"
        if low == "codex":
            return "Codex"
        if low == "dot":
            return "Dot"
        if low == "gemini":
            return "Gemini"
        return agent or "AI"

    def _on_codex_turn_completed_wakes(
        self,
        thread_id: str,
        turn_id: str,
        linked_task_id: str | None,
        final_text: str,
        turn_err: Any = None,
        *,
        room_id: str | None = None,
    ) -> None:
        """Enqueue zero-poll @mention wake events when a Codex turn completes."""
        try:
            owner = room_id if room_id is not None else self._codex_event_room(thread_id, turn_id)
            room = self.hub.get_room(owner) if owner else None
            if not room:
                return
            room_id = room["id"]
            if turn_id:
                self._seen_completed_codex_turns[thread_id] = turn_id

            ownership = self.hub.get_codex_turn_ownership(thread_id, turn_id)
            linked_task_id = linked_task_id or (str(ownership["task_id"]) if ownership else "")
            linked_task = self.hub.get_task(linked_task_id) if linked_task_id else None
            if linked_task and str(linked_task.get("status") or "").lower() == "cancelled":
                return
            relay_round = int(room["relayRound"])
            if ownership is None and relay_round:
                started_ms = self.telemetry.get_turn_start_ms(thread_id, turn_id)
                if 0 < started_ms < relay_round and not linked_task:
                    return
            sender = str((linked_task or {}).get("sender") or "")
            raw_final = final_text.strip() if final_text else ""
            if raw_final:
                summary_body = (
                    raw_final
                    if len(raw_final) <= 12000
                    else f"{raw_final[:12000]}\n\n…（正文超过 12,000 字已截断，完整内容请读取 Codex 会话历史）"
                )
            else:
                summary_body = "Codex 已完成本轮执行。"
            if turn_err:
                err_s = json.dumps(turn_err, ensure_ascii=False) if not isinstance(turn_err, str) else turn_err
                summary_body = f"Codex 本轮执行发生错误：\n{err_s[:800]}\n\n{summary_body}"

            enqueued: set[str] = set()
            cur_commander, _ = room_roles(room)
            if (plan_handoff_status(room, "codex") != "none"
                    and (linked_task is None or linked_task.get("kind") == "plan")
                    and not turn_err):
                self.hub.prepare_codex_ag_handoff(
                    room_id, turn_id, linked_task_id, summary_body, relay_round,
                    auto=room["pipelineMode"] == "auto_relay_ag",
                )
                # A planner's own @ag cannot bypass the handoff confirmation.
                enqueued.add("antigravity")
            # 1) Auto-notify ONLY the room's CURRENT commander when a dispatched Codex task finishes
            if sender in ("antigravity_director", "claude", "antigravity") and cur_commander != "codex" and cur_commander not in enqueued:
                ev = self.hub.enqueue_wake_event(
                    room_id,
                    "codex",
                    cur_commander,
                    reason="task_completed",
                    summary_text=f"Codex 已完成频道派发的任务（`{linked_task_id or turn_id[:8]}`）：\n\n{summary_body}",
                    task_id=linked_task_id or turn_id,
                    relay_round=relay_round,
                    dedup_key=f"codex_done:{turn_id or linked_task_id}:{cur_commander}",
                )
                if ev:
                    enqueued.add(cur_commander)

            # 2) Explicit @ag / @claude mentions in Codex's final reply
            for tgt in extract_mentions(final_text or "", exclude_sender="codex"):
                if tgt in enqueued:
                    continue
                ev = self.hub.enqueue_wake_event(
                    room_id,
                    "codex",
                    tgt,
                    reason="explicit_mention",
                    summary_text=f"Codex 在本轮回复（`{turn_id[:8]}`）中 @ 了你：\n\n{summary_body}",
                    task_id=linked_task_id or turn_id,
                    relay_round=relay_round,
                    dedup_key=f"codex_mention:{turn_id}:{tgt}",
                )
                if ev:
                    enqueued.add(tgt)

            # 3) Optional room toggle: notify room commander of every Codex completion
            cur_commander, _ = room_roles(room)
            if room.get("autoMentionAgOnCodexDone") and cur_commander != "codex" and cur_commander not in enqueued:
                self.hub.enqueue_wake_event(
                    room_id,
                    "codex",
                    cur_commander,
                    reason="auto_review",
                    summary_text=f"Codex 已完成一轮执行（`{turn_id[:8]}`，已开启自动汇报）：\n\n{summary_body}",
                    task_id=linked_task_id or turn_id,
                    relay_round=relay_round,
                    dedup_key=f"codex_done:{turn_id}:{cur_commander}",
                )
        except Exception as exc:
            log_err(f"Codex completion wake enqueue failed: {exc}")

    def _dispatch_wake_event(self, item: dict[str, Any]) -> None:
        ev = item["event"]
        room_id = item["room"]["id"]
        room = self.hub.get_room(room_id)
        if not room or room["relayRound"] != ev["relayRound"]:
            return
        relay_round = int(ev["relayRound"])
        src_lbl = self._agent_display_name(ev["sourceAgent"])
        tgt = str(ev["targetAgent"])
        tgt_lbl = self._agent_display_name(tgt)
        hop_num = int(item.get("hopNumber") or 0)
        max_hops = int(item.get("maxRelayHops") or 0)
        hop_tag = f"第 {hop_num}/{max_hops} 跳" if max_hops > 0 else f"第 {hop_num} 跳 · 无上限"
        reason = str(ev.get("reason") or "task_completed")
        swarm_wake = reason == "swarm_board_mention" and tgt in ("antigravity", "claude", "codex")
        if swarm_wake and tgt == "antigravity" and item["room"].get("agEngine") != room.get("agEngine"):
            return
        agy_cli_wake = (tgt == "antigravity") and (room.get("agEngine") == "agy_cli")
        commander, executor = room_roles(room)
        implementation = reason in ("claude_command_ag", "codex_command_ag")
        if implementation and (tgt != "antigravity" or plan_handoff_status(room, ev["sourceAgent"])
                               not in ("dispatched_to_ag", "awaiting_approval_ag")):
            return
        if swarm_wake and (tgt != commander or room.get("swarmDone") or not room.get("swarmEnabled")):
            return
        if swarm_wake and tgt == "codex" and _can_resume_swarm_commander(room):
            kind = "orchestrate"
        elif tgt == commander and not implementation:
            # A callback is a status update. A plan would start another handoff in relay rooms.
            kind = "coordinate"
        elif tgt == "antigravity":
            kind = "implement" if implementation else "review"
        elif executor == "antigravity" or reason in ("task_completed", "auto_review", "progress_attention"):
            kind = "review"
        else:
            kind = default_task_kind(room, tgt)
        if dispatch_role_error(room, tgt, kind):
            return
        wake_context: list[str] = []
        if tgt == "codex" and ev.get("taskId"):
            origin = self.hub.get_task(str(ev["taskId"]))
            if origin and origin["roomId"] == room_id and origin["relayRound"] == relay_round:
                wake_context = origin["contextFiles"]
        if (ev["sourceAgent"] == commander and tgt != commander and not implementation
                and room.get("agOrchestrateMode") == "confirm_before_dispatch" and not item.get("hopLimitReached")):
            _create_dispatch_gate(
                self, room, tgt, kind, str(ev.get("summaryText") or ""), wake_context,
                relay_round=relay_round, wake_source=commander,
            )
            return
        action_verb = (
            "指挥派单"
            if reason in ("claude_command_ag", "codex_command_ag")
            else "进度中请示"
            if reason == "progress_attention"
            else "完成任务"
            if reason == "task_completed"
            else "完成（自动汇报）"
            if reason == "auto_review"
            else "回复中提及"
        )
        if swarm_wake:
            action_verb = f"在 Swarm 留言板 #{int(ev.get('msgSeq') or 0)} 提及指挥者"

        if item.get("hopLimitReached"):
            self.hub.add_message(
                room_id,
                "antigravity",
                "协同路由",
                "approval_gate",
                f"已达自动接力上限 ({hop_num}/{max_hops} 次) · 已暂停唤醒 @{tgt_lbl}",
                f"来源：{src_lbl} {action_verb} → 待唤醒 @{tgt_lbl}。\n\n为防止 AI 互相 @ 陷入循环消耗额度，已自动暂停。你可以点击下方按钮重置计数并继续，或直接发新消息接管。",
                meta=f"relay_pause:{ev['id']}:{tgt}",
                task_id=ev["id"],
            )
            return

        def record_notice() -> None:
            title = f"{src_lbl} {action_verb} → 已唤醒 @{tgt_lbl}" if swarm_wake else (
                f"{src_lbl} {action_verb} → 已自动 @{tgt_lbl} 唤醒"
            )
            self.hub.add_message(
                room_id,
                ev["sourceAgent"] if ev["sourceAgent"] in ("antigravity", "claude", "codex", "dot", "gemini") else "antigravity",
                src_lbl, "relay_notice", title, "", meta=hop_tag, task_id=ev["id"],
            )

        if not agy_cli_wake and tgt not in ("dot", "gemini"):
            record_notice()

        summary = str(ev.get("summaryText") or "").strip()
        if tgt == commander and not implementation:
            summary += "\n\n" + SWARM_COORDINATION_RULE
        dispatched_task_id = ""
        try:
            if tgt == "antigravity":
                if agy_cli_wake and self.agy.get_health(room_id).get("running"):
                    self.hub.defer_swarm_ag_wake(ev["id"])
                    return
                if swarm_wake:
                    wake_prompt = (
                        f"[Swarm 留言板 @coordinator 唤醒 · 来源：{src_lbl} · {hop_tag}]\n"
                        f"{summary}\n\n"
                        "请查看对应留言板帖子，按当前频道的角色分工处理进展、交接或异常。"
                        "需要继续调度时请引用留言板序号，完成后结束本轮。"
                    )
                elif reason in ("claude_command_ag", "codex_command_ag"):
                    cmd_src = "claude" if reason == "claude_command_ag" else "codex"
                    wake_prompt = (
                        f"[Swarm 指挥派单唤醒 · 指挥端: {src_lbl} · {hop_tag}]\n"
                        f"{summary}\n\n"
                        f"当前频道处于「{src_lbl} 指挥 → Antigravity 实施」模式：请直接按上述方案动手执行并完成自检验证，"
                        f"不要再把同一任务回派给 {src_lbl}；全部完成后简明汇报结果，需要协调时于回复中写 `@{cmd_src}`。"
                    )
                elif reason == "progress_attention":
                    wake_prompt = (
                        f"[Swarm 进度中请示唤醒 · 来源: {src_lbl} · {hop_tag}]\n"
                        f"{summary}\n\n"
                        "注意：对方主任务仍在执行中（尚未完结），请针对上述请示快速核查并给出明确决策；"
                        "如需下发补充指令，请调用 `director_dispatch_task(..., wait=false)` 后立刻结束本轮休眠，等待主任务最终结果唤醒。"
                    )
                else:
                    wake_prompt = (
                        f"[Swarm 自动唤醒通知 · 来源: {src_lbl} · {hop_tag}]\n"
                        f"{summary}\n\n"
                        "请跟进上述进展。需要协调时，可调用 `director_dispatch_task(..., wait=false)` 后立刻结束本轮休眠；"
                        "请用简明中文转述已确认的结果，尚未独立验收的请标明。回复中**不要**写 `@codex` 或 `@claude`。"
                    )
                if str(room.get("agEngine") or "ide_chat") != "agy_cli":
                    # IDE local conversation mode: hand off to MCP App UI host (`app.sendMessage`)
                    # with strict anti-cross-talk verification instead of spawning standalone agy.exe!
                    if not self.hub.mark_wake_awaiting_ide_host(ev["id"], wake_prompt):
                        return
                else:
                    def create_wake_task() -> str:
                        nonlocal dispatched_task_id
                        task = self.hub.create_task(
                            room_id=room_id,
                            target="antigravity",
                            kind=kind,
                            sender=f"wake:{ev['sourceAgent']}",
                            prompt=wake_prompt,
                            relay_round=relay_round,
                        )
                        dispatched_task_id = task["id"]
                        return dispatched_task_id

                    if agy_cli_wake:
                        claude_online = bool(self.get_claude_health(room_id).get("online"))
                        # The runner also checks under its room lock, closing the race with a user send.
                        launched = self.agy.try_send_wake_prompt(room_id, wake_prompt, create_wake_task, claude_online)
                        if launched is None:
                            self.hub.defer_swarm_ag_wake(ev["id"])
                            return
                    else:
                        task_id = create_wake_task()
                        cl_h = self.get_claude_health(room_id)
                        self.agy.send_prompt(
                            room_id=room_id, prompt=wake_prompt, task_id=task_id,
                            claude_online=bool(cl_h.get("online")),
                        )
                if agy_cli_wake:
                    dispatched_task_id = ""
                    record_notice()
            elif tgt == "claude":
                cl_eng = str(room.get("claudeEngine") or "desktop")
                wake_prompt_cl = (
                    f"[Swarm 留言板 @coordinator 唤醒 · 来源：{src_lbl} · {hop_tag}]\n{summary}\n\n"
                    "请查看对应留言板帖子，仅跟进进展、转述验收员结论或继续调度。"
                    if swarm_wake
                    else f"[{src_lbl} @Claude 唤醒 · {hop_tag}]\n\n{summary}"
                )
                task = self.hub.create_task(
                    room_id=room_id,
                    target="claude",
                    kind=kind,
                    sender=f"wake:{ev['sourceAgent']}",
                    prompt=wake_prompt_cl,
                    relay_round=relay_round,
                )
                if cl_eng == "cli":
                    self.claude_cli.send_prompt(room_id=room_id, prompt=wake_prompt_cl, task_id=task["id"], kind=kind)
                else:
                    standby = self.hub.is_claude_standing_by(room_id)
                    if not standby and room.get("wakeMode") != "manual":
                        trigger = (
                            f"请立即调用 collab-hub 的 claude_get_pending_task（roomId=\"{room_id}\"）"
                            f"读取 {src_lbl} 发来的 @Claude 唤醒任务 {task['id']}，处理完成后调用 claude_submit_plan 或 claude_post_message 回复并结束休眠。"
                        )
                        wake_claude_desktop(trigger)
            elif tgt == "codex":
                wake_prompt_cx = (
                    f"[Swarm 留言板 @coordinator 唤醒 · 来源：{src_lbl} · {hop_tag}]\n{summary}\n\n"
                    "请查看对应留言板帖子，仅跟进进展、转述验收员结论或继续调度。"
                    if swarm_wake
                    else f"[{src_lbl} @Codex 唤醒 · {hop_tag}]\n\n{summary}"
                )
                self.hub.create_task(
                    room_id=room_id,
                    target="codex",
                    kind=kind,
                    sender=f"wake:{ev['sourceAgent']}",
                    prompt=wake_prompt_cx,
                    context_files=wake_context,
                    status="pending",
                    handoff_status="queued_for_codex",
                    relay_round=relay_round,
                )
            elif tgt in ("dot", "gemini"):
                task = self.hub.create_task(
                    room_id, tgt, "custom", f"wake:{ev['sourceAgent']}",
                    f"[{src_lbl} @{tgt_lbl} 唤醒 · {hop_tag}]\n\n{summary}", status="running", relay_round=relay_round,
                )
                if _send_cloud_task(self, task)["ok"]:
                    record_notice()
        except Exception as exc:
            if dispatched_task_id:
                self.hub.fail_task(dispatched_task_id, str(exc))
                if self.hub.get_room(room_id):
                    self.hub.add_message(
                        room_id, "antigravity", "协同路由", "error", "Antigravity 实施或复核未启动",
                        str(exc), meta=dispatched_task_id, task_id=dispatched_task_id,
                    )
            log_err(f"Dispatch wake event {ev.get('id')} to {tgt} failed: {exc}")

    def _check_external_codex_completions(self) -> None:
        """Detect completed Codex Desktop turns (started outside this bridge) and fire @mention / auto-review wakes."""
        now_m = time.monotonic()
        if now_m - self._last_ext_check_mono < 2.2:
            return
        self._last_ext_check_mono = now_m
        try:
            rooms = self.hub.list_rooms()
            for rm in rooms:
                ctid = str(rm.get("codexThreadId") or "").strip()
                if not ctid:
                    continue
                latest_done = self.telemetry.get_latest_completed_turn(ctid)
                if not latest_done:
                    continue
                prev_seen = self._seen_completed_codex_turns.get(ctid)
                if prev_seen is None:
                    # First observation after boot: record baseline only, never wake on historical turns!
                    self._seen_completed_codex_turns[ctid] = latest_done
                    continue
                if latest_done == prev_seen:
                    continue
                self._seen_completed_codex_turns[ctid] = latest_done
                # Fetch the completed turn's assistant text for @mention / auto-review evaluation
                hist_items = _fetch_history_items(self, ctid, limit=1, max_items=30)
                reply_parts = [
                    str(it.get("text") or "").strip()
                    for it in hist_items
                    if it.get("kind") == "assistant" and str(it.get("key") or "").startswith(f"msg:{latest_done}:")
                ]
                final_txt = "\n\n".join(p for p in reply_parts if p)
                if final_txt or rm.get("autoMentionAgOnCodexDone"):
                    self._on_codex_turn_completed_wakes(ctid, latest_done, None, final_txt)
        except Exception as exc:
            log_err(f"External Codex completion check error: {exc}")

    def _codex_handoff_loop(self) -> None:
        my_pid = os.getpid()
        while not self._handoff_stop.wait(0.6):
            try:
                if self._is_ui_host:
                    if not self.hub.touch_ui_bridge_heartbeat(my_pid, ttl_ms=6000):
                        continue
                else:
                    # Non-UI child MCP server (e.g. spawned by agy.exe): yield to live UI bridge
                    # so Codex turns execute and stream live in the user's panel!
                    if self.hub.is_ui_bridge_alive(exclude_pid=my_pid):
                        self._handoff_orphan_since = 0.0
                        continue
                    now_m = time.monotonic()
                    if not self._handoff_orphan_since:
                        self._handoff_orphan_since = now_m
                        continue
                    if now_m - self._handoff_orphan_since < 2.0:
                        continue
                    self.swarm.start_background_loop()
                queued = self.hub.pop_queued_codex_handoffs()
                for item in queued:
                    self._dispatch_handoff_item(item)
                for cl_task in self.hub.list_pending_claude_cli_tasks():
                    try:
                        self.claude_cli.send_prompt(
                            room_id=str(cl_task["roomId"]),
                            prompt=str(cl_task["prompt"] or ""),
                            task_id=str(cl_task["id"]),
                            kind=str(cl_task.get("kind") or "implement"),
                        )
                    except Exception as exc:
                        log_err(f"Dispatch queued Claude CLI task {cl_task.get('id')} failed: {exc}")
                self._check_external_codex_completions()
                wakes = self.hub.pop_next_wake_events()
                for w_item in wakes:
                    self._dispatch_wake_event(w_item)
            except Exception as exc:
                log_err(f"Handoff loop error: {exc}")

    def start_codex_turn(
        self, params: dict[str, Any], room_id: str, sender: str, task_id: str = "", *, relay_round: int | None = None,
    ) -> dict[str, Any]:
        thread_id = str(params["threadId"])
        self.note_thread_activity(thread_id)
        if task_id:
            task = self.hub.get_task(task_id)
            if task and relay_round is None:
                relay_round = int(task["relayRound"])
            if task and task.get("kind") in ("coordinate", "orchestrate") and task.get("target") == "codex":
                room = self.hub.get_room(room_id)
                if room and room_roles(room)[0] == "codex":
                    first = params["input"][0]
                    first["text"] = codex_coordinator_prompt(self.hub, room_id, first["text"])
                    if "sandboxPolicy" not in params or "approvalPolicy" not in params:
                        defaults = read_codex_config_defaults()
                        sandbox = _to_sandbox_policy_obj(defaults["sandbox"])
                        if sandbox:
                            params.setdefault("sandboxPolicy", sandbox)
                        if defaults["approvalPolicy"]:
                            params.setdefault("approvalPolicy", defaults["approvalPolicy"])
            self.hub.mark_task_in_progress(task_id)
        binding = (room_id, sender, task_id, relay_round)
        try:
            conn_gen = self.ensure_started()
            result = self.request("turn/start", params, conn_gen=conn_gen, turn_binding=binding)
        except Exception as exc:
            if task_id:
                self.hub.fail_task(task_id, str(exc))
            raise
        turn = result.get("turn") if isinstance(result, dict) else None
        if not isinstance(turn, dict) or not turn.get("id"):
            if task_id:
                self.hub.fail_task(task_id, "Codex turn/start did not return a turn ID")
            raise RuntimeError("Codex turn/start did not return a turn ID")
        return {**result, "connGen": conn_gen}

    def _codex_event_room(self, thread_id: str, turn_id: str) -> str:
        if not thread_id:
            return ""
        if turn_id:
            with self._event_cond:
                known = self._codex_turn_rooms.get(turn_id)
            if known is not None:
                return known
            saved = self.hub.get_codex_turn_room(thread_id, turn_id)
            if saved is not None:
                return saved
        bound = self.hub.find_room_by_codex_thread(thread_id)
        return str((bound or {}).get("id") or "")

    def _bind_codex_turn(
        self, thread_id: str, turn_id: str, binding: tuple[str, str, str, int | None], conn_gen: int,
    ) -> None:
        room_id, sender, task_id, relay_round = binding
        with self._event_cond:
            self._turn_generations[turn_id] = conn_gen
            self._codex_turn_rooms[turn_id] = room_id
            self._turn_senders[turn_id] = sender
            if task_id:
                self._codex_turn_to_task[turn_id] = task_id
                self._codex_turn_texts[turn_id] = []
                self._codex_turn_steps[turn_id] = []
        try:
            self.hub.record_codex_turn_room(thread_id, turn_id, room_id, relay_round, task_id)
        except Exception as exc:
            log_err(f"Could not persist Codex turn ownership for {turn_id}: {exc}")

    def get_turn_senders(self) -> dict[str, str]:
        with self._event_cond:
            return dict(self._turn_senders)

    def note_thread_activity(self, thread_id: str | None) -> None:
        if not thread_id:
            return
        with self._event_cond:
            self._last_active_thread_id = thread_id
            self._last_activity_seq = self._seq

    def get_last_active_thread_id(self) -> str | None:
        with self._event_cond:
            return self._last_active_thread_id

    def _active_turn_id(self, thread_id: str, conn_gen: int | None = None) -> str | None:
        active = self._active_turns.get(thread_id)
        return active[1] if active and (conn_gen is None or active[0] == conn_gen) else None

    def ensure_started(self) -> int:
        """Serialize startup through the complete app-server handshake."""
        with self._connect_lock:
            with self._lock:
                if self._proc is not None and self._proc.poll() is None and self._initialized:
                    return self._conn_gen
                self._close_unlocked()
                validate_codex_config()
                cmd = [resolve_codex_binary()]
                swarm_mcp_script = Path(__file__).resolve().with_name("hub_swarm_mcp.py")
                if swarm_mcp_script.is_file():
                    mcp_args = [
                        str(swarm_mcp_script),
                        "--codex-thread-context",
                        "--dispatch-tools",
                        "--member",
                        "coordinator",
                        "--coordinator",
                        "--db",
                        str(self.hub.db_path),
                    ]
                    args_toml = "[" + ", ".join(json.dumps(a, ensure_ascii=False) for a in mcp_args) + "]"
                    cmd.extend(
                        [
                            "-c",
                            f"mcp_servers.hub_swarm.command={json.dumps(sys.executable, ensure_ascii=False)}",
                            "-c",
                            f"mcp_servers.hub_swarm.args={args_toml}",
                            "-c",
                            "mcp_servers.hub_swarm.enabled=true",
                            "-c",
                            "mcp_servers.hub_swarm.startup_timeout_sec=30",
                        ]
                    )
                    cmd.extend(swarm_tool_policy(coordinator=True))
                cmd.extend(["app-server", "--stdio"])
                popen_kwargs: dict[str, Any] = {
                    "stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE,
                    "text": True, "encoding": "utf-8", "errors": "replace", "bufsize": 1,
                }
                if os.name == "nt":
                    popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    si = subprocess.STARTUPINFO()
                    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                    si.wShowWindow = 0
                    popen_kwargs["startupinfo"] = si
                proc = self._proc = subprocess.Popen(cmd, **popen_kwargs)
                self._conn_gen += 1
                conn_gen = self._conn_gen
                self._connection_threads[conn_gen] = {}
                self._reader_thread = threading.Thread(
                    target=self._read_stdout_loop, args=(proc, conn_gen),
                    daemon=True, name="codex-app-server-stdout",
                )
                self._reader_thread.start()
                threading.Thread(
                    target=self._drain_stderr_loop, args=(proc,),
                    daemon=True, name="codex-app-server-stderr",
                ).start()

            try:
                self.request(
                    "initialize",
                    {"clientInfo": {"name": "codex-app-bridge", "title": "Codex App Bridge MCP", "version": "1.2.0"},
                     "capabilities": None},
                    conn_gen=conn_gen,
                )
                self.notify("initialized", conn_gen=conn_gen)
                with self._lock:
                    if self._proc is not proc or conn_gen not in self._connection_threads or proc.poll() is not None:
                        raise RuntimeError("Codex app-server disconnected during initialization")
                    self._initialized = True
                return conn_gen
            except Exception:
                with self._lock:
                    if self._proc is proc:
                        self._close_unlocked()
                raise

    def stop_waits(self) -> None:
        self._handoff_stop.set()
        with self._event_cond:
            self._event_cond.notify_all()

    def close(self) -> None:
        """Terminate managed subprocesses."""
        self.stop_waits()
        self.swarm.stop_background_loop()
        try:
            self.agy.close_all()
        except Exception:
            pass
        try:
            self.claude_cli.close_all()
        except Exception:
            pass
        try:
            self.dot.close()
        except Exception:
            pass
        with self._connect_lock, self._lock:
            self._close_unlocked()

    def _close_unlocked(self) -> None:
        proc = self._proc
        if proc is None:
            return
        self._retire_connection(proc, self._conn_gen)
        self._proc = None
        if proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _retire_connection(self, proc: subprocess.Popen[str], conn_gen: int) -> None:
        """Retire one reader's requests, approvals and turns under the connection state lock."""
        affected = self._connection_threads.pop(conn_gen, None)
        if affected is None:
            return
        if self._proc is proc and conn_gen == self._conn_gen:
            self._initialized = False
        error = "Codex app-server disconnected"
        for req_id, waiter in list(self._pending.items()):
            if waiter["connGen"] == conn_gen:
                del self._pending[req_id]
                waiter["error"] = error
                waiter["event"].set()
        for tid, waiter in list(self._pending_turn_starts.items()):
            if waiter["connGen"] == conn_gen:
                del self._pending_turn_starts[tid]

        task_ids: list[str] = []
        with self._event_cond:
            active: dict[str, str] = {}
            for tid, (gen, turn_id) in list(self._active_turns.items()):
                if gen == conn_gen:
                    del self._active_turns[tid]
                    active[tid] = turn_id
                    self._disconnected_turns[tid] = turn_id
                    affected[tid] = self._codex_turn_rooms.get(turn_id) or affected.get(tid, "")
            for key, pending in list(self._pending_server_requests.items()):
                if pending["connGen"] == conn_gen:
                    del self._pending_server_requests[key]
                    if pending.get("threadId"):
                        affected[str(pending["threadId"])] = str(pending.get("roomId") or "")
            for turn_id, gen in list(self._turn_generations.items()):
                if gen != conn_gen:
                    continue
                del self._turn_generations[turn_id]
                task_id = self._codex_turn_to_task.pop(turn_id, None)
                if task_id:
                    task_ids.append(task_id)
                for state in (self._live_stream_stats, self._codex_turn_rooms, self._codex_turn_texts,
                              self._codex_turn_steps, self._all_codex_turn_texts, self._turn_senders):
                    state.pop(turn_id, None)
            # Room-filtered subscribers need the thread and room on the terminal event.
            for tid, room_id in affected.items() or [(None, "")]:
                if tid and not room_id:
                    try:
                        room_id = self._codex_event_room(tid, active.get(tid, ""))
                    except Exception as exc:
                        log_err(f"Could not resolve disconnected Codex thread room: {exc}")
                self._seq += 1
                self._events.append({
                    "seq": self._seq, "ts": time.time(), "kind": "bridge/disconnected",
                    "method": "bridge/disconnected", "threadId": tid, "roomId": room_id,
                    "turnId": active.get(tid) if tid else None, "connGen": conn_gen,
                    "params": {"returncode": proc.poll(), "message": error},
                })
            self._event_cond.notify_all()
        for task_id in task_ids:
            try:
                self.hub.fail_task(task_id, error)
            except Exception as exc:
                log_err(f"Could not fail disconnected Codex task {task_id}: {exc}")

    def _drain_stderr_loop(self, proc: subprocess.Popen[str]) -> None:
        if not proc.stderr:
            return
        for line in proc.stderr:
            text = line.rstrip()
            if text:
                log_err(f"[app-server] {text}")

    def _read_stdout_loop(self, proc: subprocess.Popen[str], conn_gen: int) -> None:
        try:
            for raw_line in proc.stdout or ():
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                    if isinstance(msg, dict):
                        self._handle_message(msg, conn_gen=conn_gen)
                except Exception as exc:
                    log_err(f"Could not handle app-server message: {exc}")
        finally:
            with self._lock:
                self._retire_connection(proc, conn_gen)

    def _handle_message(
        self, msg: dict[str, Any], *, conn_gen: int, replayed: bool = False, start_turn_id: str = "",
    ) -> None:
        with self._lock:
            if conn_gen != self._conn_gen or conn_gen not in self._connection_threads:
                return
            self._handle_current_message(msg, conn_gen, replayed=replayed, start_turn_id=start_turn_id)

    def _handle_current_message(
        self, msg: dict[str, Any], conn_gen: int, *, replayed: bool, start_turn_id: str,
    ) -> None:
        has_id = "id" in msg and msg["id"] is not None
        has_method = "method" in msg and isinstance(msg["method"], str)

        if has_id and not has_method:
            req_id = msg["id"]
            waiter = self._pending.get(req_id)
            if waiter is None or waiter["connGen"] != conn_gen:
                return
            del self._pending[req_id]
            if waiter.get("startThread"):
                self._pending_turn_starts.pop(waiter["startThread"], None)
            if waiter is not None:
                try:
                    if waiter.get("startThread"):
                        result = msg.get("result")
                        turn = result.get("turn") if isinstance(result, dict) else None
                        started_id = str(turn.get("id") or "") if isinstance(turn, dict) else ""
                        if started_id:
                            self._bind_codex_turn(waiter["startThread"], started_id, waiter["binding"], conn_gen)
                        for notification in waiter["notifications"]:
                            self._handle_current_message(notification, conn_gen, replayed=True, start_turn_id=started_id)
                    waiter["response"] = msg
                finally:
                    waiter["event"].set()
            return

        method = msg.get("method", "")
        params = msg.get("params")
        thread_id, turn_id = _extract_thread_turn(params)

        if not replayed and thread_id and (turn_id or has_id):
            with self._lock:
                starting = self._pending_turn_starts.get(thread_id)
                if starting is not None and starting["connGen"] == conn_gen:
                    starting["notifications"].append(msg)
                    return

        with self._event_cond:
            owner_turn = turn_id or start_turn_id or self._active_turn_id(thread_id or "", conn_gen) or ""
        try:
            owner_room_id = self._codex_event_room(thread_id or "", owner_turn)
        except Exception as exc:
            log_err(f"Could not resolve Codex event room: {exc}")
            owner_room_id = ""
        if thread_id:
            self._connection_threads[conn_gen][thread_id] = owner_room_id
        completed_task_payload: tuple[str, str, str] | None = None
        completed_turn_wake_payload: tuple[str, str, str | None, str] | None = None
        auto_approve_req_id: Any = None
        if owner_room_id and has_id and method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            try:
                room = self.hub.get_room(owner_room_id)
                task_id = self._codex_turn_to_task.get(owner_turn)
                task = self.hub.get_task(task_id) if task_id else None
                if (room and room.get("codexThreadId") == thread_id and room.get("codexApprovalPolicy") == "never"
                        and (not task or task.get("kind") not in ("plan", "review", "coordinate"))):
                    auto_approve_req_id = msg["id"]
            except Exception:
                pass
        with self._event_cond:
            self._seq += 1
            entry: dict[str, Any] = {
                "seq": self._seq,
                "ts": time.time(),
                "kind": "server_request" if has_id else "notification",
                "method": method,
                "threadId": thread_id,
                "turnId": turn_id,
                "roomId": owner_room_id,
                "connGen": conn_gen,
                "params": params,
            }
            if thread_id and method in ("thread/started", "turn/started", "item/started"):
                self._last_active_thread_id = thread_id
                self._last_activity_seq = self._seq
            if has_id and auto_approve_req_id is None:
                req_key = str(msg["id"])
                self._approval_first_gen.setdefault(req_key, conn_gen)
                entry["requestId"] = msg["id"]
                self._pending_server_requests[req_key] = {
                    "requestId": msg["id"],
                    "method": method,
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "roomId": owner_room_id,
                    "connGen": conn_gen,
                    "params": params,
                    "createdAt": entry["ts"],
                }
            elif method == "turn/started" and thread_id and turn_id:
                tail_now = self.telemetry.get_rollout_tail_info(thread_id)
                base_tot = int((tail_now.get("total") or {}).get("total_tokens") or 0)
                self._active_turns[thread_id] = (conn_gen, turn_id)
                self._turn_generations[turn_id] = conn_gen
                self._disconnected_turns.pop(thread_id, None)
                self._live_stream_stats[turn_id] = self._new_live_stat(base_tot)
            elif method == "turn/completed" and thread_id:
                active_tid = self._active_turn_id(thread_id, conn_gen)
                done_tid = turn_id or active_tid or ""
                if active_tid == done_tid:
                    self._active_turns.pop(thread_id, None)
                self._turn_generations.pop(done_tid, None)
                self._live_stream_stats.pop(done_tid, None)
                self._codex_turn_rooms.pop(done_tid, None)
                linked_task_id = self._codex_turn_to_task.pop(done_tid, None)
                texts = self._codex_turn_texts.pop(done_tid, [])
                steps = self._codex_turn_steps.pop(done_tid, [])
                all_texts = self._all_codex_turn_texts.pop(done_tid, [])
                terminal_params = params if isinstance(params, dict) else {}
                turn = terminal_params.get("turn")
                turn = turn if isinstance(turn, dict) else {}
                turn_status = str(turn.get("status") or terminal_params.get("status") or "").lower()
                turn_err = turn.get("error") or terminal_params.get("error")
                if turn_status == "interrupted":
                    if linked_task_id:
                        completed_task_payload = (linked_task_id, "cancelled", "Codex 本轮执行已中断。")
                elif turn_status == "completed" and not turn_err:
                    final_text = "\n\n".join(t for t in texts or all_texts if t.strip()).strip()
                    if linked_task_id:
                        if steps:
                            step_block = "\n".join(f"- {s}" for s in steps[-20:])
                            final_text = f"{final_text}\n\n[执行步骤摘要]\n{step_block}".strip()
                        completed_task_payload = (
                            linked_task_id, "completed", final_text or "Codex 已完成本轮执行。",
                        )
                    if done_tid:
                        self._seen_completed_codex_turns[thread_id] = done_tid
                        completed_turn_wake_payload = (thread_id, done_tid, linked_task_id, final_text)
                elif linked_task_id:
                    error = turn_err or f"Codex 轮次未成功完成（状态：{turn_status or 'unknown'}）。"
                    detail = error if isinstance(error, str) else json.dumps(error, ensure_ascii=False)
                    completed_task_payload = (linked_task_id, "failed", detail)
            elif method in ("item/agentMessage/delta", "item/reasoning/summaryTextDelta", "item/reasoning/textDelta") and turn_id:
                self._turn_generations[turn_id] = conn_gen
                stat = self._live_stream_stats.setdefault(turn_id, self._new_live_stat(0))
                now_mono = time.monotonic()
                prev_last = float(stat.get("last_delta_ts") or 0.0)
                if not stat["first_delta_ts"]:
                    stat["first_delta_ts"] = now_mono
                if not stat.get("burst_start_ts") or (prev_last > 0 and now_mono - prev_last > 2.5):
                    stat["burst_start_ts"] = now_mono
                    stat["burst_cjk_chars"] = 0
                    stat["burst_other_chars"] = 0
                stat["last_delta_ts"] = now_mono
                if isinstance(params, dict) and isinstance(params.get("delta"), str):
                    delta_str = params["delta"]
                    cjk_n = sum(1 for ch in delta_str if "\u4e00" <= ch <= "\u9fff")
                    other_n = len(delta_str) - cjk_n
                    stat["cjk_chars"] = int(stat.get("cjk_chars") or 0) + cjk_n
                    stat["other_chars"] = int(stat.get("other_chars") or 0) + other_n
                    stat["burst_cjk_chars"] = int(stat.get("burst_cjk_chars") or 0) + cjk_n
                    stat["burst_other_chars"] = int(stat.get("burst_other_chars") or 0) + other_n
            elif method == "thread/tokenUsage/updated" and isinstance(params, dict):
                active_tid = self._active_turn_id(thread_id, conn_gen) if thread_id else None
                tu_tid = turn_id if (turn_id and turn_id == active_tid) else active_tid
                if thread_id and tu_tid:
                    stat = self._live_stream_stats.setdefault(tu_tid, self._new_live_stat(0))
                    usage_obj = params.get("tokenUsage") or params.get("usage") or {}
                    if isinstance(usage_obj, dict):
                        tot_u = usage_obj.get("total")
                        last_u = usage_obj.get("last")
                        if isinstance(tot_u, dict) and tot_u.get("totalTokens"):
                            tot_val = int(tot_u["totalTokens"])
                            base_val = int(stat.get("baseline_total") or 0)
                            if base_val > 0 and tot_val > base_val:
                                stat["rpc_turn_total"] = tot_val - base_val
                        if isinstance(last_u, dict) and last_u.get("totalTokens"):
                            stat["rpc_last_total"] = int(last_u["totalTokens"])
            elif method == "serverRequest/resolved" and isinstance(params, dict):
                resolved_id = params.get("requestId")
                if resolved_id is not None:
                    pending = self._pending_server_requests.get(str(resolved_id))
                    if pending and pending["connGen"] == conn_gen:
                        del self._pending_server_requests[str(resolved_id)]

            self._events.append(entry)
            self._event_cond.notify_all()

        if auto_approve_req_id is not None:
            try:
                self._write_json({"id": auto_approve_req_id, "result": {"decision": "accept"}}, conn_gen)
            except Exception as exc:
                log_err(f"Auto-approve for {auto_approve_req_id} failed: {exc}")

        # Mirror completed Codex replies / tool steps into bound collaboration room.
        if method == "item/completed" and thread_id and isinstance(params, dict) and isinstance(params.get("item"), dict):
            self._mirror_codex_item_to_hub(owner_room_id, turn_id or "", params["item"])

        if completed_task_payload is not None:
            lt_id, lt_status, lt_text = completed_task_payload
            try:
                if lt_status == "completed":
                    self.hub.complete_task(lt_id, lt_text)
                else:
                    self.hub.fail_task(lt_id, lt_text, status=lt_status)
            except Exception as exc:
                log_err(f"Complete linked Codex task {lt_id} failed: {exc}")

        if completed_turn_wake_payload is not None:
            wt_tid, wt_turn, wt_task_id, wt_text = completed_turn_wake_payload
            self._on_codex_turn_completed_wakes(wt_tid, wt_turn, wt_task_id, wt_text, room_id=owner_room_id)

    def _mirror_codex_item_to_hub(self, room_id: str, turn_id: str, item: dict[str, Any]) -> None:
        try:
            itype = str(item.get("type") or "")
            if turn_id:
                with self._event_cond:
                    if itype == "agentMessage":
                        t_val_any = str(item.get("text") or "").strip()
                        if t_val_any:
                            self._all_codex_turn_texts.setdefault(turn_id, []).append(t_val_any)
                    if turn_id in self._codex_turn_texts:
                        if itype == "agentMessage":
                            t_val = str(item.get("text") or "").strip()
                            if t_val:
                                self._codex_turn_texts[turn_id].append(t_val)
                        elif itype == "commandExecution":
                            cmd_s = " ".join(str(item.get("command") or "").split())[:90]
                            ec = item.get("exitCode")
                            self._codex_turn_steps[turn_id].append(f"命令 `{cmd_s}` (exit={ec})")
                        elif itype == "fileChange":
                            chs = item.get("changes") or []
                            paths = [str(c.get("path") or "") for c in chs[:8] if isinstance(c, dict) and c.get("path")]
                            self._codex_turn_steps[turn_id].append(f"文件变更 ({len(chs)}): {', '.join(paths)}")

            if not room_id or not self.hub.get_room(room_id):
                return
            item_id = str(item.get("id") or "")
            ts_ms = item.get("completedAtMs") or item.get("startedAtMs")
            turn_short = turn_id[:8] if turn_id else ""
            if itype == "agentMessage":
                text = str(item.get("text") or "").strip()
                if text:
                    self.hub.add_message(
                        room_id,
                        "codex",
                        "Codex",
                        "assistant",
                        "Codex 回复",
                        _truncate_text(text),
                        meta=turn_short,
                        task_id=f"msg:{turn_id}:{item_id}" if item_id else None,
                        ts_ms=ts_ms if isinstance(ts_ms, int) else None,
                    )
            elif itype == "commandExecution":
                cmd = str(item.get("command") or "")
                output = str(item.get("aggregatedOutput") or "")
                exit_code = item.get("exitCode")
                meta = f"exit={exit_code}" if exit_code is not None else str(item.get("status") or turn_short)
                self.hub.add_message(
                    room_id,
                    "codex",
                    "Codex",
                    "tool",
                    _compact_cmd_title(cmd, "命令执行"),
                    _truncate_text(output, 700) if output else f"cwd: {item.get('cwd') or ''}",
                    meta=meta,
                    task_id=f"cmd:{turn_id}:{item_id}" if item_id else None,
                    ts_ms=ts_ms if isinstance(ts_ms, int) else None,
                )
            elif itype == "fileChange":
                changes = item.get("changes") or []
                lines = [
                    f"{ch.get('kind', '')} {ch.get('path', '')}".strip()
                    for ch in changes[:15]
                    if isinstance(ch, dict)
                ]
                self.hub.add_message(
                    room_id,
                    "codex",
                    "Codex",
                    "tool",
                    f"文件变更 ({len(changes)})",
                    "\n".join(lines) if lines else "file changes",
                    meta=str(item.get("status") or turn_short),
                    task_id=f"file:{turn_id}:{item_id}" if item_id else None,
                    ts_ms=ts_ms if isinstance(ts_ms, int) else None,
                )
        except Exception as exc:
            log_err(f"Hub mirror failed: {exc}")

    def _write_json(self, payload: dict[str, Any], conn_gen: int) -> None:
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._lock:
            proc = self._proc
            if (conn_gen != self._conn_gen or conn_gen not in self._connection_threads
                    or proc is None or proc.poll() is not None or proc.stdin is None):
                raise RuntimeError("Codex app-server connection is no longer active")
        with self._write_lock:
            proc.stdin.write(line)
            proc.stdin.flush()

    def notify(self, method: str, params: dict[str, Any] | None = None, *, conn_gen: int | None = None) -> None:
        if conn_gen is None:
            conn_gen = self.ensure_started()
        payload: dict[str, Any] = {"method": method}
        if params is not None:
            payload["params"] = params
        self._write_json(payload, conn_gen)

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
        conn_gen: int | None = None,
        turn_binding: tuple[str, str, str, int | None] | None = None,
    ) -> Any:
        if conn_gen is None:
            conn_gen = self.ensure_started()
        with self._lock:
            if conn_gen != self._conn_gen or conn_gen not in self._connection_threads:
                raise RuntimeError("Codex app-server connection is no longer active")
            self._next_id += 1
            req_id = self._next_id
            waiter: dict[str, Any] = {"event": threading.Event(), "response": None, "error": None, "connGen": conn_gen}
            thread_id = str((params or {}).get("threadId") or "")
            start_thread = thread_id if turn_binding is not None else ""
            if start_thread:
                if start_thread in self._pending_turn_starts:
                    raise RuntimeError("Codex is already starting a turn for this thread")
                waiter.update(startThread=start_thread, binding=turn_binding, notifications=deque(maxlen=MAX_EVENT_BUFFER))
                self._pending_turn_starts[start_thread] = waiter
            if thread_id:
                threads = self._connection_threads[conn_gen]
                if turn_binding is not None:
                    threads[thread_id] = turn_binding[0]
                else:
                    threads.setdefault(thread_id, "")
            self._pending[req_id] = waiter

        payload: dict[str, Any] = {"method": method, "id": req_id}
        if params is not None:
            payload["params"] = params
        try:
            self._write_json(payload, conn_gen)
            if not waiter["event"].wait(timeout=timeout):
                raise TimeoutError(f"codex app-server request {method!r} timed out after {timeout}s")
        finally:
            with self._lock:
                self._pending.pop(req_id, None)
                if start_thread and self._pending_turn_starts.get(start_thread) is waiter:
                    self._pending_turn_starts.pop(start_thread)

        if waiter["error"] is not None:
            raise RuntimeError(str(waiter["error"]))
        resp = waiter["response"] or {}
        if resp.get("error") is not None:
            raise CodexRpcError(method, resp["error"])
        return resp.get("result")

    def respond_server_request(
        self, request_id: int | str, result: dict[str, Any], *, room_id: str = "", thread_id: str = "",
        conn_gen: int | None = None,
    ) -> dict[str, Any]:
        key = str(request_id)
        with self._lock:
            with self._event_cond:
                pending = self._pending_server_requests.get(key)
                if pending is None:
                    raise ValueError("Codex approval request is no longer pending")
                gen = pending["connGen"]
                expected_gen = conn_gen if conn_gen is not None else self._approval_first_gen[key]
                if gen != expected_gen:
                    raise ValueError("Codex approval belongs to a different connection generation")
                if (room_id and pending.get("roomId") != room_id) or (thread_id and pending.get("threadId") != thread_id):
                    raise ValueError("Codex approval request does not belong to this room and thread")
                params = pending.get("params") or {}
                if pending["method"] == "mcpServer/elicitation/request" and params.get("serverName") == "hub_swarm":
                    # Codex expects an MCP elicitation result, not a shell/file decision.
                    action = result.get("decision")
                    if action not in ("accept", "decline", "cancel"):
                        raise ValueError("蜂群工具审批仅支持允许本次、拒绝或取消。")
                    if action == "accept" and (
                        params.get("mode") != "form"
                        or (params.get("_meta") or {}).get("codex_approval_kind") != "mcp_tool_call"
                        or (params.get("requestedSchema") or {}).get("required")
                    ):
                        raise ValueError("该请求需要额外输入，无法按普通蜂群工具审批处理。")
                    result = {"action": action, "content": {} if action == "accept" else None}
                raw_id = pending["requestId"]
            self._write_json({"id": raw_id, "result": result}, gen)
            with self._event_cond:
                self._pending_server_requests.pop(key, None)
        return {"ok": True, "requestId": raw_id, "connGen": gen, "result": result}

    def current_seq(self) -> int:
        with self._event_cond:
            return self._seq

    def read_events(
        self,
        *,
        cursor: int = 0,
        thread_id: str | None = None,
        room_id: str | None = None,
        wait_ms: int = 0,
        wait_for_turn_end: bool = False,
        target_turn_id: str | None = None,
        conn_gen: int | None = None,
        aggregate_deltas: bool = True,
        max_events: int = 200,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + max(0, min(wait_ms, 120_000)) / 1000.0
        with self._event_cond:
            while True:
                matched = [
                    ev
                    for ev in self._events
                    if ev["seq"] > cursor and (thread_id is None or ev.get("threadId") == thread_id)
                    and (room_id is None or ev.get("roomId") == room_id)
                    and (conn_gen is None or ev.get("connGen") == conn_gen)
                ]
                has_terminal = any(
                    (
                        ev["method"] in ("turn/completed", "error", "bridge/disconnected")
                        and (target_turn_id is None or ev.get("turnId") == target_turn_id
                             or ev["method"] in ("error", "bridge/disconnected"))
                    )
                    or ev["kind"] == "server_request"
                    for ev in matched
                )
                if wait_for_turn_end:
                    if has_terminal:
                        break
                elif matched:
                    break

                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._handoff_stop.is_set():
                    break
                self._event_cond.wait(timeout=remaining)

            next_cursor = matched[-1]["seq"] if matched else max(cursor, self._seq)
            if len(matched) > max_events:
                matched = matched[-max_events:]
            pending_reqs = [
                req
                for req in self._pending_server_requests.values()
                if (thread_id is None or req.get("threadId") == thread_id)
                and (room_id is None or req.get("roomId") == room_id)
                and (conn_gen is None or req.get("connGen") == conn_gen)
            ]
            active_turn = self._active_turn_id(thread_id) if thread_id else None
            active_started_ms = (
                int((self._live_stream_stats.get(active_turn) or {}).get("started_wall_ms") or 0)
                if active_turn
                else 0
            )
            all_active_turns = {tid: turn for tid, (_, turn) in self._active_turns.items()}
            active_rooms = dict(self._codex_turn_rooms) if room_id is not None else {}
            disconnected_turn = self._disconnected_turns.get(thread_id or "")
            last_active_tid = self._last_active_thread_id
            last_activity_seq = self._last_activity_seq

        if room_id is not None:
            all_active_turns = {
                tid: turn for tid, turn in all_active_turns.items()
                if (active_rooms[turn] if turn in active_rooms else self._codex_event_room(tid, turn)) == room_id
            }
            if thread_id and thread_id not in all_active_turns:
                active_turn = None
                active_started_ms = 0

        if thread_id:
            if active_turn:
                db_start = self.telemetry.get_turn_start_ms(thread_id, active_turn)
                if db_start > 0 and (active_started_ms <= 0 or db_start < active_started_ms):
                    active_started_ms = db_start
            else:
                ext = self.telemetry.get_external_active_turn(thread_id)
                if (ext and ext["turnId"] != disconnected_turn
                        and (room_id is None or self._codex_event_room(thread_id, str(ext["turnId"])) == room_id)):
                    active_turn = str(ext["turnId"])
                    active_started_ms = int(ext.get("startedAtMs") or 0)
                    all_active_turns[thread_id] = active_turn

        events_out = _aggregate_delta_events(matched) if aggregate_deltas else matched
        agent_text = "".join(
            ev["params"].get("delta", "")
            for ev in events_out
            if ev.get("method") == "item/agentMessage/delta" and isinstance(ev.get("params"), dict)
        )
        command_output = "".join(
            ev["params"].get("delta", "")
            for ev in events_out
            if ev.get("method") == "item/commandExecution/outputDelta" and isinstance(ev.get("params"), dict)
        )
        return {
            "cursor": cursor,
            "nextCursor": next_cursor,
            "activeTurnId": active_turn,
            "activeTurnStartedAtMs": active_started_ms or None,
            "allActiveTurns": all_active_turns,
            "lastActiveThreadId": last_active_tid,
            "lastActivitySeq": last_activity_seq,
            "pendingApprovalRequests": pending_reqs,
            "agentText": agent_text,
            "commandOutput": command_output,
            "eventCount": len(events_out),
            "events": events_out,
        }


DELTA_METHODS = {
    "item/agentMessage/delta",
    "item/commandExecution/outputDelta",
    "item/fileChange/outputDelta",
    "item/reasoning/summaryTextDelta",
    "item/reasoning/textDelta",
    "item/plan/delta",
}


def _aggregate_delta_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Coalesce adjacent delta notifications sharing the same method/thread/turn/item."""
    result: list[dict[str, Any]] = []
    for ev in events:
        method = ev.get("method")
        params = ev.get("params")
        if (
            method in DELTA_METHODS
            and isinstance(params, dict)
            and isinstance(params.get("delta"), str)
            and result
        ):
            prev = result[-1]
            prev_params = prev.get("params")
            if (
                prev.get("method") == method
                and prev.get("threadId") == ev.get("threadId")
                and prev.get("turnId") == ev.get("turnId")
                and isinstance(prev_params, dict)
                and prev_params.get("itemId") == params.get("itemId")
            ):
                merged = dict(prev)
                merged_params = dict(prev_params)
                merged_params["delta"] = prev_params.get("delta", "") + params["delta"]
                merged["params"] = merged_params
                merged["seq"] = ev["seq"]
                merged["ts"] = ev["ts"]
                result[-1] = merged
                continue
        result.append(ev)
    return result


def _summarize_rollout_entry(line_no: int, raw: str) -> dict[str, Any]:
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return {"line": line_no, "raw": raw[:500]}

    if not isinstance(obj, dict):
        return {"line": line_no, "raw": raw[:500]}
    entry_type = obj.get("type")
    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
    summary: dict[str, Any] = {
        "line": line_no,
        "timestamp": obj.get("timestamp"),
        "type": entry_type,
    }
    if entry_type == "response_item":
        summary["itemType"] = payload.get("type")
        summary["role"] = payload.get("role")
        content = payload.get("content")
        if isinstance(content, list):
            texts = [
                c.get("text", "")
                for c in content
                if isinstance(c, dict) and isinstance(c.get("text"), str)
            ]
            if texts:
                summary["text"] = "\n".join(texts)
        for key in ("name", "call_id", "arguments", "output"):
            if key in payload:
                val = payload[key]
                summary[key] = val[:1500] if isinstance(val, str) and len(val) > 1500 else val
    elif entry_type == "event_msg":
        summary["eventType"] = payload.get("type")
        for key in ("message", "text", "delta", "reason"):
            if key in payload:
                summary[key] = payload[key]
    elif entry_type == "session_meta":
        summary["id"] = payload.get("id")
        summary["cwd"] = payload.get("cwd")
        summary["source"] = payload.get("source")
    else:
        summary["payloadKeys"] = list(payload.keys())[:10]
    return summary


class _RolloutTail:
    """Index complete JSONL lines with sparse byte checkpoints for incremental reads."""

    stride = 256

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.identity: tuple[int, int, int] | None = None
        self.file_id = ""
        self.offset = 0
        self.line_count = 0
        self.checkpoints = [0]
        self.last_size = 0
        self.anchor = b""
        self.meta: dict[str, Any] = {}

    def read(self, target: Path, from_line: int | None, file_id: str, limit: int) -> dict[str, Any]:
        with self.lock, target.open("rb") as fh:
            stat = os.fstat(fh.fileno())
            identity = (stat.st_dev, stat.st_ino, getattr(stat, "st_birthtime_ns", 0))
            fh.seek(self.offset - len(self.anchor))
            if identity != self.identity or stat.st_size < self.last_size or fh.read(len(self.anchor)) != self.anchor:
                self.identity = identity
                self.file_id = uuid.uuid4().hex
                self.offset = self.line_count = 0
                self.checkpoints = [0]
                self.meta = {}
            self.last_size = stat.st_size
            fh.seek(self.offset)
            while fh.tell() < stat.st_size:
                raw = fh.readline(stat.st_size - fh.tell())
                if not raw.endswith(b"\n"):
                    break
                self.offset = fh.tell()
                self.line_count += 1
                if self.line_count % self.stride == 0:
                    self.checkpoints.append(self.offset)
                if not self.meta and self.line_count <= 10:
                    try:
                        obj = json.loads(raw)
                    except (ValueError, RecursionError):
                        continue
                    if (isinstance(obj, dict) and obj.get("type") == "session_meta"
                            and isinstance(obj.get("payload"), dict)):
                        self.meta = obj["payload"]
            fh.seek(max(0, self.offset - 128))
            self.anchor = fh.read(min(128, self.offset))
            total = self.line_count
            reset = bool(file_id and file_id != self.file_id)
            if from_line is None or from_line < 0 or reset:
                start = max(0, total - limit)
            else:
                start = min(from_line, total)
            end = min(total, start + limit)
            items = []
            if start < end:
                checkpoint = start // self.stride
                fh.seek(self.checkpoints[checkpoint])
                for _ in range(start - checkpoint * self.stride):
                    fh.readline()
                items = [
                    _summarize_rollout_entry(line + 1, fh.readline().decode("utf-8", errors="replace").rstrip("\r\n"))
                    for line in range(start, end)
                ]
            return {
                "file": str(target), "fileId": self.file_id, "totalLines": total, "nextLine": end,
                "sessionMeta": {key: self.meta.get(key) for key in ("id", "originator", "source", "model")},
                "items": items,
            }


_ROLLOUT_TAIL_LOCK = threading.Lock()
_ROLLOUT_TAILS: OrderedDict[Path, _RolloutTail] = OrderedDict()


def tail_rollout(
    thread_id: str | None = None, from_line: int | None = None, limit: int = 30, file_id: str = "",
) -> dict[str, Any]:
    """Read recent records from a Codex Desktop/CLI rollout JSONL file."""
    sessions_dir = CODEX_HOME / "sessions"
    if not sessions_dir.is_dir():
        raise FileNotFoundError(f"Sessions directory not found: {sessions_dir}")
    pattern = f"*{thread_id}.jsonl" if thread_id else "rollout-*.jsonl"
    candidates: list[tuple[int, Path]] = []
    for path in sessions_dir.rglob(pattern):
        try:
            candidates.append((path.stat().st_mtime_ns, path))
        except OSError:
            continue
    if not candidates:
        raise FileNotFoundError(f"No rollout file matching {pattern} under {sessions_dir}")
    target = max(candidates)[1]
    with _ROLLOUT_TAIL_LOCK:
        tail = _ROLLOUT_TAILS.get(target)
        if tail is None:
            tail = _ROLLOUT_TAILS[target] = _RolloutTail()
        _ROLLOUT_TAILS.move_to_end(target)
        if len(_ROLLOUT_TAILS) > 32:
            _ROLLOUT_TAILS.popitem(last=False)
    return tail.read(target, from_line, file_id, max(1, min(limit, 200)))


def _collect_active_work(bridge: AppServerBridge) -> list[str]:
    """Return human-readable active tasks / Swarm workers across all rooms to guard against accidental restarts."""
    items: list[str] = []
    seen: set[str] = set()

    def _add(label: str) -> None:
        if label and label not in seen:
            seen.add(label)
            items.append(label)

    try:
        statuses = bridge.get_rooms_live_status(force=True)
        rooms_by_id = {str(r["id"]): str(r.get("name") or r["id"]) for r in bridge.hub.list_rooms()}
        for rid in bridge.hub.terminal_rooms():
            _add(f"{rooms_by_id.get(rid, rid)} / 本地终端")
        for rid, st in statuses.items():
            if not isinstance(st, dict):
                continue
            rname = rooms_by_id.get(rid, rid)
            for agent in st.get("runningAgents") or []:
                _add(f"{rname} / {AppServerBridge._agent_display_name(agent)}")
            if st.get("running") and not st.get("runningAgents"):
                _add(f"{rname} / 正在运行")
            for m in bridge.hub.list_swarm_members(rid, include_killed=False, ensure=False):
                if m.get("state") == "working":
                    _add(f"{rname} / {m['name']}")
    except Exception as exc:
        log_err(f"_collect_active_work failed: {exc}")
        _add("无法确认运行状态，请稍后重试")
    return items


def _schedule_plugin_server_restart(bridge: AppServerBridge) -> str:
    """Trigger a clean MCP server restart ~300ms after returning the RPC response."""
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    has_ls = bool(addr and csrf) and not os.environ.get("COLLAB_DESKTOP_HOME")

    def _do_restart() -> None:
        time.sleep(0.32)
        if os.environ.get("COLLAB_DESKTOP_HOME"):
            subprocess.Popen([sys.executable, "-B", str(_HERE / "desktop_entry.py"), "--relaunch", *sys.argv[1:]],
                             creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0),close_fds=True)
            os._exit(0)
        if has_ls:
            try:
                from urllib import request as _ureq
                url = f"http://{addr}/exa.language_server_pb.LanguageServerService/RefreshMcpServers"
                body = json.dumps({"serverName": MCP_PLUGIN_SERVER_NAME}).encode("utf-8")
                req = _ureq.Request(
                    url,
                    data=body,
                    method="POST",
                    headers={
                        "Content-Type": "application/json",
                        "x-codeium-csrf-token": csrf,
                    },
                )
                with _ureq.urlopen(req, timeout=5.0) as resp:
                    resp.read()
                return
            except Exception as exc:
                log_err(f"RefreshMcpServers RPC failed, falling back to clean self-exit: {exc}")
        try:
            bridge.stop_waits()
            bridge.close()
        except Exception:
            pass
        os._exit(0)

    threading.Thread(target=_do_restart, daemon=True, name="plugin-server-restart").start()
    return "refresh_mcp_servers" if has_ls else "self_exit"


def load_monitor_html() -> str:
    """Read the self-contained MCP App HTML bundle from CODEX_APP_HTML or sibling monitor.html."""
    html_path = Path(os.environ.get("CODEX_APP_HTML", DEFAULT_MONITOR_HTML))
    if not html_path.is_file():
        raise FileNotFoundError(f"MCP App HTML bundle not found: {html_path}")
    return html_path.read_text(encoding="utf-8").replace(
        "<head>", f'<head><script>window.__HUB_UI_INTENT__="{_UI_INTENT}";</script>', 1)


IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}


def _normalize_local_path(raw_path: str) -> Path:
    clean = str(raw_path or "").strip()
    if clean.startswith("<") and clean.endswith(">"):
        clean = clean[1:-1].strip()
    if clean.lower().startswith("file:///"):
        clean = unquote(clean[8:])
    elif clean.lower().startswith("file://"):
        clean = unquote(clean[7:])
    if len(clean) >= 3 and clean[0] == "/" and clean[2] == ":":
        clean = clean[1:]
    # Strip optional #L10-L20 line anchor suffix
    if "#" in clean and not Path(clean).exists():
        base_part = clean.split("#", 1)[0]
        if base_part:
            clean = base_part
    if not clean:
        raise ValueError("Path is empty")
    return Path(clean)


def read_local_text_file(
    raw_path: str,
    max_bytes: int = 240_000,
    start_line: int | None = None,
    end_line: int | None = None,
    max_lines: int | None = None,
) -> dict[str, Any]:
    """Read a local text/markdown/code file (or a line range) for in-app preview."""
    p = _normalize_local_path(raw_path)
    if not p.exists():
        raise FileNotFoundError(f"找不到文件: {p}")
    if p.is_dir():
        entries = [
            {"name": c.name, "type": "dir" if c.is_dir() else "file", "size": c.stat().st_size if c.is_file() else 0}
            for c in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))[:200]
        ]
        listing = "\n".join(
            f"- {'📁 ' if e['type'] == 'dir' else '📄 '}`{e['name']}`"
            + (f" ({e['size']:,} B)" if e["type"] == "file" else "")
            for e in entries
        )
        return {
            "ok": True,
            "path": str(p),
            "name": p.name or str(p),
            "ext": "",
            "isDir": True,
            "isMarkdown": True,
            "sizeBytes": len(entries),
            "startLine": 1,
            "endLine": len(entries),
            "totalLines": len(entries),
            "truncated": False,
            "content": f"### 目录列表：`{p}`\n\n{listing or '(空目录)'}",
        }
    cap = max(4096, min(int(max_bytes or 240_000), 600_000))
    size_bytes = p.stat().st_size
    ext = p.suffix.lower()
    use_line_slice = start_line is not None or end_line is not None or max_lines is not None

    if use_line_slice:
        # Read safely up to 2MB for accurate line slicing of large source files
        slice_read_cap = max(cap, 2_000_000)
        with p.open("rb") as fh:
            raw_probe = fh.read(slice_read_cap + 1)
        hit_file_cap = len(raw_probe) > slice_read_cap
        if hit_file_cap:
            raw_probe = raw_probe[:slice_read_cap]
        if b"\x00" in raw_probe[:4096]:
            raise ValueError(f"二进制文件 ({p.name}, {size_bytes // 1024} KB)，请点击「系统打开」查看。")
        all_lines = raw_probe.decode("utf-8", errors="replace").splitlines()
        total_lines = len(all_lines)
        s_ln = max(1, int(start_line or 1))
        lim = max(1, min(int(max_lines or 120), 600))
        if end_line is not None and int(end_line) >= s_ln:
            e_ln = min(int(end_line), s_ln + lim - 1)
        else:
            e_ln = s_ln + lim - 1
        e_ln = min(e_ln, total_lines) if total_lines > 0 else 0
        sliced = all_lines[s_ln - 1 : e_ln] if e_ln >= s_ln else []
        text = "\n".join(sliced)
        byte_trunc = False
        if len(text.encode("utf-8", errors="ignore")) > cap:
            text = text[:cap]
            byte_trunc = True
        truncated = byte_trunc or hit_file_cap or (total_lines > e_ln)
        return {
            "ok": True,
            "path": str(p),
            "name": p.name,
            "ext": ext,
            "isDir": False,
            "isMarkdown": ext in (".md", ".markdown", ".mdx"),
            "sizeBytes": size_bytes,
            "startLine": s_ln if sliced else 1,
            "endLine": e_ln,
            "totalLines": total_lines,
            "truncated": truncated,
            "content": text,
        }

    with p.open("rb") as fh:
        raw = fh.read(cap + 1)
    truncated = len(raw) > cap
    if truncated:
        raw = raw[:cap]
    if b"\x00" in raw[:4096]:
        raise ValueError(f"二进制文件 ({p.name}, {size_bytes // 1024} KB)，请点击「系统打开」查看。")
    text = raw.decode("utf-8", errors="replace")
    line_count = len(text.splitlines())
    return {
        "ok": True,
        "path": str(p),
        "name": p.name,
        "ext": ext,
        "isDir": False,
        "isMarkdown": ext in (".md", ".markdown", ".mdx"),
        "sizeBytes": size_bytes,
        "startLine": 1,
        "endLine": line_count,
        "totalLines": line_count,
        "truncated": truncated,
        "content": text,
    }


def open_local_path_os(raw_path: str) -> dict[str, Any]:
    """Open a local file or directory with the OS default application (Windows os.startfile)."""
    p = _normalize_local_path(raw_path)
    if not p.exists():
        raise FileNotFoundError(f"找不到路径: {p}")
    if os.name == "nt" and hasattr(os, "startfile"):
        os.startfile(str(p))  # type: ignore[attr-defined]
        return {"ok": True, "path": str(p)}
    raise RuntimeError("System open is only supported on Windows.")


def read_local_image_data_url(raw_path: str, max_width: int = 1600) -> dict[str, Any]:
    """Read a local image file and return a compact base64 data URL for inline MCP App preview."""
    p = _normalize_local_path(raw_path)
    if not p.is_file():
        raise FileNotFoundError(f"找不到图片文件: {p}")
    ext = p.suffix.lower()
    if ext not in IMAGE_EXTS:
        raise ValueError(f"不支持的图片格式: {ext or '(none)'}")

    raw_bytes = p.read_bytes()
    orig_size = len(raw_bytes)
    width = 0
    height = 0
    out_bytes = raw_bytes
    mime = mimetypes.guess_type(str(p))[0] or "image/png"
    max_w = max(320, min(int(max_width or 1600), 3200))

    try:
        from PIL import Image  # type: ignore

        with Image.open(io.BytesIO(raw_bytes)) as img:
            width, height = img.size
            need_resize = width > max_w
            need_compress = orig_size > 480_000 and ext != ".gif"
            if need_resize or need_compress:
                work = img
                if need_resize:
                    new_h = max(1, int(round(height * (max_w / float(width)))))
                    work = img.resize((max_w, new_h), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                if work.mode in ("RGBA", "LA", "P"):
                    work.save(buf, format="WEBP", quality=86, method=4)
                    mime = "image/webp"
                else:
                    work.convert("RGB").save(buf, format="JPEG", quality=88, optimize=True)
                    mime = "image/jpeg"
                compressed = buf.getvalue()
                if len(compressed) < orig_size or need_resize:
                    out_bytes = compressed
    except Exception:
        if orig_size > 8 * 1024 * 1024:
            raise ValueError(f"图片过大 ({orig_size // 1024} KB)，请点击「原文件」直接打开。")

    b64 = base64.b64encode(out_bytes).decode("ascii")
    return {
        "ok": True,
        "path": str(p),
        "name": p.name,
        "width": width,
        "height": height,
        "sizeBytes": orig_size,
        "encodedBytes": len(out_bytes),
        "dataUrl": f"data:{mime};base64,{b64}",
    }


_UPLOAD_MIME_TO_EXT: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
}


def save_uploaded_image(
    data_url: str,
    *,
    base_dir: Path,
    file_name: str = "",
    room_id: str = "",
) -> dict[str, Any]:
    """Decode a base64 image data URL from the chat composer and persist it locally for all 3 AIs."""
    raw_str = (data_url or "").strip()
    if not raw_str.startswith("data:"):
        raise ValueError("仅支持 data:image/... 格式的图片数据")
    comma_idx = raw_str.find(",")
    if comma_idx < 0:
        raise ValueError("图片数据格式无效")
    header = raw_str[5:comma_idx].lower()
    b64_payload = raw_str[comma_idx + 1:].strip()
    if ";base64" not in header:
        raise ValueError("图片数据必须为 base64 编码")
    mime = header.split(";", 1)[0].strip()
    ext = _UPLOAD_MIME_TO_EXT.get(mime)
    if not ext:
        raise ValueError(f"不支持的图片类型: {mime or '(unknown)'}")
    try:
        raw_bytes = base64.b64decode(b64_payload, validate=True)
    except Exception as exc:
        raise ValueError(f"图片 base64 解码失败: {exc}") from exc
    if not raw_bytes:
        raise ValueError("图片内容为空")
    if len(raw_bytes) > 15 * 1024 * 1024:
        raise ValueError(f"图片过大 ({len(raw_bytes) // (1024 * 1024)} MB)，单张上限 15 MB")

    safe_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(file_name or "image").stem).strip("_")[:36] or "image"
    day_dir = base_dir / "uploads" / time.strftime("%Y%m%d")
    day_dir.mkdir(parents=True, exist_ok=True)
    room_tag = re.sub(r"[^A-Za-z0-9_-]+", "", room_id or "")[:16]
    prefix = f"{room_tag}_" if room_tag else ""
    dest = day_dir / f"{prefix}{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}_{safe_stem}{ext}"
    dest.write_bytes(raw_bytes)
    return {
        "ok": True,
        "path": str(dest),
        "posixPath": dest.as_posix(),
        "name": dest.name,
        "sizeBytes": len(raw_bytes),
    }


def _codex_context(text: str, files: list[str], images: list[str]) -> str:
    paths = list(dict.fromkeys(p for p in files if isinstance(p, str) and p.strip() and p not in images and p not in text))
    if not paths:
        return text
    return text + "\n\n[用户附带的本地参考文件]\n" + "\n".join("- " + p for p in paths)


def _codex_inputs(text: str, images: list[str]) -> list[dict[str, Any]]:
    return [
        {"type": "text", "text": text, "text_elements": []},
        *({"type": "localImage", "path": path} for path in images),
    ]


def _collect_valid_local_images(raw_images: Any, max_count: int = 8) -> list[str]:
    if not isinstance(raw_images, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_images:
        if not isinstance(item, str) or not item.strip():
            continue
        try:
            p = _normalize_local_path(item.strip())
        except Exception:
            continue
        if not p.is_file() or p.suffix.lower() not in IMAGE_EXTS:
            continue
        key = str(p)
        if key in seen:
            continue
        seen.add(key)
        out.append(key)
        if len(out) >= max_count:
            break
    return out


def _format_images_markdown(paths: list[str]) -> str:
    return "\n".join(f"![{Path(p).name}]({Path(p).as_posix()})" for p in paths)


def _build_ag_room_context_prefix(
    bridge: "CodexAppBridge",
    room: dict[str, Any],
    user_prompt: str,
) -> str:
    """Attach unread Claude/Codex messages from this Hub room so Antigravity IDE/CLI sees plans immediately."""
    room_id = str(room.get("id") or DEFAULT_ROOM_ID)
    room_name = str(room.get("name") or room_id).strip()
    try:
        raw_msgs = bridge.hub.read_messages(room_id, after_seq=0, limit=150)
    except Exception:
        return ""

    dialogue = [
        m for m in raw_msgs
        if str(m.get("kind") or "") in ("user", "assistant", "plan")
        and str(m.get("text") or "").strip()
    ]
    if not dialogue:
        return ""

    last_ag_ts = 0
    for m in dialogue:
        if str(m.get("sender") or "") == "antigravity" and str(m.get("kind") or "") in ("assistant", "plan"):
            last_ag_ts = max(last_ag_ts, int(m.get("tsMs") or 0))
    if str(room.get("agEngine") or "ide_chat") != "agy_cli":
        ide_cid = str(room.get("agIdeConversationId") or "").strip()
        if ide_cid:
            try:
                ide_msgs, _ = bridge.ide.read_messages(ide_cid, limit=8)
                for im in ide_msgs:
                    if str(im.get("kind") or "") == "assistant":
                        last_ag_ts = max(last_ag_ts, int(im.get("tsMs") or 0))
            except Exception:
                pass

    want_swarm_ctx = any(
        kw in (user_prompt or "").lower()
        for kw in ("swarm", "蜂群", "开会", "派群", "编队", "招人", "kickoff", "蓝图")
    )
    swarm_ctx_block = ""
    if want_swarm_ctx:
        try:
            bp_info = bridge.hub.resolve_room_swarm_blueprint(room_id)
            orch_mode = str(room.get("agOrchestrateMode") or "auto_orchestrate")
            swarm_ctx_block = (
                f"[当前频道默认蜂群蓝图 · roomId={room_id}]\n"
                f"{bp_info.get('summary') or ''}\n"
                "提示：如需按默认蓝图启动会前短会或直接拆分开工，可调用 "
                f"`hub_swarm(action=\"kickoff\", roomId=\"{room_id}\", goal=\"...\")`；"
                + (
                    "当前为【确认后派发】模式，开完短会或拟好分片名单后请先向用户确认，不要直接招实施 Worker。"
                    if orch_mode == "confirm_before_dispatch"
                    else "当前为【全自动总包】模式，可直接按蓝图调用 `hub_swarm` 开会/派人并结束本轮休眠等唤醒。"
                )
                + "\n[/当前频道默认蜂群蓝图]\n\n"
            )
        except Exception:
            swarm_ctx_block = ""

    unread_peer = [
        m for m in dialogue
        if str(m.get("sender") or "") in ("claude", "codex")
        and str(m.get("kind") or "") in ("assistant", "plan")
        and int(m.get("tsMs") or 0) > last_ag_ts
    ]
    if not unread_peer:
        return swarm_ctx_block

    # Include up to the latest 4 unread Claude/Codex turns (giving the most recent turn generous space so plans/paths aren't cut off)
    recent_peer = unread_peer[-4:]
    budget = 5500
    used = 0
    snippets: list[str] = []
    for idx, m in enumerate(reversed(recent_peer)):
        who = str(m.get("senderName") or m.get("sender") or "AI").strip()
        txt = str(m.get("text") or "").strip()
        cap = 3600 if idx == 0 else 900
        if len(txt) > cap:
            txt = txt[:cap].rstrip() + "\n...（已截断，完整内容可调用 collab_read_room 查看）"
        entry = f"- [{who}]:\n{txt}"
        if used + len(entry) > budget and snippets:
            break
        snippets.append(entry)
        used += len(entry)
    snippets.reverse()

    header = (
        swarm_ctx_block
        + f"[多端协同台上下文 · 频道「{room_name}」(`{room_id}`)]\n"
        f"以下是你上一轮之后本频道中 Claude / Codex 的最新发言"
        f"（如需更早或完整记录，请调用 `collab_read_room(roomId=\"{room_id}\")` 或 `director_get_team_state(roomId=\"{room_id}\")`）：\n\n"
    )
    return header + "\n\n".join(snippets) + "\n\n[用户指令]\n"


RESOURCES: list[dict[str, Any]] = [
    {
        "uri": MONITOR_APP_URI,
        "name": "多端协同台",
        "description": "多端协同监控与指令台（Antigravity + Claude Desktop + Codex）。",
        "mimeType": MONITOR_MIME_TYPE,
        "_meta": {"ui": {"prefersBorder": False}},
    }
]


TOOLS: list[dict[str, Any]] = [
    {
        "name": "codex_open_monitor",
        "title": "多端协同台",
        "description": "打开多端协同台面板（Antigravity + Claude + Codex 实时对话、模型选择、审批与 Token 用量监控）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "threadId": {"type": "string", "description": "Optional Codex threadId to focus on."},
                "roomId": {"type": "string", "description": "Optional collaboration roomId to open directly."},
                "ideConversationId": {"type": "string", "description": "Optional Antigravity IDE conversationId to focus its bound room."},
                "cursor": {"type": "integer", "minimum": 0, "default": 0},
                "turnLimit": {"type": "integer", "minimum": 1, "maximum": 30, "default": DEFAULT_MONITOR_TURN_LIMIT},
            },
        },
        "_meta": {
            "ui": {"resourceUri": MONITOR_APP_URI},
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "aux_pane", "title": "多端协同台"},
                    {"type": "global", "title": "多端协同台"},
                ]
            },
        },
    },
    {
        "name": "codex_ui_snapshot",
        "description": "Fetch initial threads, recent turn history, and buffered events for the Codex Monitor MCP App.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "threadId": {"type": "string"},
                "roomId": {"type": "string"},
                "ideConversationId": {"type": "string"},
                "cursor": {"type": "integer", "minimum": 0, "default": 0},
                "turnLimit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 8},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "codex_read_local_image",
        "description": "Read a local workspace image file as a base64 data URL for inline expansion inside the MCP App.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "maxWidth": {"type": "integer", "minimum": 320, "maximum": 3200, "default": 1600},
            },
            "required": ["path"],
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "codex_read_local_file",
        "description": "Read a local Markdown/text/code file (or specific line range) or directory listing for in-app preview.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "maxBytes": {"type": "integer", "minimum": 4096, "maximum": 600000, "default": 240000},
                "startLine": {"type": "integer", "minimum": 1},
                "endLine": {"type": "integer", "minimum": 1},
                "maxLines": {"type": "integer", "minimum": 1, "maximum": 600},
            },
            "required": ["path"],
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "codex_open_local_path",
        "description": "Open a local file or folder with the OS default application when the user clicks System Open in the MCP App.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
            },
            "required": ["path"],
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "codex_thread_history",
        "description": "Read historical turns and messages for a Codex thread using thread/turns/list.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "threadId": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": DEFAULT_THREAD_HISTORY_LIMIT},
            },
            "required": ["threadId"],
        },
    },
    {
        "name": "codex_thread_list",
        "description": "List local Codex threads/sessions (including Desktop and CLI history).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 25},
                "cursor": {"type": "string"},
                "sortKey": {"type": "string", "enum": ["created_at", "updated_at"], "default": "updated_at"},
            },
        },
    },
    {
        "name": "codex_thread_start",
        "description": "Start a new Codex thread via app-server and return its thread metadata.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {"type": "string", "description": "Working directory for the thread."},
                "model": {"type": "string", "description": "Optional model override."},
                "approvalPolicy": {
                    "type": "string",
                    "enum": ["untrusted", "on-request", "never"],
                    "default": "on-request",
                },
                "sandbox": {
                    "type": "string",
                    "enum": ["read-only", "workspace-write", "danger-full-access"],
                    "default": "workspace-write",
                },
                "developerInstructions": {"type": "string"},
                "ephemeral": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "codex_thread_resume",
        "description": "Resume/attach to an existing Codex thread by threadId and hydrate recent history.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "threadId": {"type": "string"},
                "cwd": {"type": "string"},
                "approvalPolicy": {"type": "string", "enum": ["untrusted", "on-request", "never"]},
                "sandbox": {"type": "string", "enum": ["read-only", "workspace-write", "danger-full-access"]},
            },
            "required": ["threadId"],
        },
    },
    {
        "name": "codex_send_turn",
        "description": "Send a text prompt to a thread (turn/start). Optionally wait up to wait_ms to collect streaming output.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "threadId": {"type": "string"},
                "text": {"type": "string", "description": "Prompt text to send into the Codex conversation."},
                "images": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional local image file paths to attach as native localImage inputs.",
                },
                "kind": {"type": "string", "enum": ["implement", "plan", "review", "custom"]},
                "roomId": {"type": "string", "description": "Optional room bound to this thread."},
                "cwd": {"type": "string"},
                "model": {"type": "string"},
                "effort": {"type": "string", "enum": ["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"]},
                "sender": {
                    "type": "string",
                    "enum": ["antigravity", "panel"],
                    "default": "antigravity",
                    "description": "Origin tag for UI attribution.",
                },
                "wait_ms": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 120000,
                    "default": 15000,
                    "description": "Wait up to this many ms for turn completion or approval request; 0 returns immediately with cursor.",
                },
            },
            "required": ["threadId", "text"],
        },
    },
    {
        "name": "codex_steer_turn",
        "description": "Steer an active running turn by injecting follow-up text mid-flight (turn/steer).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "threadId": {"type": "string"},
                "expectedTurnId": {"type": "string"},
                "text": {"type": "string"},
                "images": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional local image file paths to attach as native localImage inputs.",
                },
                "sender": {"type": "string", "enum": ["antigravity", "panel"], "default": "antigravity"},
            },
            "required": ["threadId", "expectedTurnId", "text"],
        },
    },
    {
        "name": "codex_interrupt_turn",
        "description": "Interrupt an active turn (turn/interrupt).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "threadId": {"type": "string"},
                "turnId": {"type": "string"},
            },
            "required": ["threadId", "turnId"],
        },
    },
    {
        "name": "codex_read_events",
        "description": "Read real-time streaming deltas, tool outputs, turn completion, and pending approval requests since cursor.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cursor": {"type": "integer", "minimum": 0, "default": 0},
                "threadId": {"type": "string"},
                "roomId": {"type": "string"},
                "wait_ms": {"type": "integer", "minimum": 0, "maximum": 120000, "default": 0},
                "wait_for_turn_end": {"type": "boolean", "default": False},
                "telemetryRoomId": {"type": "string", "description": "Display context for standalone thread monitoring."},
                "aggregate_deltas": {"type": "boolean", "default": True},
                "max_events": {"type": "integer", "minimum": 1, "maximum": 500, "default": 200},
            },
        },
    },
    {
        "name": "codex_respond_approval",
        "description": "Respond to a pending server approval request (command execution, file change, hub_swarm tool, or requestUserInput).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "requestId": {"type": ["integer", "string"]},
                "connGen": {"type": "integer", "description": "Generation from pendingApprovalRequests."},
                "roomId": {"type": "string"},
                "threadId": {"type": "string"},
                "decision": {
                    "type": "string",
                    "enum": ["accept", "acceptForSession", "decline", "cancel"],
                    "description": "For hub_swarm tools use accept, decline or cancel. acceptForSession is for command/file approvals only.",
                },
                "answers": {
                    "type": "object",
                    "description": "Optional question-id -> {answers: [...]} map for item/tool/requestUserInput.",
                },
            },
            "required": ["requestId"],
        },
    },
    {
        "name": "codex_tail_rollout",
        "description": "Read recent messages/events directly from a Codex Desktop/CLI rollout-*.jsonl file on disk.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "roomId": {"type": "string", "description": "Include usage for the displayed rollout in this monitor room."},
                "threadId": {"type": "string", "description": "Optional thread UUID suffix; defaults to latest modified rollout file."},
                "from_line": {"type": "integer", "minimum": 0, "description": "0-based line offset; omit to tail latest entries."},
                "fileId": {"type": "string", "description": "File identity returned with the previous line cursor."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 30},
            },
        },
    },
    {
        "name": "collab_assign_task",
        "description": "Assign a task to embedded Antigravity Commander, Claude Desktop (via local collab-hub MCP), or Codex (via app-server) inside the shared multi-agent room.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "enum": ["antigravity", "claude", "codex", "dot", "gemini"],
                    "description": "Which agent should handle this task.",
                },
                "prompt": {"type": "string", "description": "Task requirements or instructions."},
                "roomId": {"type": "string", "default": DEFAULT_ROOM_ID},
                "cwd": {"type": "string", "description": "Workspace directory, e.g. D:\\Projects\\my-app."},
                "contextFiles": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional file paths to preload as read-only context for Claude.",
                },
                "images": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional local image file paths attached from the chat composer.",
                },
                "kind": {"type": "string", "enum": ["orchestrate", "plan", "review", "implement", "custom"]},
                "pipelineMode": {"type": "string", "enum": ["free", "plan_then_exec", "auto_relay", "plan_then_ag", "auto_relay_ag"]},
                "model": {"type": "string", "description": "Optional model override."},
                "effort": {"type": "string", "enum": ["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"]},
                "wakeClaude": {"type": "boolean", "description": "If target is claude and Claude is not in standby loop, gently paste a trigger into the already-open Claude window."},
                "sender": {"type": "string", "enum": ["antigravity", "panel"], "default": "antigravity"},
                "wait_ms": {"type": "integer", "minimum": 0, "maximum": 120000, "default": 0},
            },
            "required": ["target", "prompt"],
        },
    },
    {
        "name": "director_get_team_state",
        "description": "For the embedded Antigravity Commander: inspect collaboration room settings (auto-matching the currently active IDE conversation when roomId is omitted), all available rooms, Claude/Codex online health, recent tasks, and recent messages.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "roomId": {"type": "string", "description": "Optional room ID. Omit or pass 'auto' to auto-match the room bound to the current IDE conversation."},
                "ideConversationId": {"type": "string", "description": "Optional Antigravity IDE conversation UUID to match its bound room."},
                "msgLimit": {"type": "integer", "minimum": 1, "maximum": 60, "default": 20},
            },
        },
    },
    {
        "name": "director_dispatch_task",
        "description": "For Antigravity Commander (IDE or CLI): dispatch a task to Claude (planning or full-access execution via Desktop/CLI) or Codex (implementation/verification), respecting room agExecutor (codex/claude/auto) and orchestrateMode (auto_orchestrate vs confirm_before_dispatch). Omit roomId (or pass 'auto') to auto-match the room bound to the current IDE conversation.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "roomId": {"type": "string", "description": "Optional room ID. Omit or pass 'auto' to auto-match the room bound to the current IDE conversation."},
                "ideConversationId": {"type": "string", "description": "Optional Antigravity IDE conversation UUID to match its bound room."},
                "target": {"type": "string", "enum": ["claude", "codex", "dot", "gemini"], "description": "Subordinate AI to command. If omitted, follows the room's agExecutor setting (codex or claude)."},
                "prompt": {"type": "string", "description": "Concrete instructions, acceptance criteria, or planning brief."},
                "kind": {"type": "string", "enum": ["plan", "review", "implement", "custom"], "default": "implement"},
                "images": {"type": "array", "items": {"type": "string"}},
                "contextFiles": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional context files and local images.",
                },
                "wait": {
                    "type": "boolean",
                    "default": False,
                    "description": "Default false (Swarm zero-poll sleep: return immediately and end your turn to sleep at 0 quota; host auto-wakes you with @Antigravity when done). Only set true for very short blocking steps.",
                },
                "timeoutSec": {"type": "integer", "minimum": 10, "maximum": 1800, "default": 600},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "collab_approve_dispatch",
        "description": "Approve a confirm_before_dispatch task and dispatch it to its recorded target.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "taskId": {"type": "string"},
                "roomId": {"type": "string"},
                "extraNote": {"type": "string", "default": ""},
            },
            "required": ["taskId"],
        },
    },
    {
        "name": "collab_approve_handoff",
        "description": "Approve an eligible plan and dispatch it according to current channel roles.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "taskId": {"type": "string"},
                "roomId": {"type": "string"},
                "extraNote": {"type": "string", "default": ""},
            },
            "required": ["taskId"],
        },
    },
    {
        "name": "collab_set_pipeline",
        "description": "Update collaboration room settings, create a new collab room (with optional Antigravity/Codex/Claude sync), control Antigravity session/interrupt, or trigger Claude window focus / new chat.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "update",
                        "create_room",
                        "focus_claude",
                        "new_claude_chat",
                        "new_claude_cli_session",
                        "interrupt_claude",
                        "reset_codex_cli",
                        "interrupt_codex_cli",
                        "save_swarm_blueprint",
                        "reset_swarm_blueprint",
                        "apply_swarm_preset",
                        "set_claude_model",
                        "set_codex_permissions",
                        "refresh_quota",
                        "get_plugin_service_info",
                        "reload_ui_bundle",
                        "restart_plugin_server",
                        "dot_get_status",
                        "dot_update_config",
                        "dot_start_gateway",
                        "dot_test_ping",
                        "dot_check_progress",
                        "dot_renew_subscription",
                        "dot_set_autostart",
                        "gemini_get_status",
                        "gemini_launch_browser",
                        "gemini_close_browser",
                        "gemini_set_headless",
                        "gemini_list_models",
                        "gemini_set_model",
                        "gemini_new_chat",
                        "gemini_update_config",
                        "remote_mcp_get_status",
                        "remote_mcp_update_config",
                        "remote_mcp_rotate_code",
                        "remote_mcp_revoke_client",
                        "remote_mcp_toggle_stop",
                        "remote_mcp_resolve_approval",
                        "new_ag_session",
                        "interrupt_ag",
                        "resume_relay",
                        "ack_ide_wake",
                        "detect_ide_delivery",
                        "open_ide_conv_as_room",
                        "new_ide_conversation",
                        "refresh_ide_conversations",
                        "set_tab_open",
                        "set_ui_prefs",
                        "save_image",
                        "open_thread_as_room",
                        "rename_room",
                        "clear_room_messages",
                        "delete_room",
                        "git_review", "git_publish", "git_forge", "selective_restore",
                        "git_status",
                        "git_file_diff",
                        "git_commit",
                        "checkpoint_create",
                        "checkpoint_rollback",
                        "create_worktree_room",
                        "merge_room_worktree",
                        "cleanup_room_worktree",
                        "standalone_get_info",
                        "standalone_open_window",
                        "cli_accounts_status",
                        "cli_login",
                    ],
                    "default": "update",
                },
                "roomId": {"type": "string", "default": DEFAULT_ROOM_ID},
                "roomName": {"type": "string"},
                "threadId": {"type": "string"},
                "wakeId": {"type": "string"},
                "targetIdeConversationId": {"type": "string"},
                "wakeStatus": {"type": "string", "enum": ["claimed", "dispatched", "failed", "superseded", "cancelled"]},
                "wakeClaimToken": {"type": "string"},
                "sentText": {"type": "string"},
                "sinceMs": {"type": "integer"},
                "ideConversationId": {"type": "string"},
                "tabOpen": {"type": "boolean"},
                "force": {"type": "boolean"},
                "chunkIndex": {"type": "integer"},
                "chunkSize": {"type": "integer"},
                "personaStyle": {"type": "string", "enum": ["anime", "minimal"]},
                "personaWatermark": {"type": "boolean"},
                "layoutMode": {"type": "string", "enum": ["auto", "portrait", "landscape"]},
                "planExpiry": {"type": "object"},
                "imageDataUrl": {"type": "string"},
                "fileName": {"type": "string"},
                "autoMentionAgOnCodexDone": {"type": "boolean"},
                "maxRelayHops": {"type": "integer", "minimum": 0},
                "agEngine": {"type": "string", "enum": ["ide_chat", "agy_cli"]},
                "agIdeConversationId": {"type": "string"},
                "commander": {"type": "string", "enum": ["antigravity", "claude", "codex"]},
                "agExecutor": {"type": "string", "enum": ["codex", "claude", "antigravity", "auto"]},
                "claudeEngine": {"type": "string", "enum": ["desktop", "cli"]},
                "claudePermMode": {"type": "string", "enum": ["readonly_plan", "full_access"]},
                "claudeCliSessionId": {"type": "string"},
                "codexEngine": {"type": "string", "enum": ["app_server", "cli"]},
                "codexCliSessionId": {"type": "string"},
                "swarmTitle": {"type": "string"},
                "swarmEnabled": {"type": "boolean"},
                "swarmMaxWorkers": {
                    "type": "integer", "minimum": 1, "maximum": SWARM_MAX_WORKERS,
                    "description": "Room seat limit. Workers (including planners) and verifiers retain a seat until retired.",
                },
                "swarmAutoMonitor": {"type": "boolean"},
                "swarmAutoNarrator": {"type": "boolean"},
                "swarmBlueprint": {"type": "object"},
                "swarmPreset": {"type": "string"},
                "saveAsGlobal": {"type": "boolean"},
                "newAgSession": {"type": "boolean", "default": True},
                "newCodexThread": {"type": "boolean", "description": "Defaults to false in Claude-only view, true otherwise."},
                "newClaudeChat": {"type": "boolean", "default": True},
                "syncClaudeWindow": {"type": "boolean", "default": False},
                "pipelineMode": {"type": "string", "enum": ["free", "plan_then_exec", "auto_relay", "plan_then_ag", "auto_relay_ag"]},
                "defaultTarget": {"type": "string", "enum": ["antigravity", "claude", "codex", "dot", "gemini"]},
                "dotConfig": {"type": "object"},
                "headless": {"type": "boolean"},
                "headlessMode": {"type": "boolean"},
                "geminiConfig": {"type": "object"},
                "remoteMcpConfig": {"type": "object"},
                "autostartEnabled": {"type": "boolean"},
                "clientId": {"type": "string"},
                "approvalId": {"type": "string"},
                "allow": {"type": "boolean"},
                "emergencyStop": {"type": "boolean"},
                "agModel": {"type": "string"},
                "agEffort": {"type": "string", "enum": ["", "low", "medium", "high", "xhigh", "max"]},
                "agConversationId": {"type": "string"},
                "agOrchestrateMode": {"type": "string", "enum": ["auto_orchestrate", "confirm_before_dispatch"]},
                "dispatchPolicy": {"type": "string", "enum": ["auto", "critical", "step"]},
                "commitPolicy": {"type": "string", "enum": ["manual", "auto", "auto_review"]},
                "agPermMode": {"type": "string", "enum": ["readonly_commander", "full_access"]},
                "codexModel": {"type": "string"},
                "codexEffort": {"type": "string", "enum": ["", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"]},
                "codexServiceTier": {"type": "string", "enum": list(VALID_CODEX_SERVICE_TIERS)},
                "codexApprovalPolicy": {"type": "string", "enum": ["", "never", "on-request", "untrusted", "on-failure"]},
                "codexSandbox": {"type": "string", "enum": ["", "danger-full-access", "workspace-write", "read-only"]},
                "claudeModel": {"type": "string"},
                "claudeEffort": {"type": "string"},
                "wakeMode": {"type": "string", "enum": ["auto", "manual"]},
                "viewMode": {"type": "string", "enum": ["collab", "bridge", "claude", "rollout"]},
                "timeZoneMode": {"type": "string", "enum": ["utc8", "local"]},
                "cwd": {"type": "string"},
                "codexThreadId": {"type": "string"},
            },
        },
    },
    {
        "name": "collab_read_room",
        "description": "Read the unified 4-party collaboration room (messages, tasks, Claude standby state, and live Codex streaming events).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "roomId": {"type": "string", "default": DEFAULT_ROOM_ID},
                "afterSeq": {"type": "integer", "minimum": 0, "default": 0},
                "codexCursor": {"type": "integer", "minimum": 0, "default": 0},
                "swarmAfterSeq": {"type": "integer", "minimum": 0, "default": 0},
                "uiCompact": {"type": "boolean", "default": False},
                "swarmRevision": {"type": "string"},
                "liveRevision": {"type": "string"},
                "taskTokenRevision": {"type": "string"},
                "markActive": {"type": "boolean", "default": False, "description": "Remember this as the active room."},
                "history": {
                    "type": "object",
                    "description": "Read a page of older records for the specified room, newest first. Does not mark it active.",
                    "properties": {
                        "query": {"type": "string", "maxLength": 160},
                        "includeLogs": {"type": "boolean"},
                        "beforeSeq": {"type": "integer", "minimum": 0},
                    },
                },
            },
        },
    },
    {
        "name": "collab_read_multi_rooms",
        "description": "Batch-read multiple open split-pane collaboration rooms in one RPC for multi-pane live monitoring.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "roomIds": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "afterSeqs": {
                    "type": "object",
                    "description": "Map of roomId -> last seen message seq.",
                },
                "codexCursor": {"type": "integer", "minimum": 0, "default": 0},
            },
            "required": ["roomIds"],
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "hub_swarm",
        "description": "Manage the Heterogeneous Multi-Vendor Swarm v3.0 (Antigravity + Claude CLI + Codex CLI) in a room: add/shard workers, switch models, kill members (with git worktree dirty/unmerged protection), create/archive channels, inspect status/models/quotas, or diff/merge worktree branches. Only Coordinator and UI can add/kill/model workers.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["status", "local_commits", "models", "add", "model", "kill", "title", "channel", "merge", "merge_preview", "request_merge", "interrupt", "clear_warning", "blueprint", "kickoff", "review", "retry", "native_swarm", "approve", "reject", "private", "private_history", "reassign", "commit_preview", "commit_worker"],
                },
                "roomId": {"type": "string", "default": DEFAULT_ROOM_ID},
                "name": {"type": "string", "description": "Lowercase worker/group name (e.g. 'codex-map', 'claude-review', 'verifier')."},
                "council": {"type":"boolean"},
                "vendor": {"type": "string", "enum": ["antigravity", "claude", "codex", "api"]},
                "role": {"type": "string", "enum": ["worker", "verifier", "narrator", "monitor"], "default": "worker"},
                "brief": {"type": "string", "description": "Public startup brief posted on the #seq board for this worker."},
                "reviewer": {"type": "string"},
                "targets": {"type":"array","maxItems": SWARM_MAX_WORKERS,"items":{"type":"object",
                            "required":["name","headSha","reviewer"],"properties":{
                            "name":{"type":"string"},"headSha":{"type":"string"},"reviewer":{"type":"string"}}}},
                "expectedMembers": {"type":"array","items":{"type":"string"}, "description":"merge_preview 和 request_merge 使用相同的有序执行员名单。"},
                "approvalId": {"type": "string"},
                "previewId": {"type": "string"},
                "commitMessage": {"type": "string"},
                "acceptanceCriteria": {"type": "string"},
                "goal": {"type": "string", "description": "Goal description for action='kickoff'."},
                "forceDirect": {"type": "boolean", "default": False, "description": "Skip pre-meeting and directly spawn implementers + verifier on action='kickoff'."},
                "preset": {"type": "string", "description": "Preset id for action='blueprint' (trio_classic | codex_parallel | claude_review_heavy | ag_native_swarm)."},
                "blueprint": {"type": "object", "description": "Custom blueprint payload for action='blueprint'."},
                "saveAsGlobal": {"type": "boolean", "default": False},
                "resetToGlobal": {"type": "boolean", "default": False},
                "model": {"type": "string", "description": "Model ID; omitted inherits from room Swarm blueprint (Antigravity defaults to gemini-4-neon-high). Codex service tier follows user settings."},
                "effort": {"type": "string"},
                "permMode": {"type": "string", "enum": ["readonly_plan", "full_access"]},
                "workspace": {"type": "string", "enum": ["inherit", "share", "branch"]},
                "channels": {"type": "array", "items": {"type": "string"}},
                "tasks": {
                    "type": "array", "items": {"type": "string"}, "maxItems": SWARM_MAX_WORKERS,
                    "description": "Per-worker targets. When non-empty this list determines the batch size instead of n.",
                },
                "n": {
                    "type": "integer", "minimum": 1, "maximum": SWARM_MAX_WORKERS,
                    "description": "Count for add (default 1) or kickoff (default from blueprint), subject to free seats.",
                },
                "fork": {"type": "string", "description": "Optional existing same-vendor member name to fork context from."},
                "title": {"type": "string"},
                "reason": {"type": "string"},
                "force": {"type": "boolean", "default": False},
                "op": {"type": "string", "enum": ["list", "create", "subscribe", "unsubscribe", "archive"]},
                "channel": {"type": "string"},
                "topic": {"type": "string"},
                "mergeMode": {"type": "string", "enum": ["diff", "merge", "cherry-pick"], "default": "diff"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "hub_post_message",
        "description": "Post a message to the room's shared Swarm #seq board. Use @name / @group / @all / @#channel to wake target workers; the dispatcher cannot sign a review or post as a worker. Only close after independent verification. Use `Screenshot: <path> | <caption>` for UI progress reels.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "roomId": {"type": "string", "default": DEFAULT_ROOM_ID},
                "channel": {"type": "string", "default": "main"},
                "asMember": {"type": "string", "default": "coordinator"},
                "text": {"type": "string"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "hub_read_board",
        "description": "Read posts from the shared Swarm #seq board (or pass status=true for full member state/cursor/worktree diagnostics).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "roomId": {"type": "string", "default": DEFAULT_ROOM_ID},
                "since": {"type": "integer", "minimum": 0, "default": 0},
                "channel": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 300, "default": 100},
                "status": {"type": "boolean", "default": False},
                "asMember": {"type": "string", "default": "coordinator"},
            },
        },
    },
    {
        "name": "hub_swarm_wait",
        "description": "Register parked board cursor (since + mentions_only) for zero-cost waiting until a matching post wakes you.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "roomId": {"type": "string", "default": DEFAULT_ROOM_ID},
                "since": {"type": "integer", "minimum": 0, "default": 0},
                "mentions_only": {"type": "boolean", "default": True},
                "asMember": {"type": "string", "default": "coordinator"},
            },
        },
    },
]


def _check_service_tier(args: dict[str, Any]) -> None:
    for key in ("serviceTier", "serviceTierForTurn", "codexServiceTier"):
        val = args.get(key)
        if val is not None and (not isinstance(val, str) or val.strip().lower() not in VALID_CODEX_SERVICE_TIERS):
            raise ValueError(f"Unsupported {key}={val!r}; allowed: default, flex, fast, priority.")


def _resolve_thread_meta(bridge: AppServerBridge, thread_id: str, threads: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if threads:
        for t in threads:
            if isinstance(t, dict) and t.get("id") == thread_id:
                return t
    try:
        res = bridge.request("thread/read", {"threadId": thread_id, "includeTurns": False})
        if isinstance(res, dict) and isinstance(res.get("thread"), dict):
            return res["thread"]
    except Exception:
        pass
    return {}


def _fetch_history_items(
    bridge: AppServerBridge,
    thread_id: str,
    limit: int = 8,
    max_items: int = 200,
    thread_meta: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    if not thread_id:
        return []
    try:
        meta = thread_meta if thread_meta is not None else _resolve_thread_meta(bridge, thread_id)
        res = bridge.request(
            "thread/turns/list",
            {
                "threadId": thread_id,
                "limit": max(1, min(limit, 30)),
                "sortDirection": "desc",
                "itemsView": "full",
            },
        )
        raw_turns = res.get("data", []) if isinstance(res, dict) else []
        # sortDirection="desc" returns newest first; reverse for chronological display.
        turns_chrono = list(reversed(raw_turns))
        with bridge._event_cond:
            live_tids = {turn for _, turn in bridge._active_turns.values()}
        turns_usage = bridge.telemetry.get_turns_usage(thread_id, turns_chrono, active_turn_ids=live_tids)
        items = normalize_turn_items(
            turns_chrono,
            thread_meta=meta,
            turn_senders=bridge.get_turn_senders(),
            turns_usage=turns_usage,
        )
        if len(items) > max_items:
            excess = len(items) - max_items
            drop_indices: set[int] = set()
            for idx, it in enumerate(items):
                if excess <= 0:
                    break
                if it.get("kind") in ("tool", "reasoning"):
                    drop_indices.add(idx)
                    excess -= 1
            items = [it for idx, it in enumerate(items) if idx not in drop_indices]
            if len(items) > max_items:
                items = items[-max_items:]
        return items
    except Exception as exc:
        log_err(f"History fetch failed for {thread_id}: {exc}")
        return []


def _extract_codex_turn_ids_from_messages(messages: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for m in messages:
        if not isinstance(m, dict) or m.get("sender") != "codex":
            continue
        raw = str(m.get("taskId") or "")
        if not raw:
            continue
        parts = raw.split(":")
        if len(parts) >= 2 and parts[0] in ("msg", "cmd", "file", "reason", "rsn", "plan", "mcp", "summary", "turnerr"):
            tid = parts[1].strip()
            if tid and tid not in seen:
                seen.add(tid)
                out.append(tid)
    return out


def _get_fresh_pending_ide_wakes(bridge: AppServerBridge) -> list[dict[str, Any]]:
    """Remove only wakes whose unique marker is present in their original transcript."""
    fresh: list[dict[str, Any]] = []
    transcripts: dict[str, list[dict[str, Any]]] = {}
    for wake in bridge.hub.list_pending_ide_wakes():
        cid = str(wake["targetIdeConversationId"])
        if cid and cid not in transcripts:
            try:
                transcripts[cid], _ = bridge.ide.read_transcript_items(cid, limit=120)
            except Exception:
                transcripts[cid] = []
        marker = ide_wake_marker(wake["id"])
        if cid and any(
            it.get("kind") == "user" and str(it.get("text") or "").split("\n", 1)[0].strip() == marker
            for it in transcripts[cid]
        ):
            bridge.hub.ack_ide_wake(wake["id"], wake["roomId"], cid, new_status="dispatched", marker_seen=True)
        else:
            fresh.append(wake)
    return fresh


def _detect_active_ide_conv_id(
    bridge: AppServerBridge,
    ide_convs: list[dict[str, Any]],
    *,
    only_if_needed: bool = False,
) -> str:
    env_cid = bridge.ide.get_current_env_conv_id()
    if env_cid:
        return env_cid
    if only_if_needed:
        return ""
    candidates: list[tuple[str, str]] = [
        (str(c.get("conversationId") or ""), str(c.get("title") or ""))
        for c in ide_convs
        if c.get("conversationId")
    ]
    if not candidates:
        return ""
    try:
        return bridge.ide.detect_foreground_conversation_id(candidates, cache_ttl_sec=1.5)
    except Exception:
        return ""


def _ui_revision(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8", errors="surrogatepass")
    return hashlib.blake2s(raw, digest_size=16).hexdigest()


def _compact_poll(out: dict[str, Any], request: dict[str, Any]) -> None:
    """Only omit data this particular view has acknowledged, never data sent to another client."""
    sw = out["swarm"]
    overview = sw.get("overview") or {}
    stable = {k: v for k, v in sw.items() if k not in ("posts", "liveItems")}
    # The synthesized overview timestamps the read, even when no state has changed.
    if overview.get("source") == "fallback":
        view = dict(overview.get("view") or {})
        view.pop("updated_at", None)
        stable["overview"] = {**overview, "view": view}
    sw["revision"] = _ui_revision(stable)
    sw["liveRevision"] = _ui_revision(sw["liveItems"])
    incremental = int(request.get("afterSeq") or 0) > 0
    if incremental and not sw["posts"] and request.get("swarmRevision") == sw["revision"]:
        del out["swarm"]
        if request.get("liveRevision") != sw["liveRevision"]:
            out["swarmStream"] = {k: sw[k] for k in ("roomId", "revision", "liveRevision", "liveItems")}
    if "taskTokenMap" in out:
        revision = _ui_revision(out["taskTokenMap"])
        if incremental and request.get("taskTokenRevision") == revision:
            del out["taskTokenMap"]
        else:
            out["taskTokenRevision"] = revision


def _build_collab_room_state(
    bridge: AppServerBridge,
    room_id: str = DEFAULT_ROOM_ID,
    after_seq: int = 0,
    codex_cursor: int = 0,
    msg_limit: int = 80,
    swarm_after_seq: int = 0,
    ui_compact: bool = False,
) -> dict[str, Any]:
    room = bridge.hub.get_or_create_room(room_id)
    standing_by = bridge.hub.is_claude_standing_by(room_id)
    messages = bridge.hub.read_messages(room_id, after_seq=after_seq, limit=msg_limit)
    tasks = bridge.hub.list_recent_tasks(room_id, limit=15, compact=ui_compact)
    codex_tid = str(room.get("codexThreadId") or "").strip()
    if codex_tid:
        codex_events = bridge.read_events(
            cursor=codex_cursor, thread_id=codex_tid, room_id=room_id, max_events=120,
        )
    else:
        codex_events = {
            "cursor": codex_cursor,
            "nextCursor": bridge.current_seq(),
            "events": [],
            "eventCount": 0,
            "pendingApprovalRequests": [],
            "activeTurnId": None,
            "activeTurnStartedAtMs": None,
            "allActiveTurns": {},
        }
    tz_mode = str(room.get("timeZoneMode") or "utc8")
    ag_engine = str(room.get("agEngine") or "ide_chat")
    ide_cid = str(room.get("agIdeConversationId") or "").strip()
    ide_messages: list[dict[str, Any]] = []
    if ag_engine != "agy_cli" and ide_cid:
        ide_messages, _ = bridge.ide.read_transcript_items(ide_cid, limit=60)
    codex_turn_ids = _extract_codex_turn_ids_from_messages(messages)
    codex_turn_models = bridge.telemetry.get_turns_model_map(codex_tid, codex_turn_ids) if (codex_tid and codex_turn_ids) else {}
    now_m = time.monotonic()
    ic_ts, ic_val = bridge._ide_convs_cache
    if ic_ts > 0 and (now_m - ic_ts) < 4.0 and after_seq > 0:
        ide_convs = ic_val
    else:
        ide_convs = bridge.ide.list_conversations(limit=25)
        bridge._ide_convs_cache = (now_m, ide_convs)
    pending_wakes = _get_fresh_pending_ide_wakes(bridge)
    env_ide_cid = bridge.ide.get_current_env_conv_id()
    active_ide_cid = env_ide_cid or _detect_active_ide_conv_id(
        bridge, ide_convs, only_if_needed=(not pending_wakes)
    )
    codex_engine = str(room.get("codexEngine") or "app_server")
    codex_health_obj = (
        bridge.codex_cli.get_health(room_id)
        if codex_engine == "cli"
        else {**bridge.get_codex_health(), "engine": "app_server"}
    )
    sw_hit = bridge._swarm_status_cache.get(room_id)
    if (sw_hit and (swarm_after_seq > 0 or (ui_compact and after_seq > 0)) and (now_m - sw_hit[0]) < 2.5 and not messages
            and sw_hit[1].get("maxWorkers") == room.get("swarmMaxWorkers")):
        swarm_status = sw_hit[1]
    else:
        swarm_status = bridge.swarm.get_status(room_id, poll=True)
        bridge._swarm_status_cache[room_id] = (now_m, swarm_status)
    if room.get("swarmEnabled"):
        if swarm_after_seq > 0:
            swarm_posts = bridge.hub.read_swarm_board(room_id, since=swarm_after_seq, channel="*", limit=60)
        else:
            swarm_posts = bridge.hub.read_swarm_board(room_id, since=0, channel="*", limit=120)
    else:
        swarm_posts = {"posts": [], "head": 0, "hasMore": False}
    last_tm_ts = bridge._token_map_sent_ts.get(room_id, 0.0)
    need_token_map = (not ui_compact) or after_seq == 0 or bool(messages) or (now_m - last_tm_ts) >= 12.0
    if need_token_map:
        task_token_map: dict[str, Any] | None = bridge.hub.get_task_token_map(room_id)
        bridge._token_map_sent_ts[room_id] = now_m
    else:
        task_token_map = None
    out: dict[str, Any] = {
        "room": room,
        "rooms": bridge.hub.list_rooms(),
        "roomStatuses": bridge.get_rooms_live_status(),
        "agSessions": bridge.hub.list_ag_sessions(limit=25),
        "ideConversations": ide_convs,
        "hostIdeConvId": env_ide_cid,
        "activeIdeConvId": active_ide_cid,
        "ideMessages": ide_messages,
        "codexTurnModels": codex_turn_models,
        "pendingIdeWakes": pending_wakes,
        "uiPrefs": bridge.hub.get_ui_prefs(),
        "claudeStandingBy": standing_by,
        "health": {
            "antigravity": bridge.get_effective_ag_health(room_id),
            "claude": bridge.get_claude_health(room_id),
            "codex": codex_health_obj,
            "dot": bridge.dot.get_health(room_id),
            "gemini": bridge.gemini_web.get_health(room_id),
            "remoteMcp": bridge.remote_mcp.get_status(force=False),
        },
        "remoteApprovals": bridge.remote_mcp.list_pending_approvals(),
        "threadPermissions": bridge.get_thread_permissions(codex_tid, room),
        "telemetry": bridge.get_telemetry_summary(codex_tid, room_id, tz_mode=tz_mode, room=room),
        "messages": messages,
        "tasks": tasks,
        "codexEvents": codex_events,
        "codexCliEvents": {
            "running": bool(codex_health_obj.get("running")),
            "activeStartedAtMs": codex_health_obj.get("activeStartedAtMs"),
            "liveItems": bridge.codex_cli.get_live_items(room_id, "codex"),
        } if codex_engine == "cli" else {"running": False, "liveItems": []},
        "agEvents": bridge.agy.get_live_state(room_id) if ag_engine == "agy_cli" else {"running": False, "liveItems": []},
        "claudeEvents": bridge.claude_cli.get_live_state(room_id) if str(room.get("claudeEngine") or "desktop") == "cli" else {"running": False, "liveItems": []},
        "dotEvents": bridge.dot.get_live_state(room_id),
        "geminiEvents": bridge.gemini_web.get_live_state(room_id),
        "swarm": {
            **swarm_status,
            "pendingApprovals": bridge.hub.pending_swarm_approvals(room_id),
            "posts": swarm_posts["posts"],
            "liveItems": bridge.swarm.get_member_live_items(room_id) if room.get("swarmEnabled") else [],
        },
    }
    if any(m.get("reviewStatus") == "merged" for m in swarm_status.get("members", [])):
        logged = any(str(m.get("meta") or "").startswith("swarm_merge:") for m in messages)
        prior = bridge.swarm.prior_merge(room, swarm_status["members"], load=after_seq == 0 and not logged)
        if prior and not logged:
            out["swarm"]["priorMerge"] = prior
    if task_token_map is not None:
        out["taskTokenMap"] = task_token_map
    return out


def _norm_cwd(path_str: str | None) -> str:
    return (path_str or "").strip().replace("/", "\\").rstrip("\\").lower()


def _extract_meta_conv_id(request_meta: dict[str, Any] | None) -> str:
    if not isinstance(request_meta, dict):
        return ""
    for key in (
        "conversationId",
        "conversation_id",
        "cascadeId",
        "cascade_id",
        "com.google.antigravity/conversationId",
    ):
        val = request_meta.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    nested = request_meta.get("com.google.antigravity/context")
    if isinstance(nested, dict):
        for key in ("conversationId", "cascadeId"):
            val = nested.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _resolve_room_context(
    bridge: AppServerBridge,
    *,
    room_id: str | None = None,
    ide_conv_id: str | None = None,
    thread_id: str | None = None,
    request_meta: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    rooms = bridge.hub.list_rooms()
    open_rooms = [r for r in rooms if r.get("tabOpen") is not False]
    ordered_rooms = open_rooms + [r for r in rooms if r.get("tabOpen") is False]
    explicit_rid = str(room_id or "").strip()
    if explicit_rid.lower() == "auto":
        explicit_rid = ""
    explicit_cid = str(ide_conv_id or "").strip()

    def resolved(rid: str, source: str, cid: str = "") -> tuple[dict[str, Any], list[dict[str, Any]]]:
        return {"resolvedRoomId": rid, "matchedIdeConvId": cid, "matchSource": source}, rooms

    def find_ide(cid: str, restrict_room: str = "") -> str:
        return next((
            str(room["id"]) for room in ordered_rooms
            if cid and room.get("agIdeConversationId") == cid and (not restrict_room or room["id"] == restrict_room)
        ), "")

    if explicit_cid:
        rid = find_ide(explicit_cid, explicit_rid)
        if not rid:
            return {
                "ok": False, "resolvedRoomId": "", "matchedIdeConvId": "",
                "requestedIdeConvId": explicit_cid, "matchSource": "ideConversationId",
                "reason": "ide_conversation_not_bound",
                "error": "指定的 IDE 对话未绑定到请求的协同频道。",
            }, rooms
        return resolved(rid, "ideConversationId", explicit_cid)
    if explicit_rid:
        return resolved(explicit_rid, "roomId")

    for source, cid in (
        ("_meta", _extract_meta_conv_id(request_meta)),
        ("environment", bridge.ide.get_current_env_conv_id()),
    ):
        rid = find_ide(cid)
        if rid:
            return resolved(rid, source, cid)
    if thread_id:
        for room in ordered_rooms:
            if room.get("codexThreadId") == thread_id:
                return resolved(str(room["id"]), "threadId")

    bound_cids = {r.get("agIdeConversationId") for r in ordered_rooms if r.get("agIdeConversationId")}
    if bound_cids:
        candidates = [
            (str(conv["conversationId"]), str(conv["title"]))
            for conv in bridge.ide.list_conversations(limit=40)
            if conv.get("conversationId") in bound_cids and conv.get("title")
        ]
        if candidates:
            cid = bridge.ide.detect_foreground_conversation_id(candidates)
            rid = find_ide(cid)
            if rid:
                return resolved(rid, "foreground", cid)
    last_rid = bridge.hub.get_last_active_room_id()
    if any(r["id"] == last_rid for r in open_rooms):
        return resolved(last_rid, "lastActiveRoom")
    if open_rooms:
        return resolved(str(open_rooms[0]["id"]), "firstOpenRoom")
    return resolved(DEFAULT_ROOM_ID, "default")


def _team_roles(room: dict[str, Any]) -> dict[str, str]:
    commander, executor = room_roles(room)
    if executor == "antigravity":
        ag_role, default_target = "executor", commander
        directive = (
            f"当前频道由 {commander.capitalize()} 指挥、Antigravity 实施。"
            "请直接在工作区实施并验证；需要协助时派发 plan 或 review。"
        )
    elif commander == "antigravity":
        ag_role, default_target = "commander", executor
        directive = f"请拆单并用 director_dispatch_task(target='{executor}', wait=false) 异步派发。"
    else:
        ag_role, default_target = "observer", executor
        directive = f"当前频道由 {commander.capitalize()} 指挥、{executor.capitalize()} 实施。"
    return {
        "commander": commander, "executor": executor, "antigravityRole": ag_role,
        "roleDirective": directive, "defaultExecutor": default_target,
        "defaultKind": default_task_kind(room, default_target),
    }


def _role_block(room: dict[str, Any], target: str, kind: str) -> dict[str, Any] | None:
    error = dispatch_role_error(room, target, kind)
    if not error:
        return None
    return {"ok": False, "blocked": True, "reason": "role_inversion_blocked",
            "roomId": room["id"], "roomName": room["name"], **_team_roles(room), "error": error}


def _create_dispatch_gate(
    bridge: AppServerBridge, room: dict[str, Any], target: str, kind: str, prompt: str,
    context_files: list[str], *, relay_round: int | None = None, wake_source: str = "",
) -> dict[str, Any]:
    author = wake_source or "antigravity"
    task = bridge.hub.create_task(
        room_id=room["id"], target=target, kind=kind, sender="antigravity_director" if author == "antigravity" else author,
        prompt=prompt, context_files=context_files, status="awaiting_approval",
        handoff_status="awaiting_dispatch_approval", relay_round=relay_round,
    )
    bridge.hub.add_message(
        room["id"], author, author.capitalize(), "approval_gate",
        f"拆单待确认 · 派发给 {target.capitalize()}", prompt, meta=f"dispatch:{target}:{task['id']}", task_id=task["id"],
    )
    return {
        "ok": True, "status": "awaiting_user_approval", "room": room, "target": target,
        "task": task, "taskId": task["id"], "note": "已生成拆单确认卡片，批准后派发。",
    }


def _build_fast_boot_payload(
    bridge: AppServerBridge,
    *,
    thread_id: str | None = None,
    room_id: str | None = None,
    ide_conv_id: str | None = None,
    request_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return an instant (<10ms) boot payload for codex_open_monitor so the iframe splash mounts immediately."""
    bridge.mark_ui_host()
    rooms = bridge.hub.list_rooms()
    open_rooms = [r for r in rooms if r.get("tabOpen") is not False]
    ordered_rooms = open_rooms + [r for r in rooms if r.get("tabOpen") is False]
    explicit_rid = str(room_id or "").strip()
    if explicit_rid.lower() == "auto":
        explicit_rid = ""
    explicit_cid = str(ide_conv_id or "").strip()

    def find_ide(cid: str, restrict_room: str = "") -> str:
        return next((
            str(room["id"]) for room in ordered_rooms
            if cid and room.get("agIdeConversationId") == cid and (not restrict_room or room["id"] == restrict_room)
        ), "")

    if explicit_cid:
        rid = find_ide(explicit_cid, explicit_rid)
        if not rid:
            return {
                "ok": False,
                "fastBoot": False,
                "resolvedRoomId": "",
                "matchedIdeConvId": "",
                "requestedIdeConvId": explicit_cid,
                "matchSource": "ideConversationId",
                "reason": "ide_conversation_not_bound",
                "error": "指定的 IDE 对话未绑定到请求的协同频道。",
            }
        resolved_rid, matched_cid, match_source = rid, explicit_cid, "ideConversationId"
    elif explicit_rid:
        resolved_rid, matched_cid, match_source = explicit_rid, "", "roomId"
    else:
        resolved_rid, matched_cid, match_source = "", "", ""
        for source, cid in (
            ("_meta", _extract_meta_conv_id(request_meta)),
            ("environment", bridge.ide.get_current_env_conv_id()),
        ):
            rid = find_ide(cid)
            if rid:
                resolved_rid, matched_cid, match_source = rid, cid, source
                break
        if not resolved_rid and thread_id:
            for room in ordered_rooms:
                if room.get("codexThreadId") == thread_id:
                    resolved_rid, match_source = str(room["id"]), "threadId"
                    break
        if not resolved_rid:
            last_rid = bridge.hub.get_last_active_room_id()
            if any(r["id"] == last_rid for r in open_rooms):
                resolved_rid, match_source = last_rid, "lastActiveRoom"
            elif open_rooms:
                resolved_rid, match_source = str(open_rooms[0]["id"]), "firstOpenRoom"
            else:
                resolved_rid, match_source = DEFAULT_ROOM_ID, "default"

    # Prewarm slow subsystems asynchronously while the iframe paints the opening splash screen.
    def _prewarm() -> None:
        if os.environ.get("COLLAB_DESKTOP_HOME"):
            return
        try:
            list_agy_models(blocking=False)
        except Exception:
            pass
        try:
            import agy_bridge as _ab
            _ab.get_agy_quota_cached(force_refresh=False)
        except Exception:
            pass
        try:
            bridge.telemetry._list_codex_threads()
        except Exception:
            pass

    threading.Thread(target=_prewarm, daemon=True, name="monitor-prewarm").start()

    return {
        "ok": True,
        "fastBoot": True,
        "resolvedRoomId": resolved_rid,
        "matchedIdeConvId": matched_cid,
        "matchSource": match_source,
        "selectedThreadId": str(thread_id or ""),
        "uiPrefs": bridge.hub.get_ui_prefs(),
    }


def _build_snapshot(
    bridge: AppServerBridge,
    thread_id: str | None = None,
    room_id: str | None = None,
    ide_conv_id: str | None = None,
    request_meta: dict[str, Any] | None = None,
    cursor: int = 0,
    turn_limit: int = 8,
    max_items: int = 200,
) -> dict[str, Any]:
    resolution, _ = _resolve_room_context(
        bridge,
        room_id=room_id,
        ide_conv_id=ide_conv_id,
        thread_id=thread_id,
        request_meta=request_meta,
    )
    if resolution.get("ok") is False:
        return resolution
    active_room_id = str(resolution["resolvedRoomId"])
    auto_matched_cid = str(resolution["matchedIdeConvId"])
    bridge.mark_ui_host()
    page = bridge.list_codex_threads(25)
    threads = page["data"] if isinstance(page, dict) else []
    room = bridge.hub.get_or_create_room(active_room_id)
    if not room.get("codexThreadId") and threads and active_room_id == DEFAULT_ROOM_ID:
        room_cwd_norm = _norm_cwd(room.get("cwd"))
        matched = next(
            (t for t in threads if isinstance(t, dict) and room_cwd_norm and _norm_cwd(t.get("cwd")) == room_cwd_norm),
            None,
        )
        if matched and matched.get("id"):
            room = bridge.hub.update_room(active_room_id, codexThreadId=str(matched["id"]))

    if (
        active_room_id == DEFAULT_ROOM_ID
        and str(room.get("agEngine") or "ide_chat") != "agy_cli"
        and not str(room.get("agIdeConversationId") or "").strip()
    ):
        env_cid = bridge.ide.get_current_env_conv_id()
        if env_cid:
            room = bridge.hub.update_room(active_room_id, agIdeConversationId=env_cid)

    selected = thread_id or str(room.get("codexThreadId") or "")
    thread_meta = _resolve_thread_meta(bridge, selected, threads=threads) if selected else {}
    history_items = (
        _fetch_history_items(bridge, selected, limit=turn_limit, max_items=max_items, thread_meta=thread_meta)
        if selected
        else []
    )
    with bridge.hub.poll_reads():
        collab = _build_collab_room_state(bridge, active_room_id, after_seq=0, codex_cursor=cursor, msg_limit=50)
    _compact_poll(collab, {})
    events = (
        bridge.read_events(cursor=cursor, thread_id=thread_id, max_events=200)
        if thread_id and thread_id != room.get("codexThreadId")
        else collab["codexEvents"]
    )
    tz_mode = str(room.get("timeZoneMode") or "utc8")
    telemetry = collab.get("telemetry") or bridge.get_telemetry_summary(selected, active_room_id, tz_mode=tz_mode)
    if selected and selected != room.get("codexThreadId"):
        telemetry = bridge.get_telemetry_summary(selected, active_room_id, tz_mode=tz_mode)
    return {
        "selectedThreadId": selected,
        "threadMeta": thread_meta,
        "threadPermissions": bridge.get_thread_permissions(selected, room),
        "threads": threads,
        "historyItems": history_items,
        "events": events,
        "collab": collab,
        "rooms": collab.get("rooms") or [],
        "roomStatuses": collab.get("roomStatuses") or {},
        "agSessions": collab.get("agSessions") or [],
        "ideConversations": collab.get("ideConversations") or [],
        "hostIdeConvId": collab.get("hostIdeConvId") or "",
        "activeIdeConvId": collab.get("activeIdeConvId") or auto_matched_cid or "",
        **resolution,
        "autoMatchedIdeConvId": auto_matched_cid,
        "uiPrefs": collab.get("uiPrefs") or bridge.hub.get_ui_prefs(),
        "pendingIdeWakes": collab.get("pendingIdeWakes") or [],
        "health": collab.get("health") or {},
        "telemetry": telemetry,
        "models": bridge.list_available_models(),
        "agModels": [] if os.environ.get("COLLAB_DESKTOP_HOME") else list_agy_models(),
        "configDefaults": read_codex_config_defaults(),
    }


def _send_cloud_task(bridge: AppServerBridge, task: dict[str, Any]) -> dict[str, Any]:
    """Start a single already-created Dot/Gemini task for any dispatch entry point."""
    target, rid, tid = task["target"], task["roomId"], task["id"]
    kwargs = dict(room_id=rid, prompt=task["prompt"], task_id=tid, sender=task["sender"])
    try:
        if target == "gemini":
            result = bridge.gemini_web.send_prompt(
                **kwargs, attachments=_collect_valid_local_images(task.get("contextFiles")),
            )
        elif target == "dot":
            result = bridge.dot.send_prompt(**kwargs)
        else:
            raise ValueError("未知云端目标")
        if result.get("ok"):
            return result
        error = str(result.get("error") or f"{target.capitalize()} 发送失败")
    except Exception as exc:
        error = str(exc) or f"{target.capitalize()} 启动失败"
    bridge.hub.fail_task(tid, error)
    bridge.hub.add_message(rid, target, target.capitalize(), "error", f"{target.capitalize()} 发送失败",
                           error, meta=tid, task_id=tid)
    return {"ok": False, "error": error}


def _dispatch_director_task(bridge: AppServerBridge, room_id: str, args: dict[str, Any]) -> dict[str, Any]:
    room = bridge.hub.get_or_create_room(room_id)
    roles = _team_roles(room)
    target = str(args.get("target") or "").strip().lower() or roles["defaultExecutor"]
    if target not in ("claude", "codex", "dot", "gemini"):
        raise ValueError(f"director_dispatch_task target must be claude, codex, dot, or gemini, got {target!r}")
    prompt = str(args["prompt"]).strip()
    if not prompt:
        raise ValueError("prompt cannot be empty")
    kind = str(args.get("kind") or default_task_kind(room, target)).strip().lower()
    blocked = _role_block(room, target, kind)
    if blocked:
        return blocked
    context_files = [str(p) for p in args["contextFiles"]] if isinstance(args.get("contextFiles"), list) else []
    for image in _collect_valid_local_images(args.get("images")):
        if image not in context_files:
            context_files.append(image)
    wait = bool(args.get("wait", False))
    timeout_sec = max(10, min(int(args.get("timeoutSec", 300 if target in ("dot", "gemini") else 600)), 1800))
    if room.get("agOrchestrateMode") == "confirm_before_dispatch":
        return _create_dispatch_gate(bridge, room, target, kind, prompt, context_files)
    if target in ("dot", "gemini"):
        task = bridge.hub.create_task(
            room_id, target, kind, "antigravity_director", prompt, context_files=context_files, status="running",
        )
        bridge.hub.add_message(
            room_id, "antigravity", "Antigravity", "user", f"总指挥派单 → {target.capitalize()}",
            f"@{target.capitalize()} {prompt}", meta=task["id"], task_id=task["id"],
        )
        sent = _send_cloud_task(bridge, task)
        info = {"target": target, "taskId": task["id"], target: sent}
        if not wait or not sent["ok"]:
            return {**info, "ok": sent["ok"], "status": f"dispatched_to_{target}" if sent["ok"] else "failed",
                    "error": sent.get("error")}
        done = bridge.hub.wait_for_task(task["id"], timeout_sec=float(timeout_sec), stop_event=bridge._handoff_stop)
        return {**info, "ok": bool(done and done.get("status") == "completed"),
                "status": done.get("status") if done else "timeout", "resultText": (done or {}).get("resultText", "")}
    cl_engine = room.get("claudeEngine") or "desktop"
    target_label = f"Claude ({'CLI' if cl_engine == 'cli' else 'App'}·{'执行' if kind == 'implement' else '规划 / 复核'})"
    # auto_orchestrate mode: dispatch immediately
    if target == "claude":
        delegate_cli_to_ui = (
            cl_engine == "cli"
            and (not bridge._is_ui_host)
            and bridge.hub.is_ui_bridge_alive(exclude_pid=os.getpid())
        )
        task = bridge.hub.create_task(
            room_id=room_id,
            target="claude",
            kind=kind,
            sender="antigravity_director",
            prompt=prompt,
            context_files=context_files,
            status="pending",
            handoff_status="queued_for_claude_cli" if delegate_cli_to_ui else "dispatched_to_claude",
        )
        bridge.hub.add_message(
            room_id,
            "antigravity",
            "Antigravity",
            "user",
            f"总指挥派单 → {target_label}",
            f"@Claude {prompt}",
            meta=task["id"],
            task_id=task["id"],
        )
        if cl_engine == "cli":
            if delegate_cli_to_ui:
                cli_res: dict[str, Any] = {"ok": True, "queuedForUiHost": True, "taskId": task["id"]}
            else:
                cli_res = bridge.claude_cli.send_prompt(
                    room_id=room_id,
                    prompt=prompt,
                    task_id=task["id"],
                    kind=kind,
                )
            if not wait:
                return {
                    "ok": bool(cli_res.get("ok")),
                    "status": "dispatched_async" if cli_res.get("ok") else "failed",
                    "target": "claude",
                    "engine": "cli",
                    "taskId": task["id"],
                    "claudeCli": cli_res,
                    "note": "任务已异步派发给隔离后台 Claude Code CLI。请用 1~2 句话告知用户后立刻结束本轮休眠，Claude 执行完成后宿主会自动 @Antigravity 唤醒你跟进进度，验收交给独立验收员。",
                }
            done = bridge.hub.wait_for_task(task["id"], timeout_sec=float(timeout_sec), stop_event=bridge._handoff_stop)
            return {
                "ok": bool(done and done.get("status") == "completed"),
                "status": done.get("status") if done else "timeout",
                "target": "claude",
                "engine": "cli",
                "taskId": task["id"],
                "resultText": done.get("resultText", "") if done else "",
            }
        standby = bridge.hub.is_claude_standing_by(room_id)
        wake_res: dict[str, Any] = {"woke": False, "reason": "claude_in_standby_loop" if standby else "manual_wake_mode"}
        if not standby and room.get("wakeMode") != "manual":
            act_txt = "直接执行并验证后调用 claude_submit_plan(requestCodexHandoff=false) 提交执行汇报" if kind == "implement" else "分析后调用 claude_submit_plan 提交方案"
            trigger = (
                f"请立即调用 collab-hub 的 claude_get_pending_task（roomId=\"{room_id}\"）"
                f"读取 Antigravity 总指挥派发的任务 {task['id']}，{act_txt}。"
            )
            wake_res = wake_claude_desktop(trigger)
        if not wait:
            return {
                "ok": True,
                "status": "dispatched_async",
                "target": "claude",
                "engine": "desktop",
                "taskId": task["id"],
                "wakeup": wake_res,
                "note": "任务已异步派发给 Claude Desktop。请用 1~2 句话告知用户后立刻结束本轮休眠（零额度空耗，严禁轮询），Claude 提交汇报后宿主会自动 @Antigravity 唤醒你。",
            }
        done = bridge.hub.wait_for_task(task["id"], timeout_sec=float(timeout_sec), stop_event=bridge._handoff_stop)
        return {
            "ok": bool(done and done.get("status") == "completed"),
            "status": done.get("status") if done else "timeout",
            "target": "claude",
            "taskId": task["id"],
            "resultText": done.get("resultText", "") if done else "",
            "handoffPrompt": done.get("handoffPrompt", "") if done else "",
            "wakeup": wake_res,
        }

    # target == "codex"
    task = bridge.hub.create_task(
        room_id=room_id,
        target="codex",
        kind=kind,
        sender="antigravity_director",
        prompt=prompt,
        context_files=context_files,
        status="pending",
        handoff_status="queued_for_codex",
    )
    bridge.hub.add_message(
        room_id,
        "antigravity",
        "Antigravity",
        "user",
        "总指挥派单 → Codex",
        f"@Codex {prompt}",
        meta=task["id"],
        task_id=task["id"],
    )
    if not wait:
        return {
            "ok": True,
            "status": "queued_for_codex_async",
            "target": "codex",
            "taskId": task["id"],
            "note": "任务已异步派发给 Codex。请用 1~2 句话告知用户后立刻结束本轮休眠（零额度空耗，严禁轮询），Codex 完成后宿主会自动 @Antigravity 唤醒你跟进进度，验收交给独立验收员。",
        }
    done = bridge.hub.wait_for_task(task["id"], timeout_sec=float(timeout_sec), stop_event=bridge._handoff_stop)
    return {
        "ok": bool(done and done.get("status") == "completed"),
        "status": done.get("status") if done else "timeout",
        "target": "codex",
        "taskId": task["id"],
        "resultText": done.get("resultText", "") if done else "",
    }

def _before_user_turn(bridge: AppServerBridge, room: dict[str, Any], target: str, prompt: str) -> None:
    """Freeze files before giving the next executor a chance to write them."""
    rid = room["id"]
    cwd = str(room.get("cwd") or "").strip()
    if not cwd:
        return
    label = f"{target}: {prompt[:60]}"
    seq = bridge.hub.get_room_max_seq(rid)
    try:
        cp = create_git_checkpoint(cwd, rid, label=label)
        if cp.get("ok"):
            bridge.hub.add_checkpoint(
                cp_id=cp["id"], room_id=rid, msg_seq=seq, label=label, sender=target,
                cwd=cp.get("repoRoot") or cwd, workspace_cwd=cp["workspaceCwd"],
                git_ref=cp["gitRef"], commit_sha=cp["commitSha"], head_sha=cp.get("headSha") or "",
                branch=cp.get("branch") or "", summary=cp.get("summary") or "",
                created_at_ms=cp.get("createdAtMs"),
            )
            return
        if cp.get("isGitRepo") is False:
            return
        warning = cp.get("error") or "快照不可用"
    except Exception as exc:
        warning = str(exc)
    bridge.hub.add_message(rid, "system", "时光机", "relay_notice", "未创建快照",
                           f"本轮无法通过时光机还原文件。{warning[:360]}", meta="checkpoint_failed")


def _native_swarm(room: dict[str, Any], args: dict[str, Any], standalone: bool) -> dict[str, Any]:
    goal = str(args.get("goal") or args.get("brief") or "").strip()
    if not goal:
        raise ValueError("请填写原生蜂群目标。")
    slices = [str(x).strip() for x in (args.get("tasks") or []) if str(x).strip()]
    count = len(slices) or int(args.get("n") or 1)
    if not 1 <= count <= SWARM_MAX_WORKERS:
        raise ValueError("建议人数超出范围。")
    parts = [goal, "派单者、规划员和执行员均不参加本任务验收，请另设独立验收员。"]
    if args.get("n") or slices:
        parts.append(f"建议 {count} 名执行员，请拆分互不冲突的职责并安排独立验收。")
    parts.extend(f"{i}. {task}" for i, task in enumerate(slices, 1))
    if args.get("acceptanceCriteria"):
        parts.append("验收标准：" + str(args["acceptanceCriteria"]))
    prompt = "/swarm " + " ".join(" ".join(p.split()) for p in parts)
    # Native /swarm is explicitly selected. Embedded panels have an IDE host but no local PTY.
    if not standalone:
        return {"ok": True, "phase": "prepared", "deliverViaIdeHost": True, "idePrompt": prompt,
                "ideConversationId": room.get("agIdeConversationId") or ""}
    if not shutil.which("agy"):
        raise ValueError("未找到 Antigravity CLI，请先安装 agy 或使用 IDE 模式。")
    # Only prepare a readable PowerShell command. Never send the model's text to the shell.
    if any(ord(c) < 32 or ord(c) == 127 for c in prompt):
        raise ValueError("目标含有终端控制字符。")
    prompt = re.sub("[‘’‚‛]", "'", prompt).replace("'", "''")
    return {"ok": True, "phase": "prepared", "terminalCommand": "agy --prompt-interactive '" + prompt + "'"}


def _review_command(bridge: AppServerBridge, rid: str, action: str, args: dict[str, Any]) -> dict[str, Any]:
    from git_review import review_git, publish_git
    room = bridge.hub.get_room(rid)
    if not room or not room.get("cwd"):
        raise ValueError("请先绑定频道工作区。")
    cwd = room["cwd"]
    if action == "selective_restore":
        _require_panel(args)
        from selective_restore import selective_restore
        return selective_restore(bridge.hub, rid, args)
    if action == "git_forge":
        _require_panel(args)
        from forge import forge_command
        return forge_command(cwd, room_id=rid, args=args)
    if action == "git_publish":
        _require_panel(args)
        return publish_git(cwd, operation=str(args.get("operation") or ""),
                           remote=str(args.get("remote") or "origin"), base=str(args.get("base") or ""),
                           title=str(args.get("title") or ""), body=str(args.get("body") or ""),
                           confirm_head=str(args.get("confirmHead") or ""), room_id=rid,
                           pr_number=args.get("prNumber",0))
    source = str(args.get("source") or "workspace")
    ref, end_ref = str(args.get("ref") or ""), ""
    if source == "checkpoint":
        def checked(key: str):
            cp = bridge.hub.get_checkpoint(str(args.get(key) or ""), rid)
            if not cp or checkpoint_binding_error(room, cp) or not cp.get("commitSha"):
                raise ValueError("所选快照与频道、仓库或分支不匹配。")
            return cp
        start = checked("checkpointId")
        ref = start["commitSha"]
        if args.get("endCheckpointId"):
            end = checked("endCheckpointId")
            if end["createdAtMs"] < start["createdAtMs"]:
                raise ValueError("结束快照早于起始快照。")
            end_ref = end["commitSha"]
    return review_git(cwd, source=source, ref=ref, end_ref=end_ref, path=str(args.get("path") or ""))


def _merge_notice(hub: HubStore, rid: str, plan: dict[str, Any], result: dict[str, Any], approval: str = "") -> None:
    """A local system receipt is visible to both clients and never wakes a member."""
    phase = result.get("phase") or ("merged" if result.get("ok") else "stopped")
    completed = result.get("completed") or []
    branch = str(result.get("targetBranch") or plan.get("targetBranch") or "")
    head = str(result.get("targetHead") or (completed[-1]["targetHead"] if completed else ""))
    names = [s["name"] for s in plan["entries"]]
    if phase == "merged":
        title = f"本地合入完成 · {len(names)} 席 · {result['mergedCommits']} 笔提交"
        detail = " · ".join(x for x in (branch, head[:8]) if x)
    elif phase == "rejected":
        title = f"已拒绝合入 · {len(names)} 席"
        detail = f"{branch} · 本次申请未执行"
    else:
        title = f"合入已停止 · 确认完成 {len(completed)}/{len(names)} 席"
        detail = str(result.get("error") or "请核对工作区状态。")[:500]
    text = detail + "\n" + " → ".join(names) + (f" · 申请 {approval[:8]}" if approval else "")
    try:
        hub.add_message(rid, "desktop", "协同台", "relay_notice", title, text, meta="swarm_merge:" + phase)
    except Exception as exc:
        # A logging fault must never turn a successful Git operation into a retry.
        log_err(f"Failed to record merge result for {rid}: {exc}")
        result["noticeWarning"] = "未能保存合入回执，请先核对频道历史。"


def dispatch_tool(
    bridge: AppServerBridge, name: str, args: dict[str, Any], *, request_meta: dict[str, Any] | None = None,
) -> Any:
    action = str(args.get("action") or "").strip().lower()
    if name == "collab_set_pipeline" and (action in ("checkpoint_rollback", "delete_room") or (action=="selective_restore" and args.get("operation")=="apply")):
        rid = str(args.get("roomId") or DEFAULT_ROOM_ID)
        try:
            with bridge.hub.room_maintenance(rid):
                live = getattr(bridge, "get_rooms_live_status", None)
                if live and live(force=True).get(rid, {}).get("running"):
                    raise ValueError("有执行端正在工作，请等其结束或停止后重试。")
                if hasattr(bridge, "swarm") and bridge.swarm.active_members(rid):
                    raise ValueError("仍有运行中的蜂群成员，请停止后再试。")
                if action == "delete_room":
                    room = bridge.hub.get_room(rid) or {}
                    if rid == DEFAULT_ROOM_ID:
                        raise ValueError("默认频道不可删除。")
                    if room.get("worktreeBranch") or any(m["workspaceBranch"] and m["workspacePath"]
                            for m in bridge.hub.list_swarm_members(rid, ensure=False, include_killed=False)):
                        raise ValueError("频道仍绑定独立工作树，请先检查改动并清理工作树。")
                result = _dispatch_tool(bridge, name, args, request_meta=request_meta)
                getattr(bridge, "_swarm_status_cache", {}).pop(rid, None)
                return result
        except (RuntimeError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}
    result = _dispatch_tool(bridge, name, args, request_meta=request_meta)
    if (name == "collab_set_pipeline" and action in ("save_swarm_blueprint", "reset_swarm_blueprint", "apply_swarm_preset")
            or name == "hub_swarm" and action == "blueprint"):
        cache = getattr(bridge, "_swarm_status_cache", {})
        if args.get("saveAsGlobal"):
            cache.clear()
        else:
            cache.pop(str(args.get("roomId") or DEFAULT_ROOM_ID), None)
    return result


def _dispatch_tool(
    bridge: AppServerBridge,
    name: str,
    args: dict[str, Any],
    *,
    request_meta: dict[str, Any] | None = None,
) -> Any:
    _check_service_tier(args)

    if name == "codex_open_monitor":
        return _build_fast_boot_payload(
            bridge,
            thread_id=args.get("threadId"),
            room_id=args.get("roomId"),
            ide_conv_id=args.get("ideConversationId"),
            request_meta=request_meta,
        )

    if name == "codex_ui_snapshot":
        return _build_snapshot(
            bridge,
            thread_id=args.get("threadId"),
            room_id=args.get("roomId"),
            ide_conv_id=args.get("ideConversationId"),
            request_meta=request_meta,
            cursor=int(args.get("cursor", 0)),
            turn_limit=int(args.get("turnLimit", 8)),
            max_items=200,
        )

    if name == "codex_read_local_image":
        return read_local_image_data_url(
            str(args.get("path") or ""),
            max_width=int(args.get("maxWidth", 1600)),
        )

    if name == "codex_read_local_file":
        return read_local_text_file(
            str(args.get("path") or ""),
            max_bytes=int(args.get("maxBytes", 240_000)),
            start_line=int(args["startLine"]) if args.get("startLine") is not None else None,
            end_line=int(args["endLine"]) if args.get("endLine") is not None else None,
            max_lines=int(args["maxLines"]) if args.get("maxLines") is not None else None,
        )

    if name == "codex_open_local_path":
        return open_local_path_os(str(args.get("path") or ""))

    if name == "codex_thread_history":
        thread_id = args["threadId"]
        meta = _resolve_thread_meta(bridge, thread_id)
        items = _fetch_history_items(
            bridge,
            thread_id,
            limit=int(args.get("limit", DEFAULT_THREAD_HISTORY_LIMIT)),
            max_items=200,
            thread_meta=meta,
        )
        return {
            "threadId": thread_id,
            "threadMeta": meta,
            "threadPermissions": bridge.get_thread_permissions(thread_id),
            "historyItems": items,
        }

    if name == "codex_thread_list":
        return bridge.list_codex_threads(
            int(args.get("limit", 25)), str(args.get("sortKey") or "updated_at"), str(args.get("cursor") or ""),
        )

    if name == "codex_thread_start":
        params = {
            k: args[k]
            for k in ("cwd", "model", "approvalPolicy", "sandbox", "developerInstructions", "ephemeral")
            if k in args and args[k] is not None
        }
        res = bridge.request("thread/start", params)
        if isinstance(res, dict) and isinstance(res.get("thread"), dict):
            bridge.record_started_thread(res["thread"], str(params.get("cwd") or ""))
            bridge.note_thread_activity(res["thread"].get("id"))
        return res

    if name == "codex_thread_resume":
        params = {
            k: args[k]
            for k in ("threadId", "cwd", "approvalPolicy", "sandbox")
            if k in args and args[k] is not None
        }
        res = bridge.request("thread/resume", params)
        bridge.note_thread_activity(args.get("threadId"))
        if isinstance(res, dict) and isinstance(res.get("thread"), dict):
            thread_obj = res["thread"]
            turns = thread_obj.get("turns") or []
            recent_turns = turns[-5:]
            with bridge._event_cond:
                live_tids = {turn for _, turn in bridge._active_turns.values()}
            t_usage_map = bridge.telemetry.get_turns_usage(str(args.get("threadId") or ""), recent_turns, active_turn_ids=live_tids)
            res["historyItems"] = normalize_turn_items(
                recent_turns,
                thread_meta=thread_obj,
                turn_senders=bridge.get_turn_senders(),
                turns_usage=t_usage_map,
            )[-120:]
            # Avoid sending huge uncropped turns arrays back over MCP tool result.
            res["thread"] = {k: v for k, v in thread_obj.items() if k != "turns"}
            res["threadPermissions"] = bridge.get_thread_permissions(str(args.get("threadId") or ""))
        return res

    if name == "codex_send_turn":
        cursor = bridge.current_seq()
        thread_id = str(args["threadId"])
        sender = str(args.get("sender") or "antigravity")
        bound_room = _room_for_codex_thread(bridge.hub, thread_id, str(args.get("roomId") or "").strip())
        room = bound_room or bridge.hub.get_or_create_room(DEFAULT_ROOM_ID)
        owner = str(bound_room["id"]) if bound_room else ""
        prompt = str(args.get("text") or "").strip()
        valid_images = _collect_valid_local_images(args.get("images"))
        if not prompt and not valid_images:
            raise ValueError("prompt cannot be empty")
        if not prompt and valid_images:
            prompt = "请查看附带的图片。"
        kind = str(args.get("kind") or (
            default_task_kind(room, "codex", coordinator_turn=sender == "panel") if owner else "implement"
        )).strip().lower()
        if owner and room.get("codexEngine") == "cli":
            return dispatch_tool(bridge, "collab_assign_task", {
                **args, "roomId": owner, "target": "codex", "prompt": prompt, "kind": kind,
            })
        if owner:
            blocked = _role_block(room, "codex", kind)
            if blocked:
                return blocked
            if sender != "panel" and room["agOrchestrateMode"] == "confirm_before_dispatch":
                return _create_dispatch_gate(bridge, room, "codex", kind, prompt, valid_images)
        if owner and sender == "panel":
            if args.get("cwd") and _norm_cwd(args["cwd"]) != _norm_cwd(room.get("cwd")):
                return {"ok": False, "error": "发送目录与当前频道不符，请重新选择工作区。"}
            _before_user_turn(bridge, room, "codex", prompt)
        relay_round = bridge.hub.begin_relay_round(owner) if owner and sender == "panel" else room.get("relayRound")
        task_id = ""
        if owner and kind in ("plan", "review", "orchestrate"):
            task_id = bridge.hub.create_task(
                owner, "codex", kind, sender, prompt, context_files=valid_images, relay_round=relay_round,
            )["id"]
        input_items = _codex_inputs(args.get("text") or prompt, valid_images)
        params: dict[str, Any] = {
            "threadId": thread_id,
            "clientUserMessageId": f"{sender}:{uuid.uuid4().hex[:12]}",
            "input": input_items,
        }
        if args.get("cwd"):
            params["cwd"] = args["cwd"]
        eff_model = args.get("model") or room.get("codexModel")
        eff_effort = args.get("effort") or room.get("codexEffort")
        if eff_model:
            params["model"] = eff_model
        if eff_effort:
            params["effort"] = eff_effort
        if args.get("serviceTier") or room.get("codexServiceTier"):
            params["serviceTier"] = str(args.get("serviceTier") or room.get("codexServiceTier")).strip().lower()
        if room.get("codexApprovalPolicy"):
            params["approvalPolicy"] = room["codexApprovalPolicy"]
        sb_obj = _to_sandbox_policy_obj(room.get("codexSandbox"))
        if sb_obj is not None:
            params["sandboxPolicy"] = sb_obj
        _apply_codex_task_kind(params, kind)
        turn_result = bridge.start_codex_turn(params, owner, sender, task_id, relay_round=relay_round)
        turn_id = turn_result["turn"]["id"]
        wait_ms = int(args.get("wait_ms", 15000))
        if wait_ms <= 0:
            return {"turn": turn_result, "cursor": cursor}
        events_bundle = bridge.read_events(
            cursor=cursor,
            thread_id=thread_id,
            room_id=owner,
            wait_ms=wait_ms,
            wait_for_turn_end=True,
            target_turn_id=turn_id,
            conn_gen=turn_result.get("connGen"),
            aggregate_deltas=True,
        )
        return {"turn": turn_result, **events_bundle}

    if name == "codex_steer_turn":
        thread_id = args["threadId"]
        sender = str(args.get("sender") or "antigravity")
        bridge.note_thread_activity(thread_id)
        valid_images = _collect_valid_local_images(args.get("images"))
        steer_text = str(args.get("text") or "").strip() or ("请查看附带的图片。" if valid_images else "")
        steer_inputs: list[dict[str, Any]] = [{"type": "text", "text": steer_text, "text_elements": []}]
        for img_path in valid_images:
            steer_inputs.append({"type": "localImage", "path": img_path})
        params = {
            "threadId": thread_id,
            "expectedTurnId": args["expectedTurnId"],
            "clientUserMessageId": f"{sender}:{uuid.uuid4().hex[:12]}",
            "input": steer_inputs,
        }
        return bridge.request("turn/steer", params)

    if name == "codex_interrupt_turn":
        tid = str(args["threadId"])
        turn_id = str(args["turnId"])
        owner = bridge._codex_event_room(tid, turn_id)
        result = bridge.request("turn/interrupt", {"threadId": tid, "turnId": turn_id})
        if owner:
            bridge.hub.cancel_queued_wakes(owner)
        return result

    if name == "codex_read_events":
        tid = str(args.get("threadId") or "").strip()
        requested_room = str(args.get("roomId") or "").strip()
        if requested_room:
            if not tid:
                raise ValueError("A room-scoped Codex event request requires a thread")
            _room_for_codex_thread(bridge.hub, tid, requested_room)
        ev_res = bridge.read_events(
            cursor=int(args.get("cursor", 0)),
            thread_id=tid or None,
            room_id=requested_room or None,
            wait_ms=int(args.get("wait_ms", 0)),
            wait_for_turn_end=bool(args.get("wait_for_turn_end", False)),
            aggregate_deltas=bool(args.get("aggregate_deltas", True)),
            max_events=int(args.get("max_events", 200)),
        )
        tid_for_tele = tid or bridge.get_last_active_thread_id()
        if tid_for_tele:
            display_room = str(args.get("telemetryRoomId") or "").strip()
            room = bridge.hub.get_room(display_room) if display_room and not requested_room else None
            if not room or room.get("viewMode") != "bridge":
                room = _room_for_codex_thread(bridge.hub, tid_for_tele, requested_room)
            room = room or bridge.hub.get_or_create_room(DEFAULT_ROOM_ID)
            ev_res["telemetry"] = bridge.get_telemetry_summary(
                tid_for_tele, room["id"], tz_mode=str(room.get("timeZoneMode") or "utc8"), room=room,
            )
        return ev_res

    if name == "codex_respond_approval":
        req_id = args["requestId"]
        if "answers" in args and args["answers"] is not None:
            result_payload: dict[str, Any] = {"answers": args["answers"]}
        elif "decision" in args and args["decision"] is not None:
            result_payload = {"decision": args["decision"]}
        else:
            raise ValueError("Provide either `decision` or `answers`.")
        return bridge.respond_server_request(
            req_id, result_payload, room_id=str(args.get("roomId") or ""), thread_id=str(args.get("threadId") or ""),
            conn_gen=args.get("connGen"),
        )

    if name == "codex_tail_rollout":
        data = tail_rollout(
            thread_id=args.get("threadId"),
            from_line=args.get("from_line"),
            file_id=str(args.get("fileId") or ""),
            limit=int(args.get("limit", 30)),
        )
        rid = str(args.get("roomId") or "").strip()
        if rid:
            room = bridge.hub.get_room(rid)
            if room and room.get("viewMode") == "rollout":
                tid = str((data.get("sessionMeta") or {}).get("id") or args.get("threadId") or "").strip()
                if tid:
                    data["telemetry"] = bridge.get_telemetry_summary(
                        tid, rid, tz_mode=str(room.get("timeZoneMode") or "utc8"), room=room,
                    )
        return data

    if name == "collab_assign_task":
        room_id = str(args.get("roomId") or DEFAULT_ROOM_ID)
        target = str(args["target"]).strip().lower()
        prompt = str(args.get("prompt") or "").strip()
        valid_images = _collect_valid_local_images(args.get("images"))
        if not prompt and not valid_images:
            raise ValueError("prompt cannot be empty")
        if not prompt and valid_images:
            prompt = "请查看附带的图片。"
        cwd = args.get("cwd")
        sender = str(args.get("sender") or "antigravity")
        sender_name = "我" if sender == "panel" else "Antigravity"
        if target not in ("antigravity", "claude", "codex", "dot", "gemini"):
            raise ValueError(f"Invalid target: {target}")
        room = bridge.hub.get_or_create_room(room_id)
        kind = str(args.get("kind") or default_task_kind(
            room, target, coordinator_turn=sender == "panel",
        )).strip().lower()
        blocked = _role_block(room, target, kind)
        if blocked:
            return blocked
        context_files = [str(p) for p in args["contextFiles"]] if isinstance(args.get("contextFiles"), list) else []
        if target == "codex":
            valid_images = _collect_valid_local_images(valid_images + context_files)
        for img_p in valid_images:
            if img_p not in context_files:
                context_files.append(img_p)
        img_md_block = _format_images_markdown(valid_images) if valid_images else ""
        if sender != "panel" and target != "antigravity" and room["agOrchestrateMode"] == "confirm_before_dispatch":
            return _create_dispatch_gate(bridge, room, target, kind, prompt, context_files)
        relay_round = bridge.hub.begin_relay_round(room_id) if sender == "panel" else int(room["relayRound"])
        if cwd:
            room = bridge.hub.update_room(room_id, cwd=cwd)

        if sender == "panel":
            _before_user_turn(bridge, room, target, prompt)

        if target == "antigravity":
            ag_prompt = prompt
            if valid_images:
                img_lines = "\n".join(f"- {p}" for p in valid_images)
                ag_prompt = f"{prompt}\n\n[附带本地图片，请使用 read_file 查看]：\n{img_lines}"
            hub_ctx_prefix = _build_ag_room_context_prefix(bridge, room, prompt)
            ag_full_prompt = f"{hub_ctx_prefix}{ag_prompt}" if hub_ctx_prefix else ag_prompt
            if str(room.get("agEngine") or "ide_chat") != "agy_cli":
                return {
                    "ok": True,
                    "target": "antigravity",
                    "engine": "ide_chat",
                    "deliverViaIdeHost": True,
                    "ideConversationId": str(room.get("agIdeConversationId") or ""),
                    "idePrompt": ag_full_prompt,
                    "room": room,
                }
            task = bridge.hub.create_task(
                room_id=room_id,
                target="antigravity",
                kind=kind,
                sender=sender,
                prompt=ag_full_prompt,
                context_files=context_files,
                relay_round=relay_round,
            )
            ag_display = f"{prompt}\n{img_md_block}" if img_md_block else prompt
            bridge.hub.add_message(
                room_id,
                sender,
                sender_name,
                "user",
                sender_name,
                ag_display,
                meta=task["id"],
                task_id=task["id"],
            )
            cl_health = bridge.get_claude_health(room_id)
            try:
                ag_res = bridge.agy.send_prompt(
                    room_id=room_id, prompt=ag_full_prompt, task_id=task["id"],
                    claude_online=bool(cl_health.get("online")),
                )
            except Exception as exc:
                ag_res = {"ok": False, "error": str(exc)}
            if not ag_res.get("ok"):
                error = str(ag_res.get("error") or "Antigravity 启动失败")
                return {"ok": False, "target": target, "error": error, "task": bridge.hub.fail_task(task["id"], error)}
            wait_ms = int(args.get("wait_ms", 0))
            if wait_ms > 0:
                done = bridge.hub.wait_for_task(task["id"], timeout_sec=wait_ms / 1000.0, stop_event=bridge._handoff_stop)
                return {
                    "ok": bool(done and done.get("status") == "completed"),
                    "target": "antigravity",
                    "room": bridge.hub.get_or_create_room(room_id),
                    "task": done or task,
                    "ag": ag_res,
                }
            return {
                "ok": True,
                "target": "antigravity",
                "room": bridge.hub.get_or_create_room(room_id),
                "task": task,
                "ag": ag_res,
            }

        if target in ("dot", "gemini"):
            task = bridge.hub.create_task(
                room_id, target, kind, sender, prompt, context_files=context_files, relay_round=relay_round,
                status="running",
            )
            display = prompt if prompt.lower().startswith(f"@{target}") else f"@{target.capitalize()} {prompt}"
            bridge.hub.add_message(
                room_id, sender, sender_name, "user", sender_name,
                f"{display}\n{img_md_block}" if img_md_block else display, meta=task["id"], task_id=task["id"],
            )
            sent = _send_cloud_task(bridge, task)
            wait_ms = int(args.get("wait_ms", 0))
            done = None
            if sent["ok"] and wait_ms > 0:
                done = bridge.hub.wait_for_task(task["id"], timeout_sec=wait_ms / 1000.0, stop_event=bridge._handoff_stop)
            return {
                "ok": sent["ok"] and (wait_ms <= 0 or bool(done and done.get("status") == "completed")),
                "target": target, "room": bridge.hub.get_or_create_room(room_id),
                "task": done or bridge.hub.get_task(task["id"]) or task, target: sent, "error": sent.get("error"),
            }

        prefix = "@Claude " if target == "claude" else "@Codex "
        display_base = prompt if prompt.lower().startswith(("@claude", "@codex")) else f"{prefix}{prompt}"
        display_text = f"{display_base}\n{img_md_block}" if img_md_block else display_base

        if target == "claude":
            cl_engine = str(room.get("claudeEngine") or "desktop")
            claude_prompt = prompt
            if valid_images:
                img_lines = "\n".join(f"- {p}" for p in valid_images)
                claude_prompt = f"{prompt}\n\n[附带本地图片，请直接调用 Read 工具查看内容]：\n{img_lines}"
            task = bridge.hub.create_task(
                room_id=room_id,
                target="claude",
                kind=kind,
                sender=sender,
                prompt=claude_prompt,
                context_files=context_files,
                relay_round=relay_round,
            )
            bridge.hub.add_message(
                room_id,
                sender,
                sender_name,
                "user",
                sender_name,
                display_text,
                meta=task["id"],
                task_id=task["id"],
            )
            if cl_engine == "cli":
                cli_res = bridge.claude_cli.send_prompt(
                    room_id=room_id,
                    prompt=claude_prompt,
                    task_id=task["id"],
                    kind=kind,
                )
                return {
                    "ok": bool(cli_res.get("ok")),
                    "target": "claude",
                    "engine": "cli",
                    "room": room,
                    "task": task,
                    "claudeCli": cli_res,
                }
            standby = bridge.hub.is_claude_standing_by(room_id)
            should_wake = bool(args["wakeClaude"]) if "wakeClaude" in args else (room.get("wakeMode") != "manual")
            wake_res: dict[str, Any] = {"woke": False, "reason": "claude_in_standby_loop" if standby else "manual_wake_mode"}
            if not standby and should_wake:
                act_txt = "执行并验证后调用 claude_submit_plan(requestCodexHandoff=false) 提交执行汇报" if kind == "implement" else "分析后调用 claude_submit_plan 提交方案"
                trigger = (
                    f"请立即调用 collab-hub 的 claude_get_pending_task（roomId=\"{room_id}\"）"
                    f"读取任务 {task['id']}，{act_txt}。"
                )
                wake_res = wake_claude_desktop(trigger)
            return {
                "ok": True,
                "target": "claude",
                "engine": "desktop",
                "room": room,
                "task": task,
                "claudeStandingBy": standby,
                "wakeup": wake_res,
            }

        if target == "codex":
            prompt = _codex_context(prompt, context_files, valid_images)
            cx_engine = str(room.get("codexEngine") or "app_server")
            if cx_engine == "cli":
                task = bridge.hub.create_task(
                    room_id=room_id,
                    target="codex",
                    kind=kind,
                    sender=sender,
                    prompt=prompt,
                    context_files=context_files,
                    relay_round=relay_round,
                )
                bridge.hub.add_message(
                    room_id,
                    sender,
                    sender_name,
                    "user",
                    sender_name,
                    display_text,
                    meta=task["id"],
                    task_id=task["id"],
                )
                cli_res = bridge.codex_cli.send_prompt(
                    room_id=room_id,
                    prompt=prompt,
                    task_id=task["id"],
                    kind=kind,
                    cwd=cwd or str(room.get("cwd") or DEFAULT_CWD),
                    model=args.get("model") or room.get("codexModel"),
                    effort=args.get("effort") or room.get("codexEffort"),
                    service_tier=args.get("serviceTier") or room.get("codexServiceTier"),
                    sandbox=room.get("codexSandbox"),
                    approval=room.get("codexApprovalPolicy"),
                    images=valid_images,
                )
                if not cli_res.get("ok"):
                    task = bridge.hub.fail_task(task["id"], str(cli_res.get("error") or "Codex CLI 派发失败")) or task
                return {
                    "ok": bool(cli_res.get("ok")),
                    "error": cli_res.get("error"),
                    "target": "codex",
                    "engine": "cli",
                    "room": bridge.hub.get_or_create_room(room_id),
                    "task": task,
                    "codexCli": cli_res,
                }
            room, tid = bridge.ensure_room_codex_thread(room_id, cwd=cwd or room.get("cwd"))
            if not tid:
                raise RuntimeError("Could not start or resume Codex thread for room")
            task = bridge.hub.create_task(
                room_id=room_id,
                target="codex",
                kind=kind,
                sender=sender,
                prompt=prompt,
                context_files=context_files,
                relay_round=relay_round,
            )
            bridge.hub.add_message(
                room_id,
                sender,
                sender_name,
                "user",
                sender_name,
                display_text,
                meta=task["id"],
                task_id=task["id"],
            )
            cursor = bridge.current_seq()
            codex_inputs = _codex_inputs(prompt, valid_images)
            turn_params: dict[str, Any] = {
                "threadId": tid,
                "clientUserMessageId": f"{sender}:hub_{task['id']}",
                "input": codex_inputs,
            }
            eff_model = args.get("model") or room.get("codexModel")
            eff_effort = args.get("effort") or room.get("codexEffort")
            eff_tier = str(args.get("serviceTier") or room.get("codexServiceTier") or "").strip().lower()
            if eff_model:
                turn_params["model"] = eff_model
            if eff_effort:
                turn_params["effort"] = eff_effort
            if eff_tier in ("default", "flex", "fast", "priority"):
                turn_params["serviceTier"] = eff_tier
            if room.get("codexApprovalPolicy"):
                turn_params["approvalPolicy"] = room["codexApprovalPolicy"]
            sandbox = _to_sandbox_policy_obj(room.get("codexSandbox"))
            if sandbox is not None:
                turn_params["sandboxPolicy"] = sandbox
            _apply_codex_task_kind(turn_params, kind)
            try:
                turn_result = bridge.start_codex_turn(turn_params, room_id, sender, task["id"])
            except Exception as exc:
                bridge.hub.fail_task(task["id"], str(exc))
                raise
            turn_id = turn_result["turn"]["id"]
            wait_ms = int(args.get("wait_ms", 0))
            if wait_ms > 0:
                ev_bundle = bridge.read_events(
                    cursor=cursor,
                    thread_id=tid,
                    room_id=room_id,
                    wait_ms=wait_ms,
                    wait_for_turn_end=True,
                    target_turn_id=turn_id,
                    conn_gen=turn_result.get("connGen"),
                    aggregate_deltas=True,
                )
                return {"ok": True, "target": "codex", "room": room, "task": task, "turn": turn_result, **ev_bundle}
            return {"ok": True, "target": "codex", "room": room, "task": task, "turn": turn_result, "cursor": cursor}

        raise ValueError(f"Unsupported target: {target!r}")

    if name == "director_get_team_state":
        resolution, all_rooms = _resolve_room_context(
            bridge, room_id=args.get("roomId"), ide_conv_id=args.get("ideConversationId"), request_meta=request_meta,
        )
        if resolution.get("ok") is False:
            return resolution
        room_id = str(resolution["resolvedRoomId"])
        msg_limit = max(1, min(int(args.get("msgLimit", 20)), 60))
        room = bridge.hub.get_or_create_room(room_id)
        roles = _team_roles(room)
        rooms_brief = [
            {
                "id": r.get("id"),
                "name": r.get("name"),
                "viewMode": r.get("viewMode"),
                "agIdeConversationId": r.get("agIdeConversationId") or "",
                "defaultTarget": r.get("defaultTarget") or "antigravity",
                "pipelineMode": r.get("pipelineMode") or "free",
                "agExecutor": r.get("agExecutor") or "codex",
                **_team_roles(r),
                "codexModel": r.get("codexModel") or "",
                "claudeModel": r.get("claudeModel") or "",
                "tabOpen": bool(r.get("tabOpen")),
            }
            for r in all_rooms
        ]
        raw_recent = bridge.hub.read_messages(room_id, after_seq=0, limit=max(msg_limit * 5, 120))
        clean_recent = [
            m for m in raw_recent
            if str(m.get("kind") or "") in ("user", "assistant", "plan", "relay_notice", "approval_gate", "error")
        ][-msg_limit:]
        return {
            "ok": True,
            **resolution,
            **roles,
            "room": room,
            "rooms": rooms_brief,
            "health": {
                "antigravity": bridge.get_effective_ag_health(room_id),
                "claude": bridge.get_claude_health(room_id),
                "codex": bridge.get_codex_health(),
                "dot": bridge.dot.get_health(room_id),
                "gemini": bridge.gemini_web.get_health(room_id),
                "remoteMcp": bridge.remote_mcp.get_status(force=False),
            },
            "recentTasks": bridge.hub.list_recent_tasks(room_id, limit=12),
            "recentMessages": clean_recent,
            "swarmBlueprint": bridge.hub.resolve_room_swarm_blueprint(room_id),
        }

    if name == "director_dispatch_task":
        resolution, _ = _resolve_room_context(
            bridge, room_id=args.get("roomId"), ide_conv_id=args.get("ideConversationId"), request_meta=request_meta,
        )
        if resolution.get("ok") is False:
            return resolution
        result = _dispatch_director_task(bridge, resolution["resolvedRoomId"], args)
        return {**resolution, **result}

    if name == "collab_approve_dispatch":
        task_id = str(args["taskId"])
        extra_note = str(args.get("extraNote") or "")
        updated = bridge.hub.approve_director_dispatch(
            task_id, extra_note=extra_note, room_id=str(args.get("roomId") or ""),
        )
        if updated.get("error"):
            return {"ok": False, "error": updated["error"], "task": updated}
        wake_res: dict[str, Any] = {"woke": False, "reason": "codex_queued"}
        if not updated.get("approvalApplied"):
            if updated.get("status") in ("failed", "cancelled") or updated.get("handoffStatus") not in (
                "completed", "queued_for_codex", "queued_for_antigravity", "dispatched_to_" + updated["target"],
            ):
                return {"ok": False, "error": updated.get("resultText") or "该审批已失效。", "task": updated}
            return {"ok": True, "task": updated, "alreadyProcessed": True}
        target = updated["target"]
        if target in ("dot", "gemini"):
            sent = _send_cloud_task(bridge, updated)
            return {"ok": sent["ok"], "target": target, "task": bridge.hub.get_task(task_id),
                    "wakeup": {"woke": sent["ok"], target: sent}, "error": sent.get("error")}
        if target == "antigravity":
            rid = updated["roomId"]
            if updated.get("status") == "awaiting_ide_host":
                return {"ok": True, "target": target, "task": updated, "wakeup": {"reason": "queued_for_ide"}}
            try:
                ag_res = bridge.agy.send_prompt(
                    room_id=rid, prompt=updated["prompt"], task_id=task_id,
                    claude_online=bool(bridge.get_claude_health(rid).get("online")),
                )
                if not ag_res.get("ok"):
                    raise RuntimeError(ag_res.get("error") or "Antigravity 启动失败")
            except Exception as exc:
                return {"ok": False, "error": str(exc), "task": bridge.hub.fail_task(task_id, str(exc))}
            return {"ok": True, "target": target, "task": updated, "wakeup": ag_res}
        if target == "claude":
            rid = str(updated.get("roomId") or DEFAULT_ROOM_ID)
            room = bridge.hub.get_or_create_room(rid)
            if str(room.get("claudeEngine") or "desktop") == "cli":
                try:
                    cli_res = bridge.claude_cli.send_prompt(
                        room_id=rid,
                        prompt=str(updated.get("prompt") or ""),
                        task_id=str(updated["id"]),
                        kind=str(updated.get("kind") or "implement"),
                    )
                except Exception as exc:
                    cli_res = {"ok": False, "error": str(exc)}
                if not cli_res.get("ok"):
                    error = str(cli_res.get("error") or "Claude CLI 启动失败")
                    return {"ok": False, "error": error, "task": bridge.hub.fail_task(task_id, error)}
                wake_res = {"woke": True, "reason": "claude_cli_started", "claudeCli": cli_res}
            else:
                standby = bridge.hub.is_claude_standing_by(rid)
                if not standby and room.get("wakeMode") != "manual":
                    act_txt = "直接执行并验证后调用 claude_submit_plan(requestCodexHandoff=false) 提交执行汇报" if str(room.get("claudePermMode") or "") == "full_access" else "分析后调用 claude_submit_plan 提交方案"
                    trigger = (
                        f"请立即调用 collab-hub 的 claude_get_pending_task（roomId=\"{rid}\"）"
                        f"读取已确认任务 {updated['id']}，{act_txt}。"
                    )
                    wake_res = wake_claude_desktop(trigger)
                else:
                    wake_res = {"woke": False, "reason": "claude_in_standby_loop" if standby else "manual_wake_mode"}
        return {"ok": True, "task": updated, "wakeup": wake_res}

    if name == "collab_approve_handoff":
        updated = bridge.hub.approve_codex_handoff(
            str(args["taskId"]), extra_note=str(args.get("extraNote") or ""), room_id=str(args.get("roomId") or ""),
        )
        return {"ok": bool(updated["approvalApplied"]), "task": updated}

    if name == "collab_set_pipeline":
        room_id = str(args.get("roomId") or DEFAULT_ROOM_ID)
        action = str(args.get("action") or "update").strip().lower()

        if "commitPolicy" in args:
            _require_panel(args)
            if action != "update" or not args.get("roomId") or set(args) - {"action", "roomId", "uiIntent", "commitPolicy"}:
                raise ValueError("请单独为当前频道设置本地提交方式。")
            from turn_control import set_commit_policy
            result = set_commit_policy(bridge.hub, room_id, args["commitPolicy"])
            bridge._swarm_status_cache.pop(room_id, None)
            return result

        if "dispatchPolicy" in args:
            _require_panel(args)
            if action != "update" or not args.get("roomId") or set(args) - {"action", "roomId", "uiIntent", "dispatchPolicy"}:
                raise ValueError("请单独为当前频道设置派单审批方式。")
            from turn_control import set_policy
            result = set_policy(bridge.hub, room_id, args["dispatchPolicy"])
            bridge._swarm_status_cache.pop(room_id, None)
            return {**result, "room": bridge.hub.get_room(room_id)}

        if action in ("terminal", "workspace_editor"):
            raise PermissionError("此操作仅限本机独立窗口。")
        if action == "focus_claude":
            res_action = focus_claude_desktop()
            bridge._claude_probe_cache = (0.0, {})
            return {
                "ok": bool(res_action.get("ok")),
                "claudeAction": res_action,
                "health": {
                    "claude": bridge.get_claude_health(room_id),
                    "codex": bridge.get_codex_health(),
                },
            }

        if action == "new_claude_chat":
            room_cur = bridge.hub.get_or_create_room(room_id)
            if str(room_cur.get("claudeEngine") or "desktop") == "cli":
                res_cli = bridge.claude_cli.reset_room_session(room_id)
                return {
                    "ok": True,
                    "room": res_cli.get("room"),
                    "rooms": bridge.hub.list_rooms(),
                    "claudeAction": {"ok": True, "hint": "已开启新的 Claude Code CLI 会话"},
                    "health": {
                        "claude": bridge.get_claude_health(room_id),
                        "codex": bridge.get_codex_health(),
                    },
                }
            res_action = new_claude_chat(restore_focus=True)
            bridge._claude_probe_cache = (0.0, {})
            return {
                "ok": bool(res_action.get("ok")),
                "claudeAction": res_action,
                "health": {
                    "claude": bridge.get_claude_health(room_id),
                    "codex": bridge.get_codex_health(),
                },
            }

        if action == "new_claude_cli_session":
            res_cli = bridge.claude_cli.reset_room_session(room_id)
            return {
                "ok": True,
                "room": res_cli.get("room"),
                "rooms": bridge.hub.list_rooms(),
                "health": {
                    "claude": bridge.get_claude_health(room_id),
                    "codex": bridge.get_codex_health(),
                },
            }

        if action == "interrupt_claude":
            room = bridge.hub.get_or_create_room(room_id)
            if room.get("claudeEngine") == "cli":
                res_int = bridge.claude_cli.interrupt(room_id, cancel_pending=True)
                cancelled_tasks = res_int["cancelledPending"] + int(res_int["interrupted"])
            else:
                res_int = bridge.claude_cli.interrupt(room_id)
                cancelled_tasks = bridge.hub.cancel_pending_claude_tasks(room_id)
            cancelled_wakes = bridge.hub.cancel_queued_wakes(room_id)
            return {
                "ok": True,
                "claudeInterrupt": res_int,
                "cancelledTasks": cancelled_tasks,
                "cancelledWakes": cancelled_wakes,
                "health": {
                    "claude": bridge.get_claude_health(room_id),
                    "codex": bridge.get_codex_health(),
                },
            }

        if action == "new_ag_session":
            res_ag = bridge.agy.reset_room_session(room_id)
            return {
                "ok": True,
                "room": res_ag.get("room") or bridge.hub.get_or_create_room(room_id),
                "rooms": bridge.hub.list_rooms(),
                "agSessions": bridge.hub.list_ag_sessions(limit=25),
                "health": {
                    "antigravity": bridge.agy.get_health(room_id),
                    "claude": bridge.get_claude_health(room_id),
                    "codex": bridge.get_codex_health(),
                },
            }

        if action == "interrupt_ag":
            res_int = bridge.agy.interrupt(room_id)
            cancelled_wakes = bridge.hub.cancel_queued_wakes(room_id)
            return {
                "ok": True,
                "agInterrupt": res_int,
                "cancelledWakes": cancelled_wakes,
                "health": {
                    "antigravity": bridge.agy.get_health(room_id),
                    "claude": bridge.get_claude_health(room_id),
                    "codex": bridge.get_codex_health(),
                },
            }

        if action == "resume_relay":
            wid = str(args.get("wakeId") or "").strip()
            if not wid:
                raise ValueError("wakeId is required for resume_relay")
            res_wake = bridge.hub.resume_paused_wake(wid)
            return {
                "ok": True,
                "resumed": res_wake,
                "room": bridge.hub.get_or_create_room(res_wake["roomId"]),
                "rooms": bridge.hub.list_rooms(),
            }

        if action == "ack_ide_wake":
            wid = str(args.get("wakeId") or "").strip()
            if not wid:
                raise ValueError("wakeId is required for ack_ide_wake")
            if "targetIdeConversationId" not in args:
                raise ValueError("targetIdeConversationId is required for ack_ide_wake")
            status = str(args.get("wakeStatus") or "claimed")
            cid = str(args.get("targetIdeConversationId") or "")
            if status == "claimed":
                # Reconcile manual delivery or a lost final acknowledgement before retrying.
                fresh_ids = {wake["id"] for wake in _get_fresh_pending_ide_wakes(bridge)}
                if wid not in fresh_ids:
                    return {"ok": True, "ack": {"claimed": False, "wakeId": wid}}
            ack_res = bridge.hub.ack_ide_wake(
                wid, room_id, cid, new_status=status, claim_token=str(args.get("wakeClaimToken") or ""),
            )
            return {"ok": True, "ack": ack_res}

        if action == "set_ui_prefs":
            prefs = bridge.hub.set_ui_prefs(
                persona_style=str(args["personaStyle"]) if "personaStyle" in args else None,
                persona_watermark=bool(args["personaWatermark"]) if "personaWatermark" in args else None,
                layout_mode=str(args["layoutMode"]) if "layoutMode" in args else None,
                plan_expiry=args["planExpiry"] if isinstance(args.get("planExpiry"), dict) else None,
            )
            return {"ok": True, "uiPrefs": prefs}

        if action == "save_image":
            return save_uploaded_image(
                str(args.get("imageDataUrl") or ""),
                base_dir=bridge.hub.db_path.parent,
                file_name=str(args.get("fileName") or ""),
                room_id=room_id,
            )

        if action == "detect_ide_delivery":
            sent_text = str(args.get("sentText") or "").strip()
            since_ms = int(args.get("sinceMs") or 0)
            det = bridge.ide.detect_recent_user_input(
                sent_text, since_ms=since_ms, wait_sec=2.8,
                target_ide_cid=str(args.get("targetIdeConversationId") or "").strip(),
                wake_id=str(args.get("wakeId") or "").strip(),
            )
            return {
                "ok": True,
                **det,
            }

        if action == "refresh_ide_conversations":
            return {
                "ok": True,
                "ideConversations": bridge.ide.list_conversations(limit=30, force=True),
                "health": {
                    "antigravity": bridge.get_effective_ag_health(room_id),
                    "claude": bridge.get_claude_health(room_id),
                    "codex": bridge.get_codex_health(),
                },
            }

        if action == "new_ide_conversation":
            title = str(args.get("roomName") or "").strip()
            try:
                created = bridge.ide.create_conversation(title=title, model="pro")
            except RuntimeError as exc:
                return {
                    "ok": False,
                    "needsIdeManualNew": True,
                    "error": str(exc),
                    "ideConversations": bridge.ide.list_conversations(limit=30, force=True),
                    "health": {
                        "antigravity": bridge.get_effective_ag_health(room_id),
                        "claude": bridge.get_claude_health(room_id),
                        "codex": bridge.get_codex_health(),
                    },
                }
            new_cid = str(created.get("conversationId") or "").strip()
            updated = bridge.hub.update_room(
                room_id,
                agEngine="ide_chat",
                agIdeConversationId=new_cid,
            )
            return {
                "ok": True,
                "room": updated,
                "rooms": bridge.hub.list_rooms(),
                "ideConversations": bridge.ide.list_conversations(limit=25, force=True),
                "health": {
                    "antigravity": bridge.get_effective_ag_health(room_id),
                    "claude": bridge.get_claude_health(room_id),
                    "codex": bridge.get_codex_health(),
                },
            }

        if action == "open_ide_conv_as_room":
            cid = str(args.get("ideConversationId") or "").strip()
            if not cid:
                raise ValueError("ideConversationId is required for open_ide_conv_as_room")
            existing = bridge.hub.find_room_by_ide_conversation(cid)
            if existing is not None:
                rooms_list = bridge.hub.set_room_tab_open(existing["id"], True)
                room_obj = bridge.hub.get_or_create_room(existing["id"])
            else:
                st = bridge.ide.get_conversation_status(cid)
                r_name = str(args.get("roomName") or st.get("title") or f"IDE {cid[:8]}").strip()[:32]
                room_obj = bridge.hub.create_room(
                    name=r_name,
                    base_room_id=room_id,
                    codex_thread_id="",
                    ag_conversation_id="",
                    ag_engine="ide_chat",
                    ag_ide_conversation_id=cid,
                )
                rooms_list = bridge.hub.list_rooms()
            return {
                "ok": True,
                "room": room_obj,
                "rooms": rooms_list,
                "ideConversations": bridge.ide.list_conversations(limit=25),
                "roomStatuses": bridge.get_rooms_live_status(),
                "health": {
                    "antigravity": bridge.get_effective_ag_health(room_obj["id"]),
                    "claude": bridge.get_claude_health(room_obj["id"]),
                    "codex": bridge.get_codex_health(),
                },
            }

        if action == "create_room":
            base = bridge.hub.get_or_create_room(room_id)
            eff_cwd = str(args.get("cwd") or base.get("cwd") or DEFAULT_CWD)
            view_mode = str(args.get("viewMode") or base.get("viewMode") or "collab")
            new_tid = "" if view_mode == "claude" else str(base.get("codexThreadId") or "")
            new_ag_cid = "" if bool(args.get("newAgSession", True)) else str(base.get("agConversationId") or "")
            if bool(args.get("newCodexThread", view_mode != "claude")):
                new_tid = ""
                cfg_def = read_codex_config_defaults()
                start_params: dict[str, Any] = {
                    "cwd": eff_cwd,
                    "approvalPolicy": base.get("codexApprovalPolicy") or cfg_def.get("approvalPolicy") or "on-request",
                    "sandbox": base.get("codexSandbox") or cfg_def.get("sandbox") or "workspace-write",
                }
                if base.get("codexModel"):
                    start_params["model"] = base["codexModel"]
                started = bridge.request("thread/start", start_params)
                if isinstance(started, dict) and isinstance(started.get("thread"), dict):
                    bridge.record_started_thread(started["thread"], eff_cwd)
                    new_tid = str(started["thread"].get("id") or "")
                    if new_tid:
                        bridge.note_thread_activity(new_tid)
            new_room = bridge.hub.create_room(
                name=str(args.get("roomName") or ""),
                cwd=eff_cwd,
                base_room_id=room_id,
                codex_thread_id=new_tid,
                ag_conversation_id=new_ag_cid,
                view_mode=view_mode,
            )
            claude_res: dict[str, Any] = {"ok": False, "skipped": True}
            if bool(args.get("newClaudeChat", True)):
                claude_res = new_claude_chat(restore_focus=True)
                bridge._claude_probe_cache = (0.0, {})
            return {
                "ok": True,
                "room": new_room,
                "rooms": bridge.hub.list_rooms(),
                "agSessions": bridge.hub.list_ag_sessions(limit=25),
                "ideConversations": bridge.ide.list_conversations(limit=25),
                "claudeAction": claude_res,
                "health": {
                    "antigravity": bridge.get_effective_ag_health(new_room["id"]),
                    "claude": bridge.get_claude_health(new_room["id"]),
                    "codex": bridge.get_codex_health(),
                },
            }

        if action == "set_claude_model":
            updated = bridge.hub.update_room(
                room_id,
                claudeModel=args.get("claudeModel"),
                claudeEffort=args.get("claudeEffort"),
            )
            res_action = set_claude_model_state(
                model_name=str(args.get("claudeModel") or ""),
                effort_name=str(args.get("claudeEffort") or ""),
                restore_focus=True,
            )
            bridge._claude_model_cache = (0.0, {"model": "", "effort": ""})
            return {
                "ok": True,
                "room": updated,
                "rooms": bridge.hub.list_rooms(),
                "claudeAction": res_action,
                "health": {
                    "claude": bridge.get_claude_health(room_id),
                    "codex": bridge.get_codex_health(),
                },
            }

        if action == "set_codex_permissions":
            room = bridge.hub.get_or_create_room(room_id)
            tid = str(room.get("codexThreadId") or "").strip()
            requested_tid = str(args.get("threadId") or "").strip()
            if requested_tid and requested_tid != tid:
                raise ValueError("Codex thread does not belong to the requested room")
            approval = str(args.get("codexApprovalPolicy", room.get("codexApprovalPolicy")) or "").strip()
            sandbox = str(args.get("codexSandbox", room.get("codexSandbox")) or "").strip()
            if tid:
                with bridge._event_cond:
                    active_id = bridge._active_turn_id(tid)
                if active_id and bridge._codex_event_room(tid, active_id) != room_id:
                    raise ValueError("The active Codex turn belongs to another room")
                resume_params = {"threadId": tid}
                if approval:
                    resume_params["approvalPolicy"] = approval
                if sandbox:
                    resume_params["sandbox"] = sandbox
                try:
                    resumed = bridge.request("thread/resume", resume_params)
                    resumed_thread = resumed.get("thread") if isinstance(resumed, dict) else None
                    if not isinstance(resumed_thread, dict) or resumed_thread.get("id") != tid:
                        raise RuntimeError("Codex did not confirm the requested thread")
                except Exception as exc:
                    return {
                        "ok": False,
                        "warning": str(exc),
                        "room": room,
                        "rooms": bridge.hub.list_rooms(),
                        "threadPermissions": bridge.get_thread_permissions(tid, room),
                    }
            updated = bridge.hub.set_codex_room_permissions(room_id, tid, approval, sandbox)
            if tid and approval == "never":
                with bridge._event_cond:
                    to_auto = [
                        (req["requestId"], req["connGen"])
                        for req in bridge._pending_server_requests.values()
                        if req.get("threadId") == tid and req.get("roomId") == room_id
                        and req.get("method") in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval")
                    ]
                for rid_pending, gen in to_auto:
                    try:
                        bridge.respond_server_request(
                            rid_pending, {"decision": "accept"}, room_id=room_id, thread_id=tid, conn_gen=gen,
                        )
                    except Exception as exc:
                        log_err(f"Flush auto-approve for {rid_pending} failed: {exc}")
            return {
                "ok": True,
                "room": updated,
                "rooms": bridge.hub.list_rooms(),
                "threadPermissions": bridge.get_thread_permissions(tid, updated),
            }

        if action == "dot_get_status":
            return {"ok": True, "dot": bridge.dot.get_health(room_id, force=True)}

        if action == "dot_update_config":
            dot_cfg = args.get("dotConfig") if isinstance(args.get("dotConfig"), dict) else {}
            health_dot = bridge.dot.update_config(dot_cfg)
            return {"ok": True, "dot": health_dot}

        if action == "dot_start_gateway":
            gw_res = bridge.dot.start_gateway()
            return {**gw_res, "dot": gw_res.get("health") or bridge.dot.get_health(room_id, force=True)}

        if action == "dot_test_ping":
            ping_text = str(args.get("prompt") or "你好 Dot！这是来自多端协同台的连通性测试，请简短回复确认。").strip()
            task = bridge.hub.create_task(
                room_id=room_id,
                target="dot",
                kind="custom",
                sender="panel",
                prompt=ping_text,
                status="running",
            )
            bridge.hub.add_message(
                room_id,
                "panel",
                "我",
                "user",
                "我",
                f"@Dot {ping_text}",
                meta=task["id"],
                task_id=task["id"],
            )
            ping_res = _send_cloud_task(bridge, task)
            return {"ok": bool(ping_res.get("ok")), "dot": bridge.dot.get_health(room_id, force=True), "result": ping_res, "error": ping_res.get("error")}

        if action == "dot_renew_subscription":
            ren_res = bridge.dot.renew_subscription(room_id=room_id, auto=False)
            return {"ok": bool(ren_res.get("ok")), "dot": bridge.dot.get_health(room_id, force=True), "result": ren_res, "error": ren_res.get("error")}

        if action == "dot_check_progress":
            chk_res = bridge.dot.check_progress(room_id=room_id)
            return {"ok": bool(chk_res.get("ok")), "dot": bridge.dot.get_health(room_id, force=True), "result": chk_res, "error": chk_res.get("error")}

        if action == "dot_set_autostart":
            en = bool(args.get("autostartEnabled", False))
            as_res = bridge.dot.set_autostart_enabled(en)
            return {**as_res, "dot": bridge.dot.get_health(room_id, force=True)}

        if action == "gemini_get_status":
            return {"ok": True, "gemini": bridge.gemini_web.get_health(room_id, force=True)}

        if action == "gemini_launch_browser":
            h_arg = args.get("headless")
            gl_res = bridge.gemini_web.launch_browser(
                headless=(bool(h_arg) if h_arg is not None else None),
            )
            return {**gl_res, "gemini": gl_res.get("health") or bridge.gemini_web.get_health(room_id, force=True)}

        if action == "gemini_close_browser":
            gc_res = bridge.gemini_web.close_browser()
            return {**gc_res, "gemini": gc_res.get("health") or bridge.gemini_web.get_health(room_id, force=True)}

        if action == "gemini_set_headless":
            gh_res = bridge.gemini_web.set_headless_mode(bool(args.get("headlessMode", False)))
            return {**gh_res, "gemini": gh_res.get("health") or bridge.gemini_web.get_health(room_id, force=True)}

        if action == "gemini_list_models":
            gm_res = bridge.gemini_web.list_models()
            return {**gm_res, "gemini": gm_res.get("health") or bridge.gemini_web.get_health(room_id, force=True)}

        if action == "gemini_set_model":
            gset_res = bridge.gemini_web.set_model(
                model=str(args.get("geminiModel") or args.get("model") or "").strip(),
                thinking_level=str(args.get("geminiThinkingLevel") or args.get("thinkingLevel") or "").strip(),
            )
            return {**gset_res, "gemini": gset_res.get("health") or bridge.gemini_web.get_health(room_id, force=True)}

        if action == "gemini_new_chat":
            gn_res = bridge.gemini_web.new_chat(room_id=room_id)
            return {**gn_res, "gemini": gn_res.get("health") or bridge.gemini_web.get_health(room_id, force=True)}

        if action == "gemini_update_config":
            g_cfg = args.get("geminiConfig") if isinstance(args.get("geminiConfig"), dict) else {}
            return {"ok": True, "gemini": bridge.gemini_web.update_config(g_cfg)}

        if action == "remote_mcp_get_status":
            return {"ok": True, "remoteMcp": bridge.remote_mcp.get_status(force=True)}

        if action == "remote_mcp_update_config":
            rm_cfg = args.get("remoteMcpConfig") if isinstance(args.get("remoteMcpConfig"), dict) else {}
            return {"ok": True, "remoteMcp": bridge.remote_mcp.update_config(rm_cfg)}

        if action == "remote_mcp_rotate_code":
            return {"ok": True, "remoteMcp": bridge.remote_mcp.rotate_pairing_code()}

        if action == "remote_mcp_revoke_client":
            cid = str(args.get("clientId") or "").strip()
            return {"ok": True, "remoteMcp": bridge.remote_mcp.revoke_client(cid)}

        if action == "remote_mcp_toggle_stop":
            active = bool(args.get("emergencyStop", False))
            return {"ok": True, "remoteMcp": bridge.remote_mcp.toggle_emergency_stop(active)}

        if action == "remote_mcp_resolve_approval":
            aid = str(args.get("approvalId") or "").strip()
            allow = bool(args.get("allow", False))
            res_ap = bridge.remote_mcp.resolve_approval(aid, allow=allow)
            return {**res_ap, "remoteMcp": res_ap.get("status"), "remoteApprovals": bridge.remote_mcp.list_pending_approvals()}

        if action in ("git_review", "git_publish", "git_forge", "selective_restore"):
            return _review_command(bridge, room_id, action, args)

        if action == "git_status":
            room = bridge.hub.get_or_create_room(room_id)
            rcwd = str(room.get("cwd") or DEFAULT_CWD)
            st = get_git_status_and_summary(rcwd)
            cps = bridge.hub.list_checkpoints(room_id, limit=25)
            return {
                "ok": True,
                "roomId": room_id,
                "roomWorktreeBranch": str(room.get("worktreeBranch") or ""),
                "roomWorktreeBaseRepo": str(room.get("worktreeBaseRepo") or ""),
                "git": st,
                "checkpoints": cps,
            }

        if action == "git_file_diff":
            room = bridge.hub.get_or_create_room(room_id)
            rcwd = str(room.get("cwd") or DEFAULT_CWD)
            rel_p = str(args.get("path") or args.get("filePath") or "")
            return get_git_file_diff(rcwd, rel_p)

        if action == "git_commit":
            room = bridge.hub.get_or_create_room(room_id)
            rcwd = str(room.get("cwd") or DEFAULT_CWD)
            commit_msg = str(args.get("commitMessage") or args.get("message") or "").strip()
            sel_files = args.get("files") if isinstance(args.get("files"), list) else None
            if "files" in args and not sel_files:
                return {"ok": False, "error": "未选中要提交的文件。"}
            c_res = commit_git_changes(rcwd, commit_msg, files=sel_files)
            if c_res.get("ok"):
                cp = create_git_checkpoint(rcwd, room_id, label=f"提交后快照: {commit_msg[:48]}")
                if cp.get("ok"):
                    bridge.hub.add_checkpoint(
                        cp_id=cp["id"],
                        room_id=room_id,
                        msg_seq=bridge.hub.get_room_max_seq(room_id),
                        label=f"提交后: {commit_msg[:48]}",
                        sender="git",
                        cwd=cp.get("repoRoot") or rcwd,
                        workspace_cwd=cp["workspaceCwd"],
                        git_ref=cp.get("gitRef") or "",
                        commit_sha=cp.get("commitSha") or "",
                        head_sha=cp.get("headSha") or "",
                        branch=cp.get("branch") or "",
                        summary=f"commit {c_res.get('commitSha', '')}",
                        created_at_ms=cp.get("createdAtMs"),
                    )
            return {
                **c_res,
                "git": get_git_status_and_summary(rcwd),
                "checkpoints": bridge.hub.list_checkpoints(room_id, limit=25),
            }

        if action == "checkpoint_create":
            room = bridge.hub.get_or_create_room(room_id)
            rcwd = str(room.get("cwd") or DEFAULT_CWD)
            lbl = str(args.get("label") or "").strip() or "手动快照"
            cp = create_git_checkpoint(rcwd, room_id, label=lbl)
            if not cp.get("ok"):
                return cp
            saved = bridge.hub.add_checkpoint(
                cp_id=cp["id"],
                room_id=room_id,
                msg_seq=bridge.hub.get_room_max_seq(room_id),
                label=lbl,
                sender="user",
                cwd=cp.get("repoRoot") or rcwd,
                workspace_cwd=cp["workspaceCwd"],
                git_ref=cp.get("gitRef") or "",
                commit_sha=cp.get("commitSha") or "",
                head_sha=cp.get("headSha") or "",
                branch=cp.get("branch") or "",
                summary=cp.get("summary") or "",
                created_at_ms=cp.get("createdAtMs"),
            )
            return {"ok": True, "checkpoint": saved, "checkpoints": bridge.hub.list_checkpoints(room_id, limit=25)}

        if action == "checkpoint_rollback":
            room = bridge.hub.get_room(room_id)
            if not room:
                return {"ok": False, "error": "回退目标频道不存在。"}
            rcwd = str(room.get("cwd") or "")
            cp_id = str(args.get("checkpointId") or "").strip()
            restore_files = args.get("restoreFiles", False)
            if not isinstance(restore_files, bool):
                return {"ok": False, "error": "restoreFiles 必须为布尔值。"}
            to_seq_arg = args.get("toSeq")
            cp_rec = bridge.hub.get_checkpoint(cp_id, room_id) if cp_id else None
            if cp_id and (not cp_rec or cp_rec.get("roomId") != room_id):
                return {"ok": False, "error": "当前频道中未找到该快照。"}
            if restore_files and not cp_rec:
                return {"ok": False, "error": "还原工作区文件需要指定有效的 Git Checkpoint 快照。"}
            if to_seq_arg is not None and not re.fullmatch(r"[0-9]{1,19}", str(to_seq_arg)):
                return {"ok": False, "error": "无效的回退消息序号。"}
            initial_seq = bridge.hub.get_room_max_seq(room_id)
            if cp_rec:
                target_seq = int(cp_rec["msgSeq"])
                if target_seq < 0 or (to_seq_arg is not None and int(to_seq_arg) != target_seq):
                    return {"ok": False, "error": "回退消息序号与快照不一致。"}
                binding_error = checkpoint_binding_error(room, cp_rec)
                if binding_error:
                    return {"ok": False, "error": binding_error}
            elif to_seq_arg is not None:
                target_seq = int(to_seq_arg)
            else:
                return {"ok": False, "error": "请选择有效的快照或消息。"}
            restore_res: dict[str, Any] | None = None
            if restore_files and cp_rec:
                if not cp_rec.get("commitSha") or not cp_rec.get("gitRef", "").endswith("/" + cp_id):
                    return {"ok": False, "error": "快照引用与编号不符。"}
                # Persist the safety checkpoint before the first workspace write.
                def save_backup(bak: dict[str, Any]) -> None:
                    current = bridge.hub.get_room(room_id)
                    if not current or checkpoint_binding_error(current, cp_rec):
                        raise ValueError("频道工作区已变更。")
                    if bridge.hub.get_room_max_seq(room_id) != initial_seq:
                        raise ValueError("频道消息已变更，请刷新后重试。")
                    bridge.hub.add_checkpoint(
                        cp_id=bak["id"],
                        room_id=room_id,
                        msg_seq=initial_seq,
                        label="回滚前自动备份",
                        sender="system",
                        cwd=bak["repoRoot"],
                        workspace_cwd=bak["workspaceCwd"],
                        git_ref=bak.get("gitRef") or "",
                        commit_sha=bak.get("commitSha") or "",
                        head_sha=bak.get("headSha") or "",
                        branch=bak.get("branch") or "",
                        summary=bak.get("summary") or "",
                        created_at_ms=bak.get("createdAtMs"),
                    )
                restore_res = restore_git_checkpoint(
                    rcwd, room_id, str(cp_rec.get("gitRef") or ""),
                    commit_sha=str(cp_rec.get("commitSha") or ""), on_backup=save_backup,
                )
                if not restore_res.get("ok"):
                    return restore_res
                bak = restore_res.get("backupCheckpoint")
                if not isinstance(bak, dict) or not bak.get("ok") or not bak.get("id"):
                    return {"ok": False, "error": "未能确认回滚前备份，未回退对话。"}
            mode_desc = "对话 + 工作区文件均已还原（已自动保存回滚前安全备份）" if restore_files else "已仅回退对话记录（保留当前工作区文件）"
            lbl_txt = (cp_rec.get("label") if cp_rec else f"消息 #{target_seq}") or "指定节点"
            try:
                deleted_msgs = bridge.hub.rewind_room_messages(
                    room_id, target_seq, expected_cwd=rcwd, require_message=not cp_rec,
                    expected_max_seq=initial_seq, notice=f"↩ 已回退至「{lbl_txt}」· {mode_desc}",
                )
            except Exception as exc:
                return {
                    "ok": False, "restoredFiles": restore_files, "restoreResult": restore_res,
                    "error": ("文件已还原，已保留回滚前备份。" if restore_files else "") + f"对话回退失败：{exc}",
                }
            return {
                "ok": True,
                "restoredFiles": restore_files,
                "deletedMessages": deleted_msgs,
                "restoreResult": restore_res,
                "git": get_git_status_and_summary(rcwd),
                "checkpoints": bridge.hub.list_checkpoints(room_id, limit=25),
            }

        if action == "create_worktree_room":
            base_room = bridge.hub.get_or_create_room(room_id)
            base_cwd = str(args.get("cwd") or base_room.get("cwd") or DEFAULT_CWD).strip()
            rname = str(args.get("roomName") or "").strip()
            new_rid = f"room_{uuid.uuid4().hex[:8]}"
            wt_res = create_tab_worktree(
                base_cwd,
                new_rid,
                Path(bridge.hub.db_path).parent,
                label=rname or new_rid,
            )
            if not wt_res.get("ok"):
                return wt_res
            disp_name = rname or f"🌿 {Path(wt_res['workspacePath']).name}"
            bridge.hub.get_or_create_room(new_rid, cwd=wt_res["workspacePath"])
            new_room = bridge.hub.update_room(
                new_rid,
                name=disp_name,
                cwd=wt_res["workspacePath"],
                worktreeBaseRepo=wt_res["repoRoot"],
                worktreeBranch=wt_res["branch"],
                tabOpen=True,
                pipelineMode=base_room.get("pipelineMode", "free"),
                agEngine="agy_cli",
                claudeEngine=base_room.get("claudeEngine", "cli"),
                codexEngine=base_room.get("codexEngine", "cli"),
            )
            bridge.hub.add_message(
                new_rid,
                "system",
                "独立 Worktree",
                "relay_notice",
                f"🌿 已创建独立 Git Worktree 分支 `{wt_res['branch']}`（路径：`{wt_res['workspacePath']}`），可安全并发修改代码并在右侧「变更」栏一键合回主分支。",
                "",
                meta="worktree_created",
            )
            return {"ok": True, "room": new_room, "rooms": bridge.hub.list_rooms(), "worktree": wt_res}

        if action == "merge_room_worktree":
            room = bridge.hub.get_or_create_room(room_id)
            base_repo = str(room.get("worktreeBaseRepo") or "").strip()
            branch = str(room.get("worktreeBranch") or "").strip()
            if not base_repo or not branch:
                st = get_git_status_and_summary(str(room.get("cwd") or ""))
                if st.get("isWorktree"):
                    base_repo = str(st.get("mainRepoRoot") or "")
                    branch = str(st.get("branch") or "")
            if not base_repo or not branch:
                return {"ok": False, "error": "当前频道未绑定独立 Worktree 分支"}
            m_res = merge_tab_worktree(base_repo, branch, worktree_path=str(room.get("cwd") or ""), mode=str(args.get("mergeMode") or "merge"))
            if m_res.get("ok"):
                bridge.hub.add_message(
                    room_id,
                    "system",
                    "独立 Worktree",
                    "relay_notice",
                    f"✓ 已将独立分支 `{branch}` 合入主仓库（{m_res.get('mergedCommits', 0)} 个提交）",
                    "",
                    meta="worktree_merged",
                )
            return {**m_res, "git": get_git_status_and_summary(str(room.get("cwd") or ""))}

        if action == "cleanup_room_worktree":
            room = bridge.hub.get_or_create_room(room_id)
            wt_cwd = str(room.get("cwd") or "")
            base_repo = str(room.get("worktreeBaseRepo") or "").strip()
            branch = str(room.get("worktreeBranch") or "").strip()
            if not base_repo or not branch:
                st = get_git_status_and_summary(wt_cwd)
                if st.get("isWorktree"):
                    base_repo = str(st.get("mainRepoRoot") or "")
                    branch = str(st.get("branch") or "")
            if not base_repo or not branch:
                return {"ok": False, "error": "当前频道不是独立 Worktree"}
            rm_res = cleanup_tab_worktree(base_repo, wt_cwd, branch, force=args.get("force") is True)
            if rm_res.get("ok"):
                bridge.hub.update_room(room_id, cwd=base_repo, worktreeBaseRepo="", worktreeBranch="")
            return {**rm_res, "room": bridge.hub.get_or_create_room(room_id), "rooms": bridge.hub.list_rooms()}

        if action == "standalone_get_info":
            from hub_http_server import get_standalone_runtime_info
            return {"ok": True, **get_standalone_runtime_info()}

        if action == "standalone_open_window":
            from hub_http_server import ensure_standalone_http_server, get_standalone_runtime_info
            from standalone_app import launch_desktop_window
            ensure_standalone_http_server(bridge, dispatch_tool, load_monitor_html, version=BOOT_PLUGIN_VERSION)
            info = get_standalone_runtime_info()
            ok_win = launch_desktop_window(info["localUrl"], port=int(info["port"]), token=str(info["token"]))
            return {"ok": bool(ok_win), **info}

        if action == "cli_accounts_status":
            from cli_auth_service import get_all_accounts_status
            return get_all_accounts_status(bridge)

        if action == "cli_login":
            from cli_auth_service import launch_cli_login
            prov = str(args.get("provider") or args.get("target") or "").strip().lower()
            return launch_cli_login(prov, Path(__file__).resolve().parent)

        if action == "get_plugin_service_info":
            active_items = _collect_active_work(bridge)
            return {
                "ok": True,
                "serverVersion": BOOT_PLUGIN_VERSION,
                "diskVersion": _read_disk_plugin_version(),
                "pid": os.getpid(),
                "canRefreshMcp": bool(
                    os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
                    and os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
                ),
                "activeCount": len(active_items),
                "activeItems": active_items[:12],
            }

        if action == "reload_ui_bundle":
            # Hot reload runs in the same window and keeps the existing panel capability.
            html = load_monitor_html().replace(f'<script>window.__HUB_UI_INTENT__="{_UI_INTENT}";</script>', "", 1)
            chunk_size = max(65536, min(900000, int(args.get("chunkSize") or 524288)))
            chunk_index = max(0, int(args.get("chunkIndex") or 0))
            total_chunks = max(1, (len(html) + chunk_size - 1) // chunk_size)
            start = chunk_index * chunk_size
            piece = html[start : start + chunk_size] if start < len(html) else ""
            return {
                "ok": True,
                "chunk": piece,
                "chunkIndex": chunk_index,
                "totalChunks": total_chunks,
                "totalChars": len(html),
                "diskVersion": _read_disk_plugin_version(),
                "serverVersion": BOOT_PLUGIN_VERSION,
            }

        if action == "restart_plugin_server":
            force = bool(args.get("force", False))
            active_items = _collect_active_work(bridge)
            if active_items and not force:
                return {
                    "ok": False,
                    "blocked": True,
                    "activeCount": len(active_items),
                    "activeItems": active_items[:12],
                    "serverVersion": BOOT_PLUGIN_VERSION,
                    "diskVersion": _read_disk_plugin_version(),
                    "error": f"当前有 {len(active_items)} 个运行任务、蜂群成员或终端，重启后台服务会中断它们。",
                }
            method = _schedule_plugin_server_restart(bridge)
            return {
                "ok": True,
                "restarting": True,
                "method": method,
                "serverVersion": BOOT_PLUGIN_VERSION,
                "diskVersion": _read_disk_plugin_version(),
            }

        if action == "refresh_quota":
            room_cur = bridge.hub.get_or_create_room(room_id)
            bound = str(room_cur.get("codexThreadId") or "").strip()
            requested = str(args.get("threadId") or "").strip()
            # Unbound channels must never pick up the last active thread of another room.
            if requested and requested != bound and room_cur.get("viewMode", "collab") == "collab":
                raise ValueError("当前频道已切换或未绑定该 Codex 线程，请刷新频道。")
            tid_cur = requested if room_cur.get("viewMode") == "rollout" else requested or bound
            try:
                bridge.telemetry.invalidate_codex_cache()
            except Exception as exc:
                log_err(f"refresh_quota (codex) failed: {exc}")
            try:
                import agy_bridge
                agy_bridge.get_agy_quota_cached(force_refresh=True, wait_sec=8.0)
            except Exception as exc:
                log_err(f"refresh_quota (ag) failed: {exc}")
            try:
                from claude_cli_guard import fetch_claude_oauth_quota
                cq_fresh = fetch_claude_oauth_quota(force_refresh=True, timeout=6.0)
                if cq_fresh:
                    bridge.hub.set_claude_quota(cq_fresh)
            except Exception as exc:
                log_err(f"refresh_quota (claude) failed: {exc}")
            current = bridge.hub.get_room(room_id)
            if current is None or str(current.get("codexThreadId") or "").strip() != bound:
                raise ValueError("频道的线程绑定已变更，请重新刷新。")
            summary = bridge.get_telemetry_summary(
                tid_cur, room_id, tz_mode=str(current.get("timeZoneMode") or "utc8"), force=True,
            )
            if not summary.get("session"):
                return {"ok": False, "error": "未能获取最新用量，请稍后重试。"}
            return {"ok": True, "telemetry": summary}

        if action == "set_tab_open":
            tab_open = bool(args.get("tabOpen", True))
            rooms_list = bridge.hub.set_room_tab_open(room_id, tab_open)
            return {
                "ok": True,
                "room": bridge.hub.get_or_create_room(room_id),
                "rooms": rooms_list,
                "roomStatuses": bridge.get_rooms_live_status(),
            }

        if action == "open_thread_as_room":
            tid = str(args.get("threadId") or "").strip()
            if not tid:
                raise ValueError("threadId is required for open_thread_as_room")
            existing = bridge.hub.find_room_by_codex_thread(tid)
            if existing is not None:
                rooms_list = bridge.hub.set_room_tab_open(existing["id"], True)
                room_obj = bridge.hub.get_or_create_room(existing["id"])
            else:
                t_meta = _resolve_thread_meta(bridge, tid)
                t_name = str(
                    args.get("roomName")
                    or t_meta.get("name")
                    or " ".join(str(t_meta.get("preview") or "").split())[:26]
                    or f"Codex {tid[:8]}"
                ).strip()
                t_cwd = str(t_meta.get("cwd") or args.get("cwd") or "").strip() or None
                room_obj = bridge.hub.create_room(
                    name=t_name,
                    cwd=t_cwd,
                    base_room_id=room_id,
                    codex_thread_id=tid,
                    ag_conversation_id="",
                )
                rooms_list = bridge.hub.list_rooms()
            return {
                "ok": True,
                "room": room_obj,
                "rooms": rooms_list,
                "ideConversations": bridge.ide.list_conversations(limit=25),
                "roomStatuses": bridge.get_rooms_live_status(),
                "health": {
                    "antigravity": bridge.get_effective_ag_health(room_obj["id"]),
                    "claude": bridge.get_claude_health(room_obj["id"]),
                    "codex": bridge.get_codex_health(),
                },
            }

        if action == "rename_room":
            new_name = str(args.get("roomName") or "").strip()
            updated = bridge.hub.rename_room(room_id, new_name)
            return {"ok": True, "room": updated, "rooms": bridge.hub.list_rooms()}

        if action == "clear_room_messages":
            cleared = bridge.hub.clear_room_messages(room_id)
            return {
                "ok": True,
                "cleared": cleared,
                "room": bridge.hub.get_or_create_room(room_id),
                "rooms": bridge.hub.list_rooms(),
            }

        if action == "reset_codex_cli":
            bridge.codex_cli.reset_session(room_id)
            return {
                "ok": True,
                "room": bridge.hub.get_or_create_room(room_id),
                "rooms": bridge.hub.list_rooms(),
                "health": {
                    "antigravity": bridge.get_effective_ag_health(room_id),
                    "claude": bridge.get_claude_health(room_id),
                    "codex": bridge.codex_cli.get_health(room_id),
                },
            }

        if action == "interrupt_codex_cli":
            interrupted = bridge.codex_cli.interrupt(room_id)
            return {
                "ok": True,
                "interrupted": interrupted,
                "health": {
                    "antigravity": bridge.get_effective_ag_health(room_id),
                    "claude": bridge.get_claude_health(room_id),
                    "codex": bridge.codex_cli.get_health(room_id),
                },
            }

        if action == "save_swarm_blueprint":
            bp_raw = args.get("swarmBlueprint") if isinstance(args.get("swarmBlueprint"), dict) else {}
            bp_bundle = bridge.hub.set_room_swarm_blueprint(
                room_id,
                bp_raw,
                save_as_global=bool(args.get("saveAsGlobal", False)),
            )
            return {
                "ok": True,
                "room": bridge.hub.get_or_create_room(room_id),
                "swarmBlueprint": bp_bundle,
            }

        if action == "reset_swarm_blueprint":
            bp_bundle = bridge.hub.set_room_swarm_blueprint(room_id, reset_to_global=True)
            return {
                "ok": True,
                "room": bridge.hub.get_or_create_room(room_id),
                "swarmBlueprint": bp_bundle,
            }

        if action == "apply_swarm_preset":
            preset_id = str(args.get("swarmPreset") or "trio_classic").strip().lower()
            bp_bundle = bridge.hub.set_room_swarm_blueprint(
                room_id,
                {"preset": preset_id},
                save_as_global=bool(args.get("saveAsGlobal", False)),
            )
            return {
                "ok": True,
                "room": bridge.hub.get_or_create_room(room_id),
                "swarmBlueprint": bp_bundle,
            }

        if action == "delete_room":
            next_room_id = bridge.hub.delete_room(room_id)
            state = _build_collab_room_state(bridge, room_id=next_room_id, after_seq=0, codex_cursor=0, msg_limit=80)
            state["ok"] = True
            state["deletedRoomId"] = room_id
            return state

        cur_before = bridge.hub.get_or_create_room(room_id)
        req_commander = args.get("commander")
        req_default_target = args.get("defaultTarget")
        req_ag_executor = args.get("agExecutor")
        if req_commander is not None:
            clean_cmd = str(req_commander).strip().lower()
            if clean_cmd in ("antigravity", "claude", "codex"):
                req_commander = clean_cmd
                # Decision #1: switching commander automatically syncs defaultTarget unless explicitly specified
                if req_default_target is None:
                    req_default_target = clean_cmd
                cur_exec = str(req_ag_executor or cur_before.get("agExecutor") or "codex").strip().lower()
                if cur_exec == clean_cmd:
                    req_ag_executor = "auto"

        updated = bridge.hub.update_room(
            room_id,
            pipelineMode=args.get("pipelineMode"),
            defaultTarget=req_default_target,
            commander=req_commander,
            agModel=args.get("agModel"),
            agEffort=args.get("agEffort"),
            agConversationId=args.get("agConversationId"),
            agEngine=args.get("agEngine"),
            agIdeConversationId=args.get("agIdeConversationId"),
            agExecutor=req_ag_executor,
            agOrchestrateMode=args.get("agOrchestrateMode"),
            agPermMode=args.get("agPermMode"),
            codexModel=args.get("codexModel"),
            codexEffort=args.get("codexEffort"),
            codexServiceTier=args.get("codexServiceTier"),
            codexApprovalPolicy=args.get("codexApprovalPolicy"),
            codexSandbox=args.get("codexSandbox"),
            claudeModel=args.get("claudeModel"),
            claudeEffort=args.get("claudeEffort"),
            claudeEngine=args.get("claudeEngine"),
            claudePermMode=args.get("claudePermMode"),
            claudeCliSessionId=args.get("claudeCliSessionId"),
            codexEngine=args.get("codexEngine"),
            codexCliSessionId=args.get("codexCliSessionId"),
            swarmTitle=args.get("swarmTitle"),
            swarmEnabled=args.get("swarmEnabled"),
            swarmMaxWorkers=args.get("swarmMaxWorkers"),
            swarmAutoMonitor=args.get("swarmAutoMonitor"),
            swarmAutoNarrator=args.get("swarmAutoNarrator"),
            wakeMode=args.get("wakeMode"),
            viewMode=args.get("viewMode"),
            timeZoneMode=args.get("timeZoneMode"),
            autoMentionAgOnCodexDone=args.get("autoMentionAgOnCodexDone"),
            maxRelayHops=args.get("maxRelayHops"),
            cwd=args.get("cwd"),
            codexThreadId=args.get("codexThreadId"),
        )
        if any(args.get(k) is not None for k in (
            "swarmMaxWorkers", "swarmAutoNarrator", "swarmAutoMonitor", "swarmEnabled", "commander", "agOrchestrateMode",
        )):
            bridge._swarm_status_cache.pop(room_id, None)
        res_out: dict[str, Any] = {
            "ok": True,
            "room": updated,
            "rooms": bridge.hub.list_rooms(),
            "agSessions": bridge.hub.list_ag_sessions(limit=25),
            "ideConversations": bridge.ide.list_conversations(limit=25),
            "health": {
                "antigravity": bridge.get_effective_ag_health(room_id),
                "claude": bridge.get_claude_health(room_id),
                "codex": bridge.get_codex_health(),
                "dot": bridge.dot.get_health(room_id),
                "gemini": bridge.gemini_web.get_health(room_id),
                "remoteMcp": bridge.remote_mcp.get_status(force=False),
            },
        }
        if bool(args.get("syncClaudeWindow")) and (args.get("claudeModel") or args.get("claudeEffort")):
            res_out["claudeAction"] = set_claude_model_state(
                model_name=str(args.get("claudeModel") or ""),
                effort_name=str(args.get("claudeEffort") or ""),
                restore_focus=True,
            )
            bridge._claude_model_cache = (0.0, {"model": "", "effort": ""})
            res_out["health"] = {
                "claude": bridge.get_claude_health(room_id),
                "codex": bridge.get_codex_health(),
            }
        return res_out

    if name == "collab_read_room":
        if "history" in args:
            page = args["history"]
            if not isinstance(page, dict) or not isinstance(args.get("roomId"), str):
                raise ValueError("请选择历史记录所属的频道")
            return bridge.hub.read_history_page(
                args["roomId"], before_seq=page.get("beforeSeq", 0),
                query=page.get("query", ""), include_logs=page.get("includeLogs", False),
            )
        rid = str(args.get("roomId") or DEFAULT_ROOM_ID)
        if args.get("markActive"):
            bridge.hub.set_last_active_room_id(rid)
        compact = bool(args.get("uiCompact"))
        with bridge.hub.poll_reads() if compact else nullcontext():
            result = _build_collab_room_state(
                bridge,
                room_id=rid,
                after_seq=int(args.get("afterSeq", 0)),
                codex_cursor=int(args.get("codexCursor", 0)),
                msg_limit=100,
                swarm_after_seq=int(args.get("swarmAfterSeq", 0)),
                ui_compact=compact,
            )
        if compact:
            _compact_poll(result, args)
        return result

    if name == "collab_read_multi_rooms":
        bridge.mark_ui_host()
        raw_ids = args.get("roomIds") if isinstance(args.get("roomIds"), list) else []
        room_ids = [str(r).strip() for r in raw_ids if str(r).strip()][:4]
        after_seqs = args.get("afterSeqs") if isinstance(args.get("afterSeqs"), dict) else {}
        codex_cursor = int(args.get("codexCursor", 0))
        codex_events = bridge.read_events(
            cursor=codex_cursor,
            thread_id=None,
            wait_ms=0,
            aggregate_deltas=True,
            max_events=160,
        )
        panes: dict[str, Any] = {}
        for rid in room_ids:
            rm = bridge.hub.get_or_create_room(rid)
            aseq = int(after_seqs.get(rid, 0) or 0)
            ag_eng = str(rm.get("agEngine") or "ide_chat")
            ide_cid = str(rm.get("agIdeConversationId") or "").strip()
            ide_msgs: list[dict[str, Any]] = []
            if ag_eng != "agy_cli" and ide_cid:
                ide_msgs, _ = bridge.ide.read_transcript_items(ide_cid, limit=50)
            p_msgs = bridge.hub.read_messages(rid, after_seq=aseq, limit=60 if aseq == 0 else 80)
            p_ctid = str(rm.get("codexThreadId") or "")
            p_tids = _extract_codex_turn_ids_from_messages(p_msgs)
            p_turn_models = bridge.telemetry.get_turns_model_map(p_ctid, p_tids) if (p_ctid and p_tids) else {}
            panes[rid] = {
                "room": rm,
                "messages": p_msgs,
                "ideMessages": ide_msgs,
                "codexTurnModels": p_turn_models,
                "tasks": bridge.hub.list_recent_tasks(rid, limit=10),
                "taskTokenMap": bridge.hub.get_task_token_map(rid),
                "agEvents": bridge.agy.get_live_state(rid) if ag_eng == "agy_cli" else {"running": False, "liveItems": []},
                "claudeEvents": bridge.claude_cli.get_live_state(rid) if str(rm.get("claudeEngine") or "desktop") == "cli" else {"running": False, "liveItems": []},
                "dotEvents": bridge.dot.get_live_state(rid),
                "geminiEvents": bridge.gemini_web.get_live_state(rid),
                "agHealth": bridge.get_effective_ag_health(rid),
            }
        ide_convs_split = bridge.ide.list_conversations(limit=25)
        pending_wakes_split = _get_fresh_pending_ide_wakes(bridge)
        active_ide_cid_split = _detect_active_ide_conv_id(
            bridge, ide_convs_split, only_if_needed=(not pending_wakes_split)
        )
        return {
            "ok": True,
            "rooms": bridge.hub.list_rooms(),
            "ideConversations": ide_convs_split,
            "activeIdeConvId": active_ide_cid_split,
            "pendingIdeWakes": pending_wakes_split,
            "roomStatuses": bridge.get_rooms_live_status(),
            "codexEvents": codex_events,
            "panes": panes,
        }

    if name == "hub_swarm":
        rid = str(args.get("roomId") or DEFAULT_ROOM_ID)
        act = str(args.get("action") or "status").strip().lower()
        if act in ("merge_preview", "request_merge") or (act == "merge" and
                (args.get("mergeMode") or "diff") != "diff" and not args.get("uiIntent")):
            from hub_swarm_mcp import merge_request
            if not args.get("roomId"):
                raise ValueError("请明确指定合入频道。")
            return merge_request(bridge.hub, rid, args, preview=act == "merge_preview")
        if act == "local_commits":
            from hub_swarm_mcp import local_commits
            if not args.get("roomId"):
                raise ValueError("请明确指定要核对的频道。")
            return local_commits(bridge.hub, rid, str(args.get("name") or ""))
        if act != "status":
            bridge._swarm_status_cache.pop(rid, None)
        if act == "status":
            return {**bridge.swarm.get_status(rid), "pendingApprovals": bridge.hub.pending_swarm_approvals(rid)}
        if "_planId" in args:
            raise ValueError("内部计划编号仅由后台分配。")
        if act in ("commit_preview", "commit_worker"):
            _require_panel(args)
            preview = str(args.get("previewId") or "") if act == "commit_worker" else ""
            if not args.get("roomId") or (act == "commit_worker" and not preview):
                raise ValueError("请先在当前频道预览成员的变更清单。")
            try:
                return bridge.swarm.commit_worker(room_id=rid, name=str(args.get("name") or ""),
                                                  preview_id=preview, message=str(args.get("commitMessage") or ""))
            finally:
                bridge._swarm_status_cache.pop(rid, None)
        if act in ("private", "private_history", "reassign"):
            _require_panel(args)
            member = str(args.get("name") or "")
            if act == "private":
                return bridge.swarm.private_message(room_id=rid, name=member, text=str(args.get("text") or ""))
            if act == "private_history":
                return bridge.swarm.private_history(room_id=rid, name=member)
            return bridge.swarm.reassign_member(room_id=rid, name=member, brief=str(args.get("brief") or ""))
        if act in ("approve", "reject", "native_swarm"):
            _require_panel(args)
        if act in ("approve", "reject"):
            approved = act == "approve"
            approval_id = str(args.get("approvalId") or "")
            args = bridge.hub.take_swarm_approval(rid, approval_id, approve=approved)
            if not approved:
                if args["action"] == "merge":
                    _merge_notice(bridge.hub, rid, args["mergePlan"], {"phase": "rejected"}, approval_id)
                return {"ok": True, "phase": "rejected"}
            act = args["action"]
            if act == "merge":
                plan = args["mergePlan"]
                try:
                    result = bridge.swarm.merge_approved_batch(room_id=rid, plan=plan)
                except Exception as exc:
                    _merge_notice(bridge.hub, rid, plan, {"ok": False, "error": str(exc)}, approval_id)
                    raise
                else:
                    _merge_notice(bridge.hub, rid, plan, result, approval_id)
                    return result
                finally:
                    bridge._swarm_status_cache.pop(rid, None)
            if act=="turn":
                if args.get("_invalid"):
                    raise ValueError("待处理消息或成员状态有变，已撤销本次批准，请核对新申请。")
                launched = bridge.swarm._launch_member_turn(rid,args["name"],_approved_turn=True,**args["_turn"])
                return {"ok":bool(launched),"error":"" if launched else "启动条件已改变。"}
        elif act in ("kickoff", "add", "retry", "native_swarm"):
            awaiting = bridge.hub.request_swarm_approval(rid, act, args)
            if awaiting:
                return awaiting
        if act == "native_swarm":
            return _native_swarm(bridge.hub.get_or_create_room(rid), args, bool((request_meta or {}).get("standalone")))
        if act == "review":
            if "targets" in args:
                if not args.get("roomId"):
                    raise ValueError("批量交验必须明确指定频道。")
                try:
                    return bridge.swarm.review_submissions(room_id=rid, targets=args["targets"])
                finally:
                    bridge._swarm_status_cache.pop(rid, None)
            return bridge.swarm.request_review(room_id=rid, name=str(args.get("name") or ""),
                                               reviewer=str(args.get("reviewer") or ""))
        if act == "retry":
            return bridge.swarm.retry_member(room_id=rid, name=str(args.get("name") or ""))
        if act == "models":
            return bridge.swarm.list_models(rid, telemetry=bridge.telemetry)
        if act == "title":
            return bridge.swarm.set_title(rid, str(args.get("title") or ""))
        if act == "add":
            return bridge.swarm.add_workers(
                room_id=rid,
                name=str(args.get("name") or ""),
                brief=str(args.get("brief") or ""),
                vendor=str(args.get("vendor") or ""),
                role=str(args.get("role") or "worker"),
                model=str(args.get("model") or ""),
                effort=str(args.get("effort") or ""),
                perm_mode=str(args.get("permMode") or ""),
                workspace=str(args.get("workspace") or ""),
                channels=args.get("channels") if isinstance(args.get("channels"), list) else None,
                tasks=args.get("tasks") if isinstance(args.get("tasks"), list) else None,
                n=int(args.get("n", 1)),
                fork_from=str(args.get("fork") or ""),
            )
        if act == "blueprint":
            if bool(args.get("resetToGlobal", False)):
                return {"ok": True, **bridge.hub.set_room_swarm_blueprint(rid, reset_to_global=True)}
            if isinstance(args.get("blueprint"), dict):
                return {
                    "ok": True,
                    **bridge.hub.set_room_swarm_blueprint(
                        rid, args["blueprint"], save_as_global=bool(args.get("saveAsGlobal", False))
                    ),
                }
            if str(args.get("preset") or "").strip():
                return {
                    "ok": True,
                    **bridge.hub.set_room_swarm_blueprint(
                        rid,
                        {"preset": str(args["preset"]).strip().lower()},
                        save_as_global=bool(args.get("saveAsGlobal", False)),
                    ),
                }
            return {"ok": True, **bridge.hub.resolve_room_swarm_blueprint(rid)}
        if act == "kickoff":
            return bridge.swarm.kickoff_default_swarm(
                room_id=rid,
                goal=str(args.get("goal") or args.get("brief") or ""),
                title=str(args.get("title") or ""),
                tasks=args.get("tasks") if isinstance(args.get("tasks"), list) else None,
                n=int(args["n"]) if args.get("n") is not None else None,
                force_direct=bool(args.get("forceDirect", False)),
                acceptance_criteria=str(args.get("acceptanceCriteria") or ""),
                plan_id=str(args.get("_planId") or ""),
                council=bool(args.get("council", False)),
            )
        if act == "model":
            return bridge.swarm.switch_member_model(
                room_id=rid,
                name=str(args.get("name") or "coordinator"),
                model=str(args.get("model") or ""),
                vendor=str(args.get("vendor") or ""),
                effort=str(args.get("effort") or ""),
                reason=str(args.get("reason") or ""),
            )
        if act == "kill":
            return bridge.swarm.kill_member(
                room_id=rid,
                name=str(args.get("name") or ""),
                expected_members=args.get("expectedMembers"),
                force=bool(args.get("force", False)),
            )
        if act == "channel":
            return bridge.swarm.manage_channel(
                room_id=rid,
                op=str(args.get("op") or "list"),
                channel=str(args.get("channel") or ""),
                topic=str(args.get("topic") or ""),
                name=str(args.get("name") or ""),
            )
        if act == "merge":
            if (args.get("mergeMode") or "diff") != "diff":
                _require_panel(args)
            return bridge.swarm.merge_member_worktree(
                room_id=rid,
                name=str(args.get("name") or ""),
                mode=str(args.get("mergeMode") or "diff"),
            )
        if act == "interrupt":
            ok_int = bridge.swarm.interrupt_member(rid, str(args.get("name") or ""))
            return {"ok": True, "interrupted": ok_int, "name": str(args.get("name") or "")}
        if act == "clear_warning":
            return bridge.swarm.clear_member_warning(rid, str(args.get("name") or ""))
        raise ValueError(f"Unknown hub_swarm action: {act!r}")

    if name in ("hub_post_message", "hub_read_board", "hub_swarm_wait"):
        # Workers use their own per-turn bound MCP. The shared endpoint cannot sign as a worker.
        identity = str(args.get("asMember") or "coordinator").strip().lower()
        if identity != "coordinator" and not (name == "hub_read_board" and identity == "@ui-reader") and not (
            name == "hub_post_message" and identity == "user"
        ):
            raise PermissionError("公共接口不能代其他蜂群成员操作留言板。")
    if name == "hub_post_message":
        from hub_swarm_mcp import guard_dispatcher_post
        guard_dispatcher_post(str(args.get("text") or ""))
        return bridge.swarm.post_message(
            room_id=str(args.get("roomId") or DEFAULT_ROOM_ID),
            text=str(args.get("text") or ""),
            author=identity,
            channel=str(args.get("channel") or ""),
        )

    if name == "hub_read_board":
        return bridge.swarm.read_board(
            room_id=str(args.get("roomId") or DEFAULT_ROOM_ID),
            since=int(args.get("since") or 0),
            channel=str(args.get("channel") or ""),
            limit=int(args.get("limit") or 100),
            status=bool(args.get("status", False)),
            as_member=identity,
        )

    if name == "hub_swarm_wait":
        rid = str(args.get("roomId") or DEFAULT_ROOM_ID)
        member = identity
        since_i = max(0, int(args.get("since") or 0))
        m_only = bool(args.get("mentions_only", True))
        bridge.hub.update_swarm_member(
            rid, member, parkedSinceSeq=since_i, parkedMentionsOnly=m_only, lastReadSeq=since_i,
        )
        return {
            "ok": True,
            "parked": True,
            "since": since_i,
            "mentions_only": m_only,
            "note": "已登记休眠游标；请直接结束本轮，留言板有新消息时宿主会自动唤醒你（0 空耗）。",
        }

    raise ValueError(f"Unknown tool: {name}")


class McpStdioServer:
    """Minimal MCP JSON-RPC 2.0 server over stdin/stdout with Resources support."""

    def __init__(self, bridge: AppServerBridge) -> None:
        self._bridge = bridge
        self._stdout_lock = threading.Lock()

    def _send(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._stdout_lock:
            sys.stdout.write(line)
            sys.stdout.flush()

    def _send_result(self, req_id: Any, result: Any) -> None:
        self._send({"jsonrpc": "2.0", "id": req_id, "result": result})

    def _send_error(self, req_id: Any, code: int, message: str) -> None:
        self._send({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})

    @staticmethod
    def _is_long_call(req: dict[str, Any]) -> bool:
        params = req.get("params")
        if req.get("method") != "tools/call" or not isinstance(params, dict):
            return False
        tool = params.get("name")
        args = params.get("arguments")
        args = args if isinstance(args, dict) else {}
        if tool == "director_dispatch_task":
            return bool(args.get("wait"))
        if tool == "codex_send_turn":
            return args.get("wait_ms", 15000) != 0
        if tool in ("codex_read_events", "collab_assign_task"):
            return bool(args.get("wait_ms"))
        return tool == "collab_set_pipeline" and args.get("action") == "refresh_quota"

    def run(self) -> None:
        self._bridge.start_handoff_watcher()
        calls = ThreadPoolExecutor(max_workers=8, thread_name_prefix="mcp-call")
        waits = ThreadPoolExecutor(max_workers=8, thread_name_prefix="mcp-wait")
        try:
            for raw_line in sys.stdin:
                if not raw_line.strip():
                    continue
                try:
                    req = json.loads(raw_line)
                except json.JSONDecodeError as exc:
                    log_err(f"Invalid MCP JSON input: {exc}")
                    continue
                if not isinstance(req, dict):
                    self._send_error(None, -32600, "Invalid request")
                elif req.get("method") == "tools/call":
                    pool = waits if self._is_long_call(req) else calls
                    pool.submit(self._handle_request, req)
                else:
                    self._handle_request(req)
        finally:
            self._bridge.stop_waits()
            calls.shutdown(wait=True)
            waits.shutdown(wait=True)
            self._bridge.close()

    def _handle_request(self, req: dict[str, Any]) -> None:
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}

        if req_id is None:
            return
        if not isinstance(params, dict):
            self._send_error(req_id, -32602, "Invalid parameters")
            return

        if method == "initialize":
            client_proto = params.get("protocolVersion")
            proto = client_proto if isinstance(client_proto, str) and client_proto else DEFAULT_PROTOCOL_VERSION
            try:
                version = json.loads((_HERE / "plugin.json").read_text(encoding="utf-8-sig"))["version"]
                if not isinstance(version, str) or not version.strip():
                    raise ValueError("version must be a non-empty string")
            except (OSError, ValueError, KeyError, TypeError) as exc:
                self._send_error(req_id, -32603, f"Failed to read version from plugin.json: {exc}")
                return
            self._send_result(
                req_id,
                {
                    "protocolVersion": proto,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {"name": "codex-app-bridge", "version": version},
                },
            )
            return

        if method == "ping":
            self._send_result(req_id, {})
            return

        if method == "tools/list":
            self._send_result(req_id, {"tools": TOOLS})
            return

        if method == "resources/list":
            self._send_result(req_id, {"resources": RESOURCES})
            return

        if method == "resources/read":
            uri = params.get("uri")
            if uri == MONITOR_APP_URI:
                self._bridge.mark_ui_host()
                try:
                    html = load_monitor_html()
                    self._send_result(
                        req_id,
                        {
                            "contents": [
                                {
                                    "uri": MONITOR_APP_URI,
                                    "mimeType": MONITOR_MIME_TYPE,
                                    "text": html,
                                    "_meta": {"ui": {"prefersBorder": False}},
                                }
                            ]
                        },
                    )
                except Exception as exc:
                    self._send_error(req_id, -32603, f"Failed to load resource {uri}: {exc}")
            else:
                self._send_error(req_id, -32602, f"Unknown resource URI: {uri}")
            return

        if method == "tools/call":
            tool_name = params.get("name", "")
            tool_args = params.get("arguments") or {}
            req_meta = {
                **(req["_meta"] if isinstance(req.get("_meta"), dict) else {}),
                **(params["_meta"] if isinstance(params.get("_meta"), dict) else {}),
            }
            try:
                output = dispatch_tool(self._bridge, tool_name, tool_args, request_meta=req_meta)
                if tool_name == "codex_open_monitor":
                    if output.get("fastBoot"):
                        summary_text = (
                            f"Codex Monitor opened (fastBoot, room={output.get('resolvedRoomId') or 'default'})."
                        )
                    else:
                        summary_text = str(output.get("error") or "") or (
                            f"Codex Monitor opened (selectedThreadId={output.get('selectedThreadId')}, "
                            f"threads={len(output.get('threads', []))}, "
                            f"historyItems={len(output.get('historyItems', []))})."
                        )
                    res_payload: dict[str, Any] = {
                        "content": [{"type": "text", "text": summary_text}],
                        "structuredContent": output,
                        "isError": output.get("ok") is False,
                    }
                elif (tool_name == "collab_read_multi_rooms" or (tool_name == "collab_read_room" and bool(tool_args.get("uiCompact")))) and isinstance(output, dict):
                    res_payload = {
                        "content": [{"type": "text", "text": f"{tool_name} ok"}],
                        "structuredContent": output,
                        "isError": False,
                    }
                else:
                    text = json.dumps(output, ensure_ascii=False, indent=2)
                    res_payload = {
                        "content": [{"type": "text", "text": text}],
                        "isError": False,
                    }
                    if isinstance(output, dict):
                        res_payload["structuredContent"] = output
                self._send_result(req_id, res_payload)
            except Exception as exc:
                self._send_result(
                    req_id,
                    {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True},
                )
            return

        self._send_error(req_id, -32601, f"Method not found: {method}")


def main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    bridge = AppServerBridge()
    McpStdioServer(bridge).run()


if __name__ == "__main__":
    main()
