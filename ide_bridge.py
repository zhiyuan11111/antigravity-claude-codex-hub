#!/usr/bin/env python3
"""Read-only bridge to local Antigravity IDE conversations (`brain/<id>/transcript.jsonl` + ConversationService).

Allows the 3-AI Collaboration Hub to:
1. Discover local Antigravity IDE conversations (via official ConversationService when available,
   with zero-config disk fallback scanning ~/.gemini/antigravity/brain/*).
2. Incrementally parse clean dialogue turns (USER_INPUT + PLANNER_RESPONSE with model & token metrics)
   from `transcript.jsonl` without duplicating low-level tool noise.
3. Optionally create a new native IDE conversation via official `ConversationService/CreateConversation`.
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import threading
import time
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request

from hub_store import ide_wake_marker


BRAIN_ROOT = Path.home() / ".gemini" / "antigravity" / "brain"
_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", re.IGNORECASE)
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_BG_TASK_ID_RE = re.compile(r"with task id:\s*([^\s\r\n]+)", re.IGNORECASE)
_BG_TASK_DESC_RE = re.compile(r"Task Description:\s*([^\r\n]+)", re.IGNORECASE)
_BG_TASK_DONE_RE = re.compile(
    r'Task id\s+"([^"]+)"\s+(?:finished|failed|exited|cancelled|canceled|stopped)',
    re.IGNORECASE,
)
_BG_MSG_SENDER_RE = re.compile(r"\[Message\][^\n]*?sender=([^\s]+)", re.IGNORECASE)
_BG_TIMER_PREFIX_RE = re.compile(r"^(?:Timer|Cron)\s*:", re.IGNORECASE)
_PBTXT_TITLE_RE = re.compile(r'\btitle\s*:\s*"((?:[^"\\]|\\.)*)"')
_PBTXT_OCT_RE = re.compile(r"\\([0-7]{3})")
_TURN_ACTIVE_STALE_SEC = 360.0
_BG_TASK_STALE_SEC = 900.0


def _decode_pbtxt_string(raw: str) -> str:
    """Decode protobuf text-format string literal (UTF-8 literal or C/octal escapes)."""
    if not raw:
        return ""
    if "\\" not in raw:
        return raw.strip()
    buf = bytearray()
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if "0" <= nxt <= "7":
                end = min(n, i + 4)
                oct_digits = raw[i + 1 : end]
                m = re.match(r"^[0-7]{1,3}", oct_digits)
                if m:
                    buf.append(int(m.group(0), 8) & 0xFF)
                    i += 1 + len(m.group(0))
                    continue
            esc_map = {"n": b"\n", "r": b"\r", "t": b"\t", '"': b'"', "'": b"'", "\\": b"\\"}
            if nxt in esc_map:
                buf.extend(esc_map[nxt])
                i += 2
                continue
        buf.extend(ch.encode("utf-8"))
        i += 1
    return buf.decode("utf-8", errors="replace").strip()


def _parse_iso_ms(raw: Any) -> int:
    if not isinstance(raw, str) or not raw:
        return 0
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return int(datetime.fromisoformat(s).timestamp() * 1000)
    except (ValueError, OverflowError, OSError):
        return 0


def _decode_transcript_step(raw_line: bytes) -> tuple[int | None, dict[str, Any]] | None:
    try:
        obj = json.loads(raw_line.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(obj, dict) or not obj.get("type"):
        return None
    if any(obj.get(key) is not None and not isinstance(obj[key], str)
           for key in ("source", "type", "status", "content", "model", "created_at")):
        return None
    has_index = obj.get("step_index") is not None
    try:
        for key in ("step_index", "input_tokens", "cache_read_tokens", "output_tokens"):
            value = obj.get(key)
            if value is not None and type(value) not in (str, int):
                return None
            obj[key] = max(0, int(value or 0))
    except ValueError:
        return None
    return obj["step_index"] if has_index else None, obj


def _read_turn_start_before_window(path: Path, end: int, first_step: int) -> int:
    """Recover the foreground turn's user timestamp if the display window starts mid-turn."""
    if end <= 0:
        return 0
    fragment = b""
    try:
        with path.open("rb") as fh:
            while end > 0:
                start = max(0, end - 65536)
                fh.seek(start)
                lines = (fh.read(end - start) + fragment).split(b"\n")
                fragment = lines.pop(0) if start else b""
                end = start
                for line in reversed(lines):
                    if not any(tag in line for tag in (b'"USER_INPUT"', b'"PLANNER_RESPONSE"', b'"GENERIC"')):
                        continue
                    step = _decode_transcript_step(line)
                    if step is None:
                        continue
                    index, obj = step
                    if index is not None and first_step >= 0 and index >= first_step:
                        continue
                    if obj["type"] == "USER_INPUT" and obj.get("source") == "USER_EXPLICIT":
                        return _parse_iso_ms(obj.get("created_at"))
                    if obj["type"] in ("PLANNER_RESPONSE", "GENERIC") and obj.get("status") in ("ERROR", "CANCELED"):
                        return 0
                    if obj["type"] == "PLANNER_RESPONSE" and obj.get("status") == "DONE" and not obj.get("tool_calls"):
                        return 0
    except OSError:
        pass
    return 0


_HUB_CTX_HEADER = "[多端协同台上下文 · 频道"
_HUB_CTX_USER_MARKER = "\n[用户指令]\n"


def _strip_hub_context_wrapper(text: str) -> str:
    if not text:
        return ""
    if text.startswith(_HUB_CTX_HEADER):
        idx = text.find(_HUB_CTX_USER_MARKER)
        if idx != -1:
            return text[idx + len(_HUB_CTX_USER_MARKER) :].strip()
    return text


def _extract_clean_user_text(raw_content: str) -> str:
    if not raw_content:
        return ""
    m = _USER_REQ_RE.search(raw_content)
    if m:
        return _strip_hub_context_wrapper(m.group(1).strip())
    # Strip trailing <ADDITIONAL_METADATA> block if present without <USER_REQUEST>
    idx = raw_content.find("<ADDITIONAL_METADATA>")
    if idx != -1:
        raw_content = raw_content[:idx]
    return _strip_hub_context_wrapper(raw_content.strip())


def _call_conversation_service(method: str, body: dict[str, Any], timeout: float = 3.5) -> dict[str, Any] | None:
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not csrf:
        return None
    url = f"http://{addr}/product.v1.ConversationService/{method}"
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib_request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
    )
    try:
        with urllib_request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
    except (urllib_error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return None


class IdeConversationBridge:
    """Thread-safe cached reader for local Antigravity IDE conversations."""

    def __init__(self, brain_root: Path | None = None) -> None:
        self._brain_root = brain_root or BRAIN_ROOT
        self._ag_root = self._brain_root.parent
        self._lock = threading.RLock()
        self._list_cache: tuple[float, list[dict[str, Any]]] = (0.0, [])
        self._rpc_backoff_until: float = 0.0
        self._transcript_cache: dict[tuple[str, int], tuple[int, int, list[dict[str, Any]], dict[str, Any]]] = {}
        self._title_cache: dict[str, str] = {}
        self._ann_title_cache: dict[str, tuple[int, int, str]] = {}
        self._summary_titles_cache: tuple[float, dict[str, str]] = (0.0, {})
        self._fg_conv_cache: tuple[float, str] = (0.0, "")

    def get_current_env_conv_id(self) -> str:
        return os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()

    def _transcript_path(self, conv_id: str) -> Path:
        return self._brain_root / conv_id / ".system_generated" / "logs" / "transcript.jsonl"

    def _read_annotation_title(self, conv_id: str) -> str:
        """Read user-set / official Antigravity title from `annotations/<cid>.pbtxt`."""
        ann_path = self._ag_root / "annotations" / f"{conv_id}.pbtxt"
        try:
            st = ann_path.stat()
            mtime_ns, size = st.st_mtime_ns, st.st_size
        except OSError:
            with self._lock:
                self._ann_title_cache.pop(conv_id, None)
            return ""
        with self._lock:
            cached = self._ann_title_cache.get(conv_id)
            if cached and cached[0] == mtime_ns and cached[1] == size:
                return cached[2]
        title = ""
        try:
            raw = ann_path.read_text(encoding="utf-8", errors="replace")
            m = _PBTXT_TITLE_RE.search(raw)
            if m:
                title = " ".join(_decode_pbtxt_string(m.group(1)).split())[:64]
        except OSError:
            title = ""
        with self._lock:
            self._ann_title_cache[conv_id] = (mtime_ns, size, title)
        return title

    def _read_summary_db_titles(self, force: bool = False) -> dict[str, str]:
        """Read official Antigravity conversation titles from `conversation_summaries.db` (read-only)."""
        now_m = time.monotonic()
        with self._lock:
            ts, cached = self._summary_titles_cache
            if not force and (now_m - ts) < 5.0 and cached:
                return cached
        db_path = self._ag_root / "conversation_summaries.db"
        if not db_path.is_file():
            return {}
        out: dict[str, str] = {}
        try:
            uri = f"file:{db_path.as_posix()}?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.6)) as conn:
                for cid, title, preview in conn.execute(
                    "SELECT conversation_id, title, preview FROM conversation_summaries"
                ):
                    cid_s = str(cid or "").strip()
                    if not cid_s:
                        continue
                    t = " ".join(str(title or "").split())[:64]
                    if not t:
                        t = " ".join(str(preview or "").split())[:64]
                    if t:
                        out[cid_s] = t
        except (sqlite3.Error, OSError):
            with self._lock:
                return self._summary_titles_cache[1]
        with self._lock:
            self._summary_titles_cache = (time.monotonic(), out)
        return out

    def _guess_disk_title(self, conv_id: str, tp: Path) -> str:
        # 1) User-renamed / official sidebar annotation (`annotations/<cid>.pbtxt`)
        ann_title = self._read_annotation_title(conv_id)
        if ann_title:
            return ann_title
        # 2) Official Antigravity SQLite summary title (`conversation_summaries.db`)
        sum_title = self._read_summary_db_titles().get(conv_id, "")
        if sum_title:
            return sum_title
        # 3) Cached title from RPC or earlier transcript parse
        with self._lock:
            cached = self._title_cache.get(conv_id)
            if cached:
                return cached
        # 4) Last-resort fallback: first explicit USER_INPUT in transcript.jsonl
        title = ""
        try:
            with tp.open("rb") as fh:
                chunk = fh.read(65536).decode("utf-8", errors="replace")
            for line in chunk.splitlines():
                if '"USER_INPUT"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict) and obj.get("source") == "USER_EXPLICIT" and obj.get("type") == "USER_INPUT":
                    content = obj.get("content")
                    txt = _extract_clean_user_text(content) if isinstance(content, str) else ""
                    if txt:
                        title = " ".join(txt.split())[:42]
                        break
        except OSError:
            pass
        if not title:
            title = f"IDE 对话 {conv_id[:8]}"
        with self._lock:
            self._title_cache[conv_id] = title
        return title

    def list_conversations(self, limit: int = 25, force: bool = False) -> list[dict[str, Any]]:
        if os.environ.get("COLLAB_DESKTOP_HOME") and not force:
            return []
        now_m = time.monotonic()
        with self._lock:
            ts, cached = self._list_cache
            if not force and now_m - ts < 3.0 and cached:
                return list(cached[:limit])

        by_id: dict[str, dict[str, Any]] = {}

        # 1) Prefer official ConversationService when LS env is present (with backoff on timeout/failure)
        rpc = None
        if force or now_m >= self._rpc_backoff_until:
            rpc = _call_conversation_service("ListConversations", {"pageSize": max(20, limit), "includeArchived": False}, timeout=1.5)
            if rpc is None and os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip():
                self._rpc_backoff_until = time.monotonic() + 30.0
        if rpc and isinstance(rpc.get("conversations"), list):
            for c in rpc["conversations"]:
                if not isinstance(c, dict):
                    continue
                cid = str(c.get("id") or "").strip()
                if not cid:
                    continue
                ann = c.get("annotations") if isinstance(c.get("annotations"), dict) else {}
                st = c.get("state") if isinstance(c.get("state"), dict) else {}
                title = str(ann.get("title") or st.get("summary") or "").strip() or f"IDE 对话 {cid[:8]}"
                upd_ms = _parse_iso_ms(st.get("updateTime"))
                run_state = str(st.get("runState") or "RUN_STATE_IDLE")
                by_id[cid] = {
                    "conversationId": cid,
                    "title": title,
                    "runState": run_state,
                    "running": run_state == "RUN_STATE_RUNNING",
                    "fromRpc": True,
                    "updatedAtMs": upd_ms,
                    "source": "ide",
                }
                with self._lock:
                    self._title_cache[cid] = title

        # 2) Augment / fallback via ~/.gemini/antigravity/brain/* transcript scan
        if self._brain_root.is_dir():
            disk_entries: list[tuple[float, str, Path]] = []
            try:
                for entry in self._brain_root.iterdir():
                    if not entry.is_dir() or not _UUID_RE.match(entry.name):
                        continue
                    tp = entry / ".system_generated" / "logs" / "transcript.jsonl"
                    if not tp.is_file():
                        continue
                    try:
                        st_info = tp.stat()
                        disk_entries.append((st_info.st_mtime, entry.name, tp))
                    except OSError:
                        continue
            except OSError:
                pass

            disk_entries.sort(key=lambda x: x[0], reverse=True)
            for mtime, cid, tp in disk_entries[: max(30, limit)]:
                upd_ms = int(mtime * 1000)
                if cid in by_id:
                    if upd_ms > int(by_id[cid].get("updatedAtMs") or 0):
                        by_id[cid]["updatedAtMs"] = upd_ms
                    continue
                title = self._guess_disk_title(cid, tp)
                by_id[cid] = {
                    "conversationId": cid,
                    "title": title,
                    "runState": "RUN_STATE_IDLE",
                    "running": False,
                    "fromRpc": False,
                    "updatedAtMs": upd_ms,
                    "source": "ide",
                }

        items = sorted(by_id.values(), key=lambda x: int(x.get("updatedAtMs") or 0), reverse=True)
        with self._lock:
            self._list_cache = (time.monotonic(), items)
        return items[:limit]

    def get_conversation_status(self, conv_id: str) -> dict[str, Any]:
        cid = (conv_id or "").strip()
        if not cid:
            return {
                "conversationId": "",
                "exists": False,
                "running": False,
                "activeStartedAtMs": 0,
                "title": "",
                "model": "",
                "contextTokens": 0,
            }
        convs = self.list_conversations(limit=40)
        found = next((c for c in convs if c["conversationId"] == cid), None)
        _, meta = self.read_transcript_items(cid, limit=40)
        if found and found.get("fromRpc"):
            running = bool(found.get("running")) or bool(meta.get("hasActiveBgTask"))
        else:
            running = bool(meta.get("running"))
        updated_ms = int((found or {}).get("updatedAtMs") or meta.get("updatedAtMs") or 0)
        active_started_ms = int(
            meta.get("activeStartedAtMs") or meta.get("transcriptTurnStartedAtMs") or 0
        ) if running else 0
        title = (found.get("title") if found else "") or meta.get("title") or f"IDE 对话 {cid[:8]}"
        return {
            "conversationId": cid,
            "exists": bool(found or meta.get("exists")),
            "running": running,
            "activeStartedAtMs": active_started_ms,
            "title": title,
            "model": str(meta.get("lastModel") or ""),
            "contextTokens": int(meta.get("contextTokens") or 0),
            "updatedAtMs": updated_ms,
        }

    def _evaluate_live_running(
        self,
        cid: str,
        raw_meta: dict[str, Any],
    ) -> dict[str, Any]:
        """Recompute live running/activeStartedAtMs from cached transcript state using current wall clock."""
        out = dict(raw_meta)
        now_s = time.time()
        turn_activity_ms = int(raw_meta["_turnActivityMs"])
        turn_started_ms = int(raw_meta["_activeTurnStartedMs"])
        turn_running = bool(raw_meta["_turnActive"]) and 0 < turn_activity_ms and (
            now_s - turn_activity_ms / 1000 <= _TURN_ACTIVE_STALE_SEC
        )
        bg_starts: list[int] = []
        tasks_dir = self._brain_root / cid / ".system_generated" / "tasks"
        for tid, (started_ms, activity_ms) in raw_meta["_activeBgTasks"].items():
            short_tid = tid.rsplit("/", 1)[-1]
            latest_s = activity_ms / 1000
            if short_tid:
                try:
                    latest_s = max(latest_s, (tasks_dir / f"{short_tid}.log").stat().st_mtime)
                except OSError:
                    pass
            if now_s - latest_s <= _BG_TASK_STALE_SEC:
                bg_starts.append(started_ms)
        out["running"] = turn_running or bool(bg_starts)
        out["hasActiveBgTask"] = bool(bg_starts)
        # The transcript's start remains valid when RPC still reports this turn running.
        out["transcriptTurnStartedAtMs"] = turn_started_ms if raw_meta["_turnActive"] else 0
        out["activeStartedAtMs"] = (
            turn_started_ms if turn_running else min((ts for ts in bg_starts if ts > 0), default=0)
        )
        for key in ("_turnActive", "_activeBgTasks", "_activeTurnStartedMs", "_turnActivityMs"):
            out.pop(key, None)
        return out

    def read_transcript_items(
        self,
        conv_id: str,
        limit: int = 50,
        max_tail_bytes: int = 768_000,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Read clean USER_INPUT and PLANNER_RESPONSE turns from an IDE conversation's transcript.jsonl."""
        cid = (conv_id or "").strip()
        if not cid:
            return [], {"exists": False}
        tp = self._transcript_path(cid)
        if not tp.is_file():
            return [], {"exists": False}
        try:
            st = tp.stat()
            mtime_ns, size = st.st_mtime_ns, st.st_size
        except OSError:
            return [], {"exists": False}

        max_tail_bytes = max(1, max_tail_bytes)
        cache_key = (cid, max_tail_bytes)
        with self._lock:
            cached = self._transcript_cache.get(cache_key)
            if cached and cached[0] == mtime_ns and cached[1] == size:
                live_meta = self._evaluate_live_running(cid, cached[3])
                live_meta["title"] = self._guess_disk_title(cid, tp)
                return list(cached[2][-limit:]), live_meta

        # Keep the surviving event branch, including tool state updates with no chat text.
        records: list[tuple[int, int, dict[str, Any]]] = []
        max_step = -1
        try:
            with tp.open("rb") as fh:
                offset = max(0, size - max_tail_bytes)
                if offset:
                    fh.seek(offset - 1)
                    if fh.read(1) != b"\n":
                        fh.readline()
                window_start = fh.tell()
                for raw_line in fh:
                    step = _decode_transcript_step(raw_line)
                    if step is None:
                        continue
                    index, obj = step
                    step_idx = obj["step_index"]
                    indexed = index is not None
                    if indexed:
                        if step_idx < max_step:
                            while records and records[-1][0] >= step_idx:
                                records.pop()
                        max_step = step_idx
                    records.append((max_step, step_idx, obj))
        except OSError:
            return [], {"exists": False}

        items: list[dict[str, Any]] = []
        last_model = ""
        last_ctx_tokens = 0
        turn_active = False
        turn_started_ms = 0
        turn_activity_ms = 0
        can_extend_start = True
        active_bg_tasks: dict[str, tuple[int, int]] = {}
        daemon_cmd_prefixes: set[str] = set()

        def note_turn_activity(ts_ms: int, *, new_turn: bool = False) -> None:
            nonlocal turn_active, turn_started_ms, turn_activity_ms
            if new_turn or not turn_active:
                turn_started_ms = ts_ms
                turn_activity_ms = 0
            elif turn_started_ms <= 0:
                turn_started_ms = ts_ms
            turn_active = True
            turn_activity_ms = max(turn_activity_ms, ts_ms)

        for _, step_idx, obj in records:
            step_type = obj["type"]
            status = obj.get("status") or ""
            source = obj.get("source") or ""
            ts_ms = _parse_iso_ms(obj.get("created_at"))
            content = (obj.get("content") or "").strip()
            item: dict[str, Any] | None = None
            if source == "USER_EXPLICIT" and step_type == "USER_INPUT":
                note_turn_activity(ts_ms, new_turn=True)
                can_extend_start = False
                text = _extract_clean_user_text(content)
                if text:
                    item = {
                        "kind": "user", "sender": "panel", "senderName": "我 (IDE)",
                        "title": "我 (IDE)", "text": text,
                    }
            elif step_type in ("SYSTEM_MESSAGE", "CHECKPOINT", "GENERIC"):
                for match in _BG_TASK_DONE_RE.finditer(content):
                    active_bg_tasks.pop(match.group(1).strip(), None)
                for match in _BG_MSG_SENDER_RE.finditer(content):
                    tid = match.group(1).strip()
                    if tid in active_bg_tasks:
                        start, activity = active_bg_tasks[tid]
                        active_bg_tasks[tid] = (start, max(activity, ts_ms))
                if step_type == "GENERIC":
                    if status in ("CANCELED", "ERROR"):
                        turn_active = False
                        can_extend_start = False
                        active_bg_tasks.clear()
                    elif status == "RUNNING":
                        match = _BG_TASK_ID_RE.search(content)
                        if match:
                            tid = match.group(1).strip()
                            desc_match = _BG_TASK_DESC_RE.search(content)
                            desc = desc_match.group(1).strip() if desc_match else ""
                            if not _BG_TIMER_PREFIX_RE.match(desc) and not any(
                                desc.startswith(prefix) for prefix in daemon_cmd_prefixes
                            ):
                                start, activity = active_bg_tasks.get(tid, (ts_ms, 0))
                                active_bg_tasks[tid] = (start or ts_ms, max(activity, ts_ms))
                        else:
                            note_turn_activity(ts_ms)
                    elif turn_active:
                        note_turn_activity(ts_ms)
            elif source == "MODEL" and step_type == "PLANNER_RESPONSE":
                calls = obj.get("tool_calls")
                tools = [call for call in calls if isinstance(call, dict)] if isinstance(calls, list) else []
                if status in ("CANCELED", "ERROR"):
                    turn_active = False
                    can_extend_start = False
                    active_bg_tasks.clear()
                else:
                    for call in tools:
                        name = call.get("name")
                        args = call.get("args") if isinstance(call.get("args"), dict) else {}
                        if name == "run_command" and str(args.get("IsDaemon")).strip('"').lower() == "true":
                            command = str(args.get("CommandLine") or "").strip().strip('"')
                            if command:
                                daemon_cmd_prefixes.add(command.splitlines()[0].strip()[:64])
                        elif name == "manage_task" and str(args.get("Action") or "").strip('"').lower() == "kill":
                            active_bg_tasks.pop(str(args.get("TaskId") or "").strip('"'), None)
                    if tools and all(call.get("name") == "ask_question" for call in tools):
                        turn_active = False
                        can_extend_start = False
                    elif status == "RUNNING" or tools:
                        note_turn_activity(ts_ms)
                    elif status == "DONE":
                        turn_active = False
                        can_extend_start = False

                model = (obj.get("model") or "").strip()
                last_model = model or last_model
                inp = obj["input_tokens"]
                cached_input = obj["cache_read_tokens"]
                output = obj["output_tokens"]
                gross_in = inp + cached_input
                last_ctx_tokens = gross_in or last_ctx_tokens
                if content:
                    item = {
                        "kind": "assistant", "sender": "antigravity", "senderName": "Antigravity",
                        "title": "Antigravity (IDE)", "text": content,
                        "turnUsage": {
                            "provider": "antigravity", "model": last_model,
                            "totalTokens": gross_in + output, "inputTokens": gross_in,
                            "uncachedInputTokens": inp, "cachedInputTokens": cached_input, "outputTokens": output,
                            "cacheHitPct": round(cached_input / gross_in * 100, 1) if gross_in else 0.0,
                            "tokPerSec": 0.0,
                        } if gross_in or output or model else None,
                    }
                    # Second-level IDE timestamps sort after same-second hub dispatch messages.
                    if ts_ms > 0 and ts_ms % 1000 == 0:
                        ts_ms += 999
            if item is not None:
                key = f"ide:{cid[:8]}:{step_idx}"
                if items and items[-1]["key"] == key and step_idx > 0:
                    items.pop()
                items.append({**item, "key": key, "meta": f"IDE #{step_idx}", "tsMs": ts_ms, "fromIde": True})

        if turn_active and can_extend_start and window_start:
            first_step = next((idx for idx, _, _ in records if idx >= 0), -1)
            turn_started_ms = _read_turn_start_before_window(tp, window_start, first_step) or turn_started_ms

        raw_meta_cache = {
            "exists": True,
            "lastModel": last_model,
            "contextTokens": last_ctx_tokens,
            "updatedAtMs": int(mtime_ns // 1_000_000),
            "title": self._guess_disk_title(cid, tp),
            "_turnActive": turn_active,
            "_activeBgTasks": active_bg_tasks,
            "_activeTurnStartedMs": turn_started_ms,
            "_turnActivityMs": turn_activity_ms,
        }
        with self._lock:
            self._transcript_cache[cache_key] = (mtime_ns, size, items, raw_meta_cache)
        return items[-limit:], self._evaluate_live_running(cid, raw_meta_cache)

    def create_conversation(self, title: str = "", model: str = "pro", prompt: str = "") -> dict[str, Any]:
        body: dict[str, Any] = {}
        if title.strip():
            body["title"] = title.strip()
        if model.strip():
            body["model"] = model.strip()
        proj_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
        if proj_id:
            body["projectId"] = proj_id
        if prompt.strip():
            body["prompt"] = [{"text": prompt.strip()}]
        rpc = _call_conversation_service("CreateConversation", body, timeout=8.0)
        if not rpc or not isinstance(rpc.get("conversation"), dict):
            raise RuntimeError("当前 MCP 进程未继承 ANTIGRAVITY_LS_ADDRESS，请在 Antigravity IDE 左侧直接点击 + 新建对话后再绑定。")
        conv = rpc["conversation"]
        cid = str(conv.get("id") or "").strip()
        with self._lock:
            self._list_cache = (0.0, [])
        return {"ok": True, "conversationId": cid, "conversation": conv}

    def detect_recent_user_input(
        self,
        text_snippet: str,
        since_ms: int = 0,
        wait_sec: float = 2.8,
        *,
        target_ide_cid: str = "",
        wake_id: str = "",
    ) -> dict[str, Any]:
        """Ground-truth detection: find which IDE conversation actually received a recent `app.sendMessage` text."""
        needle = " ".join(_strip_hub_context_wrapper(text_snippet or "").split())
        marker = ide_wake_marker(wake_id) if wake_id else ""
        if (not needle and not marker) or (wake_id and not target_ide_cid) or not self._brain_root.is_dir():
            return {"matched": False, "conversationId": "", "title": ""}
        cutoff_ms = (int(since_ms) - 8000) if since_ms > 0 else (int(time.time() * 1000) - 20000)
        deadline = time.monotonic() + max(0.0, min(float(wait_sec), 5.0))

        while True:
            candidates: list[tuple[float, str, Path]] = []
            try:
                for entry in self._brain_root.iterdir():
                    if not entry.is_dir() or not _UUID_RE.match(entry.name):
                        continue
                    if target_ide_cid and entry.name != target_ide_cid:
                        continue
                    tp = entry / ".system_generated" / "logs" / "transcript.jsonl"
                    if not tp.is_file():
                        continue
                    try:
                        mt = tp.stat().st_mtime
                        if int(mt * 1000) >= cutoff_ms:
                            candidates.append((mt, entry.name, tp))
                    except OSError:
                        continue
            except OSError:
                pass

            candidates.sort(key=lambda x: x[0], reverse=True)
            for _, cid, tp in candidates[:8]:
                try:
                    size = tp.stat().st_size
                    with tp.open("rb") as fh:
                        if size > 262144:
                            fh.seek(size - 262144)
                            fh.readline()
                        raw = fh.read().decode("utf-8", errors="replace")
                    for line in reversed(raw.splitlines()):
                        if '"USER_INPUT"' not in line:
                            continue
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(obj, dict) or obj.get("type") != "USER_INPUT":
                            continue
                        ts_ms = _parse_iso_ms(obj.get("created_at"))
                        if not marker and (ts_ms <= 0 or ts_ms < cutoff_ms):
                            continue
                        if marker and ts_ms > 0 and ts_ms < cutoff_ms:
                            continue
                        clean = _extract_clean_user_text(str(obj.get("content") or ""))
                        matched = (
                            clean.split("\n", 1)[0].strip() == marker
                            if marker else " ".join(clean.split()) == needle
                        )
                        if matched:
                            convs = self.list_conversations(limit=30)
                            found = next((c for c in convs if c["conversationId"] == cid), None)
                            title = (found.get("title") if found else "") or self._guess_disk_title(cid, tp)
                            return {
                                "matched": True,
                                "conversationId": cid,
                                "title": title,
                                "tsMs": ts_ms,
                            }
                except OSError:
                    continue

            if time.monotonic() >= deadline:
                break
            time.sleep(0.25)

        return {"matched": False, "conversationId": "", "title": ""}

    @staticmethod
    def _match_header_texts_to_conv(
        texts: list[str],
        candidates: list[tuple[str, str]],
    ) -> str:
        """Match visible header/title text strings against (cid, title) pairs, preferring longest exact match."""
        norm_texts = [" ".join(t.split()).strip() for t in texts if isinstance(t, str) and t.strip()]
        if not norm_texts or not candidates:
            return ""
        # Sort candidates by title length descending so more specific titles win.
        ordered = sorted(
            [(cid, " ".join(title.split()).strip()) for cid, title in candidates if cid and title and len(title.strip()) >= 2],
            key=lambda x: len(x[1]),
            reverse=True,
        )
        for cid, title in ordered:
            t_low = title.lower()
            for raw in norm_texts:
                r_low = raw.lower()
                if r_low == t_low or t_low in r_low:
                    return cid
                # Handle breadcrumb format like "Workspace / Conversation Title"
                if "/" in raw:
                    tail = raw.rsplit("/", 1)[-1].strip()
                    tail_low = tail.lower()
                    if tail_low and (tail_low == t_low or t_low in tail_low):
                        return cid
                    if len(tail_low) >= 8 and tail_low.endswith(("...", "…")):
                        pref = tail_low.rstrip(".…").strip()
                        if len(pref) >= 6 and t_low.startswith(pref):
                            return cid
                if len(r_low) >= 8 and r_low.endswith(("...", "…")):
                    pref = r_low.rstrip(".…").strip()
                    if len(pref) >= 6 and t_low.startswith(pref):
                        return cid
        return ""

    @staticmethod
    def _read_windows_antigravity_titles() -> list[str]:
        """Fast (<1ms) Win32 read-only scan of foreground & visible Antigravity window titles."""
        if os.name != "nt":
            return []
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=False)
            titles: list[str] = []

            def _get_title(hwnd: int) -> str:
                if not hwnd:
                    return ""
                n = user32.GetWindowTextLengthW(hwnd)
                if n <= 0 or n > 512:
                    return ""
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                return buf.value.strip()

            fg = user32.GetForegroundWindow()
            fg_title = _get_title(fg)
            if fg_title:
                titles.append(fg_title)

            WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

            def _cb(hwnd: int, _lp: int) -> bool:
                if hwnd != fg and user32.IsWindowVisible(hwnd):
                    t = _get_title(hwnd)
                    if t and "antigravity" in t.lower():
                        titles.append(t)
                return True

            user32.EnumWindows(WNDENUMPROC(_cb), 0)
            return titles
        except Exception:
            return []

    @staticmethod
    def _read_windows_antigravity_header_texts() -> list[str]:
        """Read-only Windows UIA scan pruned strictly to the top conversation header strip (~60-140ms)."""
        if os.name != "nt":
            return []
        ps_script = r"""
$ErrorActionPreference = 'SilentlyContinue'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class AgWin {
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);
}
"@
$hwnd = [AgWin]::GetForegroundWindow()
$useHwnd = [IntPtr]::Zero
if ($hwnd -ne [IntPtr]::Zero) {
  $fgPid = [uint32]0
  [void][AgWin]::GetWindowThreadProcessId($hwnd, [ref]$fgPid)
  $fgProc = Get-Process -Id $fgPid -ErrorAction SilentlyContinue
  if ($fgProc -and ($fgProc.ProcessName -match 'antigravity|electron')) {
    $useHwnd = $hwnd
  }
}
if ($useHwnd -eq [IntPtr]::Zero) {
  $agProc = Get-Process | Where-Object { $_.MainWindowHandle -ne 0 -and ($_.ProcessName -match 'antigravity' -or $_.MainWindowTitle -match 'Antigravity') } | Select-Object -First 1
  if ($agProc) { $useHwnd = $agProc.MainWindowHandle }
}
if ($useHwnd -eq [IntPtr]::Zero) { exit 0 }
$root = [System.Windows.Automation.AutomationElement]::FromHandle($useHwnd)
if (-not $root) { exit 0 }
$wr = $root.Current.BoundingRectangle
if ($wr.IsEmpty -or $wr.Width -lt 200 -or $wr.Height -lt 200) { exit 0 }
$minY = $wr.Top + 16
$maxY = $wr.Top + 112
$minX = $wr.Left + 36
$maxX = $wr.Left + ($wr.Width * 0.72)
$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$q = New-Object System.Collections.Generic.Queue[object]
$q.Enqueue(@($root, 0))
$visited = 0
$seen = New-Object System.Collections.Generic.HashSet[string]
$results = New-Object System.Collections.Generic.List[string]
while ($q.Count -gt 0 -and $visited -lt 450) {
  $pair = $q.Dequeue()
  $el = $pair[0]
  $depth = [int]$pair[1]
  $visited++
  $r = $el.Current.BoundingRectangle
  $hasRect = (-not $r.IsEmpty) -and ($r.Width -gt 0) -and ($r.Height -gt 0)
  if ($depth -gt 0 -and $hasRect) {
    if ($r.Top -gt ($maxY + 24) -or $r.Bottom -lt ($minY - 24) -or $r.Left -gt ($maxX + 48)) {
      continue
    }
    if ($r.Top -ge ($minY - 6) -and $r.Top -le $maxY -and $r.Left -ge $minX -and $r.Left -le $maxX -and $r.Height -le 70) {
      $nm = $el.Current.Name
      if ($nm) {
        $nm = $nm.Trim()
        if ($nm.Length -ge 2 -and $nm.Length -le 180 -and $seen.Add($nm)) {
          $results.Add($nm)
        }
      }
    }
  }
  if ($depth -lt 18) {
    $child = $walker.GetFirstChild($el)
    while ($child -ne $null) {
      $q.Enqueue(@($child, $depth + 1))
      $child = $walker.GetNextSibling($child)
    }
  }
}
$results | ConvertTo-Json -Compress
"""
        try:
            run_kwargs: dict[str, Any] = {
                "capture_output": True,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "timeout": 1.6,
            }
            if os.name == "nt":
                run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                si.wShowWindow = 0
                run_kwargs["startupinfo"] = si
            res = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-WindowStyle",
                    "Hidden",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-Command",
                    ps_script,
                ],
                **run_kwargs,
            )
            raw = (res.stdout or "").strip()
            if not raw:
                return []
            parsed = json.loads(raw)
            if isinstance(parsed, str):
                return [parsed]
            if isinstance(parsed, list):
                return [str(x) for x in parsed if isinstance(x, str) and x.strip()]
            return []
        except Exception:
            return []

    def detect_foreground_conversation_id(
        self,
        candidate_convs: list[tuple[str, str]],
        cache_ttl_sec: float = 1.5,
    ) -> str:
        """Best-effort read-only detection of the currently visible Antigravity IDE conversation."""
        if not candidate_convs:
            return ""
        now = time.monotonic()
        with self._lock:
            ts, cached_cid = self._fg_conv_cache
            if (now - ts) < cache_ttl_sec:
                if not cached_cid or any(cid == cached_cid for cid, _ in candidate_convs):
                    return cached_cid

        # Tier 1: Ultra-fast (<1ms) Win32 window title match
        win_titles = self._read_windows_antigravity_titles()
        matched = self._match_header_texts_to_conv(win_titles, candidate_convs)

        # Tier 2: Pruned top-header breadcrumb UIA read-only scan
        if not matched and os.name == "nt":
            header_texts = self._read_windows_antigravity_header_texts()
            matched = self._match_header_texts_to_conv(header_texts, candidate_convs)

        with self._lock:
            self._fg_conv_cache = (time.monotonic(), matched)
        return matched
