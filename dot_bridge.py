"""OpenAI Dot bridge client (via local dots-bridge MCP Events HTTP API).

Zero external dependencies: uses Python stdlib urllib + tomllib + threading.
Connects codex-app-bridge to a locally running `uezo/dots-bridge` instance
(default http://127.0.0.1:8765) for two-way messaging, live progress updates,
cancellations, and proactive Dot push notifications.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

DEFAULT_DOT_BRIDGE_DIR = Path.home() / ".dots-bridge"
DEFAULT_BRIDGE_URL = "http://127.0.0.1:8765"
DEFAULT_CHANNEL = "default"
DEFAULT_CONSUMER_ID = "codex-app-bridge-hub"
DEFAULT_SSH_TARGET = "user@your-vps-ip"
DEFAULT_SSH_KEY = str(Path.home() / ".ssh" / "id_ed25519")

SUBSCRIPTION_PROMPT_TEMPLATE = (
    '请先调用 dots-bridge 的 get_current_user 检查连接，然后订阅 app.message.created 事件（channel="{channel}"）。\n'
    "这是我的多端协同台应用。请把每条事件的 data.text 当作我发给你的消息处理：\n"
    "- 处理中途如需汇报进展，用 report_progress（带上 data.request_id、纯文本和唯一的 idempotency_key）；\n"
    "- 最终答复务必通过 reply_to_app 发回（带上同一个 data.request_id）；\n"
    "- 仅当更新的请求明确替代未完成请求时才调用 cancel_request；\n"
    "- 完成后请确认订阅是否成功。"
)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _parse_iso_utc(raw: str | None) -> float | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


class DotBridgeManager:
    """Manages two-way communication between HubStore and a local dots-bridge server."""

    def __init__(
        self,
        hub: Any,
        *,
        is_ui_host_fn: Callable[[], bool] | None = None,
        bridge_dir: Path | None = None,
    ) -> None:
        self.hub = hub
        self._is_ui_host_fn = is_ui_host_fn or (lambda: True)
        self._bridge_dir = Path(bridge_dir) if bridge_dir else DEFAULT_DOT_BRIDGE_DIR
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()

        # request_id -> {roomId, taskId, startedAtMs, prompt, steps: [{seq, text, tsMs}]}
        self._pending: dict[str, dict[str, Any]] = {}
        self._cursor: int | None = None
        self._cursor_channel: str = ""
        self._health_cache_ts: float = 0.0
        self._health_cache: dict[str, Any] = {}
        self._last_poll_error: str = ""

        self._poll_thread = threading.Thread(
            target=self._poll_loop,
            name="dot-bridge-poller",
            daemon=True,
        )
        self._poll_thread.start()

    # ── Configuration resolution ──────────────────────────────────────────────

    def _read_bridge_toml(self, toml_path: Path | None = None) -> dict[str, Any]:
        p = toml_path or (self._bridge_dir / "bridge.toml")
        if not p.is_file():
            return {}
        try:
            with p.open("rb") as fh:
                data = tomllib.load(fh)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def get_effective_config(self) -> dict[str, Any]:
        stored = self.hub.get_dot_config() if hasattr(self.hub, "get_dot_config") else {}
        if not isinstance(stored, dict):
            stored = {}
        toml_path_str = str(stored.get("bridgeTomlPath") or "").strip()
        toml_path = Path(toml_path_str) if toml_path_str else (self._bridge_dir / "bridge.toml")
        t = self._read_bridge_toml(toml_path)

        toml_host = str(t.get("host") or "127.0.0.1").strip() or "127.0.0.1"
        toml_port = int(t.get("port") or 8765)
        default_url = f"http://{toml_host}:{toml_port}"

        bridge_url = str(stored.get("bridgeUrl") or "").strip().rstrip("/") or default_url
        public_url = str(stored.get("publicUrl") or "").strip().rstrip("/") or str(t.get("public_base_url") or "").strip().rstrip("/")
        api_key = str(stored.get("apiKey") or "").strip() or str(t.get("api_key") or "").strip()
        channel = str(stored.get("channel") or "").strip() or DEFAULT_CHANNEL
        consumer_id = str(stored.get("consumerId") or "").strip() or DEFAULT_CONSUMER_ID
        ssh_target = str(stored.get("sshTarget") or "").strip() or DEFAULT_SSH_TARGET
        ssh_key = str(stored.get("sshKeyPath") or "").strip() or DEFAULT_SSH_KEY
        default_push_room = str(stored.get("defaultPushRoomId") or "").strip()
        enabled = bool(stored.get("enabled", True))
        gateway_script = self._bridge_dir / "start_dot_gateway.ps1"

        return {
            "enabled": enabled,
            "bridgeUrl": bridge_url,
            "publicUrl": public_url,
            "apiKey": api_key,
            "hasApiKey": bool(api_key),
            "channel": channel,
            "consumerId": consumer_id,
            "sshTarget": ssh_target,
            "sshKeyPath": ssh_key,
            "defaultPushRoomId": default_push_room,
            "bridgeTomlPath": str(toml_path),
            "bridgeTomlExists": toml_path.is_file(),
            "gatewayScriptPath": str(gateway_script),
            "gatewayScriptExists": gateway_script.is_file(),
        }

    def get_public_config(self) -> dict[str, Any]:
        cfg = self.get_effective_config()
        return {
            k: v
            for k, v in cfg.items()
            if k != "apiKey"
        }

    def update_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        if hasattr(self.hub, "set_dot_config"):
            self.hub.set_dot_config(updates)
        with self._lock:
            self._health_cache_ts = 0.0
            self._cursor = None
        self._wake_event.set()
        return self.get_health(force=True)

    # ── Low-level HTTP helpers ────────────────────────────────────────────────

    def _http_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        timeout: float = 2.0,
        auth: bool = True,
        cfg: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        c = cfg or self.get_effective_config()
        url = f"{c['bridgeUrl'].rstrip('/')}{path}"
        headers: dict[str, str] = {"Accept": "application/json"}
        if auth and c.get("apiKey"):
            headers["Authorization"] = f"Bearer {c['apiKey']}"
        data_bytes: bytes | None = None
        if body is not None:
            data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"

        req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method.upper())
        # Bypass any system HTTP proxy for loopback 127.0.0.1 calls.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw) if raw.strip() else {}
                return parsed if isinstance(parsed, dict) else {"data": parsed}
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            raise RuntimeError(f"HTTP {exc.code}: {err_body or exc.reason}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"连接失败: {exc.reason}") from exc

    # ── Health & Subscription Status ──────────────────────────────────────────

    def get_health(self, room_id: str | None = None, *, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            cached = dict(self._health_cache) if self._health_cache else None
            age = now - self._health_cache_ts

        if cached is not None and not force and age < 5.0:
            return self._attach_runtime_fields(cached, room_id)

        cfg = self.get_effective_config()
        pub_cfg = self.get_public_config()
        base: dict[str, Any] = {
            **pub_cfg,
            "configured": bool(cfg["enabled"] and cfg["hasApiKey"] and cfg["bridgeUrl"]),
            "online": False,
            "subscribed": False,
            "ready": False,
            "subscriptions": [],
            "subscriptionsCount": 0,
            "expiresAt": "",
            "expiresInSec": 0,
            "expiringSoon": False,
            "lastError": "",
            "subscriptionPrompt": SUBSCRIPTION_PROMPT_TEMPLATE.format(channel=cfg["channel"]),
        }
        if not cfg["enabled"]:
            base["lastError"] = "已在设置中关闭 Dot 桥接"
        else:
            try:
                self._http_json("GET", "/health", timeout=1.2, auth=False, cfg=cfg)
                base["online"] = True
                if cfg["hasApiKey"]:
                    sub_res = self._http_json("GET", "/api/subscriptions", timeout=1.5, auth=True, cfg=cfg)
                    subs = sub_res.get("subscriptions") if isinstance(sub_res.get("subscriptions"), list) else []
                    base["subscriptions"] = subs
                    base["subscriptionsCount"] = len(subs)
                    matching = [s for s in subs if isinstance(s, dict) and str(s.get("channel") or "") == cfg["channel"]]
                    active_sub = matching[0] if matching else (subs[0] if subs and isinstance(subs[0], dict) else None)
                    if active_sub:
                        exp_str = str(active_sub.get("expires_at") or "")
                        exp_ts = _parse_iso_utc(exp_str)
                        rem_sec = max(0, int(exp_ts - time.time())) if exp_ts else 0
                        base["subscribed"] = (exp_ts is None) or (rem_sec > 0)
                        base["expiresAt"] = exp_str
                        base["expiresInSec"] = rem_sec
                        base["expiringSoon"] = bool(base["subscribed"] and exp_ts is not None and rem_sec < 7200)
                    base["ready"] = bool(base["online"] and base["subscribed"])
                else:
                    base["lastError"] = "未找到 bridge.toml 中的 api_key"
            except Exception as exc:
                base["lastError"] = str(exc)[:200]

        with self._lock:
            self._health_cache = dict(base)
            self._health_cache_ts = time.monotonic()
        return self._attach_runtime_fields(base, room_id)

    def _attach_runtime_fields(self, base: dict[str, Any], room_id: str | None) -> dict[str, Any]:
        out = dict(base)
        with self._lock:
            pending_list = list(self._pending.values())
            if room_id:
                room_pending = [p for p in pending_list if p.get("roomId") == room_id]
            else:
                room_pending = pending_list
            earliest = min((int(p.get("startedAtMs") or 0) for p in room_pending if p.get("startedAtMs")), default=0)
            active_tid = str(room_pending[0].get("taskId") or "") if room_pending else ""
            out["running"] = len(room_pending) > 0
            out["activeTaskId"] = active_tid or None
            out["activeStartedAtMs"] = earliest or None
            out["pendingCount"] = len(room_pending)
            out["globalPendingCount"] = len(pending_list)
            if not out.get("lastError") and self._last_poll_error:
                out["lastError"] = self._last_poll_error
        return out

    # ── Live Items for UI Feed ────────────────────────────────────────────────

    def get_live_state(self, room_id: str) -> dict[str, Any]:
        with self._lock:
            room_pending = [
                (req_id, dict(info))
                for req_id, info in self._pending.items()
                if info.get("roomId") == room_id
            ]
        if not room_pending:
            return {"running": False, "liveItems": []}

        live_items: list[dict[str, Any]] = []
        for req_id, info in room_pending:
            steps = list(info.get("steps") or [])
            task_id = str(info.get("taskId") or req_id)
            started_ms = int(info.get("startedAtMs") or _now_ms())
            if steps:
                formatted_steps: list[str] = []
                for st in steps:
                    txt = str(st.get("text") or "").strip()
                    if not txt:
                        continue
                    ts_val = int(st.get("tsMs") or started_ms)
                    clock = time.strftime("%H:%M:%S", time.localtime(ts_val / 1000.0))
                    formatted_steps.append(f"[{clock}] {txt}")
                latest_text = "\n\n".join(formatted_steps)
            else:
                latest_text = "已送达云端 Dot，正在处理中…"
            live_items.append(
                {
                    "id": f"dot_prog_{req_id}",
                    "kind": "reasoning",
                    "sender": "dot",
                    "senderName": "Dot",
                    "title": f"Dot 进度 ({len(steps)} 条更新)" if steps else "Dot 思考中",
                    "meta": req_id,
                    "text": latest_text,
                    "taskId": task_id,
                    "tsMs": int(steps[-1]["tsMs"]) if steps else started_ms,
                    "running": True,
                }
            )
        return {
            "running": True,
            "activeTaskId": str(room_pending[0][1].get("taskId") or ""),
            "activeStartedAtMs": min(int(info.get("startedAtMs") or 0) for _, info in room_pending) or None,
            "liveItems": live_items,
        }

    # ── Send Message to Dot ───────────────────────────────────────────────────

    def send_prompt(
        self,
        *,
        room_id: str,
        prompt: str,
        task_id: str = "",
        sender: str = "panel",
        channel: str | None = None,
    ) -> dict[str, Any]:
        cfg = self.get_effective_config()
        if not cfg["enabled"]:
            return {"ok": False, "error": "Dot 桥接已禁用，请在设置中开启。"}
        if not cfg["hasApiKey"]:
            return {"ok": False, "error": f"未读取到 api_key（检查 {cfg['bridgeTomlPath']}）。"}

        ch = (channel or cfg["channel"] or DEFAULT_CHANNEL).strip()
        payload = {
            "text": prompt,
            "channel": ch,
            "metadata": {
                "roomId": room_id,
                "taskId": task_id,
                "sender": sender,
                "source": "codex-app-bridge",
            },
        }
        try:
            res = self._http_json("POST", "/api/messages", body=payload, timeout=8.0, auth=True, cfg=cfg)
        except Exception as exc:
            err = str(exc)
            if task_id and hasattr(self.hub, "fail_task"):
                try:
                    self.hub.fail_task(task_id, f"Dot 发送失败: {err}")
                except Exception:
                    pass
            return {"ok": False, "error": err}

        req_id = str(res.get("request_id") or "").strip()
        if not req_id:
            return {"ok": False, "error": f"dots-bridge 未返回 request_id: {res}"}

        with self._lock:
            self._pending[req_id] = {
                "roomId": room_id,
                "taskId": task_id,
                "startedAtMs": _now_ms(),
                "prompt": prompt[:200],
                "steps": [],
            }
            self._health_cache_ts = 0.0
        self._wake_event.set()
        return {"ok": True, "requestId": req_id, "channel": ch, "response": res}

    # ── Local Persistent Gateway Control ──────────────────────────────────────

    def start_gateway(self) -> dict[str, Any]:
        cfg = self.get_effective_config()
        script = Path(cfg["gatewayScriptPath"])
        if not script.is_file():
            return {"ok": False, "error": f"未找到网关脚本: {script}"}
        cmd = [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-WindowStyle",
            "Hidden",
            "-File",
            str(script),
            "-BridgeDir",
            str(self._bridge_dir),
            "-SshTarget",
            str(cfg["sshTarget"]),
            "-SshKey",
            str(cfg["sshKeyPath"]),
        ]
        popen_extra: dict[str, Any] = {}
        if os.name == "nt":
            # Never combine DETACHED_PROCESS with CREATE_NO_WINDOW (Win32 conflict causes console flash).
            popen_extra["creationflags"] = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            )
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0
            popen_extra["startupinfo"] = si
        try:
            subprocess.Popen(
                cmd,
                cwd=str(self._bridge_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                **popen_extra,
            )
        except Exception as exc:
            return {"ok": False, "error": f"拉起网关失败: {exc}"}
        time.sleep(1.2)
        with self._lock:
            self._health_cache_ts = 0.0
        return {"ok": True, "health": self.get_health(force=True)}

    # ── Background Receiver Poll Loop ─────────────────────────────────────────

    def _ensure_cursor(self, cfg: dict[str, Any]) -> int:
        ch = cfg["channel"]
        if self._cursor is not None and self._cursor_channel == ch:
            return self._cursor
        cid = urllib.parse.quote(cfg["consumerId"], safe="")
        q = urllib.parse.urlencode({"channel": ch})
        res = self._http_json("GET", f"/api/consumers/{cid}?{q}", timeout=2.0, auth=True, cfg=cfg)
        cur = int(res.get("cursor") or 0)
        self._cursor = cur
        self._cursor_channel = ch
        return cur

    def _ack_cursor(self, cfg: dict[str, Any], seq: int) -> None:
        cid = urllib.parse.quote(cfg["consumerId"], safe="")
        self._http_json(
            "POST",
            f"/api/consumers/{cid}/ack",
            body={"sequence": int(seq), "channel": cfg["channel"]},
            timeout=2.0,
            auth=True,
            cfg=cfg,
        )
        self._cursor = int(seq)

    def _resolve_target_room(self, cfg: dict[str, Any], req_id: str | None) -> tuple[str, str]:
        with self._lock:
            info = self._pending.get(req_id or "")
            if info:
                return str(info.get("roomId") or "room_default"), str(info.get("taskId") or "")
        # Fallback for pushes or replies after plugin restart
        if cfg.get("defaultPushRoomId"):
            return str(cfg["defaultPushRoomId"]), ""
        if hasattr(self.hub, "get_last_active_room_id"):
            last_rid = str(self.hub.get_last_active_room_id() or "").strip()
            if last_rid:
                return last_rid, ""
        return "room_default", ""

    def _handle_received_message(self, cfg: dict[str, Any], msg: dict[str, Any]) -> None:
        kind = str(msg.get("kind") or "").strip().lower()
        req_id = str(msg.get("request_id") or "").strip()
        text = str(msg.get("text") or "").strip()
        seq = int(msg.get("sequence") or 0)
        room_id, task_id = self._resolve_target_room(cfg, req_id)

        if kind == "progress":
            if req_id:
                with self._lock:
                    entry = self._pending.setdefault(
                        req_id,
                        {"roomId": room_id, "taskId": task_id, "startedAtMs": _now_ms(), "prompt": "", "steps": []},
                    )
                    steps = entry.setdefault("steps", [])
                    if not any(st.get("seq") == seq for st in steps):
                        steps.append({"seq": seq, "text": text, "tsMs": _now_ms()})
            return

        if kind == "reply":
            with self._lock:
                finished_info = self._pending.pop(req_id, None)
            if finished_info and finished_info.get("steps"):
                steps = list(finished_info.get("steps") or [])
                formatted_steps: list[str] = []
                for st in steps:
                    st_txt = str(st.get("text") or "").strip()
                    if not st_txt:
                        continue
                    st_ts = int(st.get("tsMs") or _now_ms())
                    clock = time.strftime("%H:%M:%S", time.localtime(st_ts / 1000.0))
                    formatted_steps.append(f"[{clock}] {st_txt}")
                if formatted_steps:
                    self.hub.add_message(
                        room_id,
                        "dot",
                        "Dot",
                        "reasoning",
                        f"Dot 阶段进展 ({len(formatted_steps)} 条)",
                        "\n\n".join(formatted_steps),
                        meta=req_id or "dot",
                        task_id=task_id,
                    )
            if text:
                self.hub.add_message(
                    room_id,
                    "dot",
                    "Dot",
                    "assistant",
                    "Dot",
                    text,
                    meta=req_id or "dot",
                    task_id=task_id,
                )
            if task_id and hasattr(self.hub, "complete_task"):
                try:
                    self.hub.complete_task(task_id, text or "（Dot 已完成回复）")
                except Exception:
                    pass
            return

        if kind == "cancel":
            with self._lock:
                self._pending.pop(req_id, None)
            superseded = str(msg.get("superseded_by") or "")
            note = f"该请求已被更新的 Dot 请求替代（{superseded}）。" if superseded else "Dot 已取消该请求。"
            self.hub.add_message(
                room_id,
                "dot",
                "Dot",
                "relay_notice",
                "Dot 状态",
                note,
                meta=req_id or "cancel",
                task_id=task_id,
            )
            if task_id and hasattr(self.hub, "fail_task"):
                try:
                    self.hub.fail_task(task_id, note)
                except Exception:
                    pass
            return

        if kind == "push":
            if text:
                self.hub.add_message(
                    room_id,
                    "dot",
                    "Dot",
                    "assistant",
                    "Dot · 主动推送",
                    text,
                    meta="push",
                )

    def poll_once(self) -> int:
        """Poll dots-bridge once and process any newly received messages. Returns processed count."""
        cfg = self.get_effective_config()
        if not cfg["enabled"] or not cfg["hasApiKey"]:
            return 0
        cursor = self._ensure_cursor(cfg)
        q = urllib.parse.urlencode({"after": cursor, "limit": 50, "channel": cfg["channel"]})
        res = self._http_json("GET", f"/api/received?{q}", timeout=2.5, auth=True, cfg=cfg)
        msgs = res.get("messages") if isinstance(res.get("messages"), list) else []
        processed = 0
        max_seq = cursor
        for msg in msgs:
            if not isinstance(msg, dict):
                continue
            seq = int(msg.get("sequence") or 0)
            self._handle_received_message(cfg, msg)
            if seq > max_seq:
                max_seq = seq
            processed += 1
        if max_seq > cursor:
            self._ack_cursor(cfg, max_seq)
        return processed

    def _poll_loop(self) -> None:
        backoff = 1.5
        while not self._stop_event.is_set():
            self._wake_event.clear()
            if not self._is_ui_host_fn():
                self._wake_event.wait(3.0)
                continue
            cfg = self.get_effective_config()
            if not cfg["enabled"] or not cfg["hasApiKey"]:
                self._wake_event.wait(5.0)
                continue
            try:
                count = self.poll_once()
                self._last_poll_error = ""
                with self._lock:
                    has_pending = bool(self._pending)
                backoff = 1.0 if (count > 0 or has_pending) else 2.0
            except Exception as exc:
                self._last_poll_error = str(exc)[:180]
                backoff = min(6.0, max(3.0, backoff * 1.5))
            self._wake_event.wait(backoff)

    def close(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
