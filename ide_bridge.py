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

from datetime import datetime
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request


BRAIN_ROOT = Path.home() / ".gemini" / "antigravity" / "brain"
_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", re.IGNORECASE)
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


def _parse_iso_ms(raw: Any) -> int:
    if not isinstance(raw, str) or not raw:
        return 0
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return int(datetime.fromisoformat(s).timestamp() * 1000)
    except ValueError:
        return 0


def _extract_clean_user_text(raw_content: str) -> str:
    if not raw_content:
        return ""
    m = _USER_REQ_RE.search(raw_content)
    if m:
        return m.group(1).strip()
    # Strip trailing <ADDITIONAL_METADATA> block if present without <USER_REQUEST>
    idx = raw_content.find("<ADDITIONAL_METADATA>")
    if idx != -1:
        raw_content = raw_content[:idx]
    return raw_content.strip()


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
        self._lock = threading.RLock()
        self._list_cache: tuple[float, list[dict[str, Any]]] = (0.0, [])
        self._transcript_cache: dict[str, tuple[int, int, list[dict[str, Any]], dict[str, Any]]] = {}
        self._title_cache: dict[str, str] = {}

    def get_current_env_conv_id(self) -> str:
        return os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()

    def _transcript_path(self, conv_id: str) -> Path:
        return self._brain_root / conv_id / ".system_generated" / "logs" / "transcript.jsonl"

    def _guess_disk_title(self, conv_id: str, tp: Path) -> str:
        with self._lock:
            cached = self._title_cache.get(conv_id)
            if cached:
                return cached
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
                if obj.get("source") == "USER_EXPLICIT" and obj.get("type") == "USER_INPUT":
                    txt = _extract_clean_user_text(str(obj.get("content") or ""))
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
        now_m = time.monotonic()
        with self._lock:
            ts, cached = self._list_cache
            if not force and now_m - ts < 3.0 and cached:
                return list(cached[:limit])

        by_id: dict[str, dict[str, Any]] = {}

        # 1) Prefer official ConversationService when LS env is present
        rpc = _call_conversation_service("ListConversations", {"pageSize": max(20, limit), "includeArchived": False})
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
                    "updatedAtMs": upd_ms,
                    "source": "ide",
                }

        items = sorted(by_id.values(), key=lambda x: int(x.get("updatedAtMs") or 0), reverse=True)
        with self._lock:
            self._list_cache = (now_m, items)
        return items[:limit]

    def get_conversation_status(self, conv_id: str) -> dict[str, Any]:
        cid = (conv_id or "").strip()
        if not cid:
            return {"conversationId": "", "exists": False, "running": False, "title": "", "model": "", "contextTokens": 0}
        convs = self.list_conversations(limit=40)
        found = next((c for c in convs if c["conversationId"] == cid), None)
        _, meta = self.read_transcript_items(cid, limit=40)
        running = bool(found.get("running")) if found else bool(meta.get("running"))
        title = (found.get("title") if found else "") or meta.get("title") or f"IDE 对话 {cid[:8]}"
        return {
            "conversationId": cid,
            "exists": bool(found or meta.get("exists")),
            "running": running,
            "title": title,
            "model": str(meta.get("lastModel") or ""),
            "contextTokens": int(meta.get("contextTokens") or 0),
            "updatedAtMs": int((found or {}).get("updatedAtMs") or meta.get("updatedAtMs") or 0),
        }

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

        with self._lock:
            cached = self._transcript_cache.get(cid)
            if cached and cached[0] == mtime_ns and cached[1] == size:
                return list(cached[2][-limit:]), dict(cached[3])

        items: list[dict[str, Any]] = []
        last_model = ""
        last_ctx_tokens = 0
        last_running = False
        short_id = cid[:8]
        try:
            with tp.open("rb") as fh:
                if size > max_tail_bytes:
                    fh.seek(size - max_tail_bytes)
                    fh.readline()  # discard partial first line
                raw_text = fh.read().decode("utf-8", errors="replace")
            for raw_line in raw_text.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                if '"USER_INPUT"' not in line and '"PLANNER_RESPONSE"' not in line and '"RUNNING"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                src = str(obj.get("source") or "")
                typ = str(obj.get("type") or "")
                status = str(obj.get("status") or "")
                step_idx = int(obj.get("step_index") or 0)
                ts_ms = _parse_iso_ms(obj.get("created_at"))
                if status == "RUNNING":
                    last_running = True
                elif status == "DONE" and typ == "PLANNER_RESPONSE":
                    last_running = False

                if src == "USER_EXPLICIT" and typ == "USER_INPUT":
                    txt = _extract_clean_user_text(str(obj.get("content") or ""))
                    if not txt:
                        continue
                    items.append(
                        {
                            "key": f"ide:{short_id}:{step_idx}",
                            "kind": "user",
                            "sender": "panel",
                            "senderName": "我 (IDE)",
                            "title": "我 (IDE)",
                            "meta": f"IDE #{step_idx}",
                            "tsMs": ts_ms,
                            "text": txt,
                            "fromIde": True,
                        }
                    )
                elif src == "MODEL" and typ == "PLANNER_RESPONSE":
                    content = str(obj.get("content") or "").strip()
                    model = str(obj.get("model") or "").strip()
                    if model:
                        last_model = model
                    inp = int(obj.get("input_tokens") or 0)
                    cache_rd = int(obj.get("cache_read_tokens") or 0)
                    out_tok = int(obj.get("output_tokens") or 0)
                    gross_in = inp + cache_rd
                    tot = gross_in + out_tok
                    if gross_in > 0:
                        last_ctx_tokens = gross_in
                    if not content:
                        continue
                    usage: dict[str, Any] | None = None
                    if tot > 0 or model:
                        usage = {
                            "provider": "antigravity",
                            "model": model or last_model,
                            "totalTokens": tot,
                            "inputTokens": gross_in,
                            "uncachedInputTokens": inp,
                            "cachedInputTokens": cache_rd,
                            "outputTokens": out_tok,
                            "cacheHitPct": round(cache_rd / gross_in * 100.0, 1) if gross_in > 0 else 0.0,
                            "tokPerSec": 0.0,
                        }
                    items.append(
                        {
                            "key": f"ide:{short_id}:{step_idx}",
                            "kind": "assistant",
                            "sender": "antigravity",
                            "senderName": "Antigravity",
                            "title": "Antigravity (IDE)",
                            "meta": f"IDE #{step_idx}",
                            "tsMs": ts_ms,
                            "text": content,
                            "fromIde": True,
                            "turnUsage": usage,
                        }
                    )
        except OSError:
            return [], {"exists": False}

        # Only treat as running from disk heuristic if transcript touched within last 45s
        if last_running and (time.time() - (mtime_ns / 1e9)) > 45.0:
            last_running = False

        meta_out = {
            "exists": True,
            "lastModel": last_model,
            "contextTokens": last_ctx_tokens,
            "running": last_running,
            "updatedAtMs": int(mtime_ns // 1_000_000),
            "title": self._guess_disk_title(cid, tp),
        }
        with self._lock:
            self._transcript_cache[cid] = (mtime_ns, size, items, meta_out)
        return items[-limit:], meta_out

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
    ) -> dict[str, Any]:
        """Ground-truth detection: find which IDE conversation actually received a recent `app.sendMessage` text."""
        needle = " ".join((text_snippet or "").split())[:96].strip()
        if not needle or not self._brain_root.is_dir():
            return {"matched": False, "conversationId": "", "title": ""}
        cutoff_ms = (int(since_ms) - 8000) if since_ms > 0 else (int(time.time() * 1000) - 20000)
        deadline = time.monotonic() + max(0.0, min(float(wait_sec), 5.0))

        while True:
            candidates: list[tuple[float, str, Path]] = []
            try:
                for entry in self._brain_root.iterdir():
                    if not entry.is_dir() or not _UUID_RE.match(entry.name):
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
                        if obj.get("type") != "USER_INPUT":
                            continue
                        ts_ms = _parse_iso_ms(obj.get("created_at"))
                        if ts_ms > 0 and ts_ms < cutoff_ms:
                            continue
                        clean = _extract_clean_user_text(str(obj.get("content") or ""))
                        norm_clean = " ".join(clean.split())
                        if not norm_clean:
                            continue
                        if needle in norm_clean or (len(needle) >= 24 and norm_clean.startswith(needle[:24])):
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
