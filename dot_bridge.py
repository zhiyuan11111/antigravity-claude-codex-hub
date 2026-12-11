"""OpenAI Dot bridge client (via local dots-bridge MCP Events HTTP API).

Zero external dependencies: uses Python stdlib urllib + tomllib + threading.
Connects codex-app-bridge to a locally running `uezo/dots-bridge` instance
(default http://127.0.0.1:8765) for two-way messaging, live progress updates,
cancellations, and proactive Dot push notifications.
"""

from __future__ import annotations

import json
import os
import re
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

from hub_store import extract_mentions, room_roles

DEFAULT_DOT_BRIDGE_DIR = Path.home() / ".dots-bridge"
DEFAULT_BRIDGE_URL = "http://127.0.0.1:8765"
DEFAULT_CHANNEL = "default"
DEFAULT_CONSUMER_ID = "codex-app-bridge-hub"
DEFAULT_SSH_TARGET = ""
DEFAULT_SSH_KEY = str(Path.home() / ".ssh" / "id_ed25519")
AUTOSTART_REG_SUBKEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_REG_VALUE = "CodexHubGateway"

_RADAR_IGNORE_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    "dist",
    "build",
    ".next",
    ".godot",
    ".import",
    "target",
    ".cache",
    "logs",
}

SUBSCRIPTION_PROMPT_TEMPLATE = (
    '请先调用 dots-bridge 的 get_current_user 检查连接，然后订阅 app.message.created 事件（channel="{channel}"）。\n'
    "这是我的多端协同台应用。请把每条事件的 data.text 当作我发给你的消息处理：\n"
    "- 在关键节点（建队/拆解完成、阶段产物落地）调用 report_progress 汇报进展（带上 data.request_id、纯文本和唯一的 idempotency_key）；\n"
    "- 若任务中途需要向用户或总指挥提问、定口径、请示拍板或 @ 其他成员且不想结束当前请求，请优先调用 push_to_app（或在正文开头标注 @ag / [需确认]），协同台会 100% 自动提泡并唤醒对应 AI；\n"
    "- 最终答复（含停工请拍板、报错或完工总结）务必通过 reply_to_app 发回（带上同一个 data.request_id）；\n"
    "- 收到「轻询进展」类消息时，严禁调用 cancel_request 取消正在运行的任务，仅简短汇报当前阶段即可；\n"
    "- 仅当用户明确要求中止/替换未完成请求时才调用 cancel_request；\n"
    "- 完成后请确认订阅是否成功。"
)

DOT_CALLBACK_PROTOCOL_FOOTER = (
    "\n\n[协同台回呼约定：常规进展用 report_progress；若中途需要请示、定口径、确认拍板或拉其他 AI 介入，"
    "请直接调用 push_to_app（或在正文开头加 @ag / [需确认]），协同台会 100% 自动提泡并唤醒总指挥；最终答复用 reply_to_app]"
)

RENEWAL_PROMPT_TEMPLATE = (
    '请立即续订 dots-bridge 的 app.message.created 事件（channel="{channel}"），避免 24 小时订阅到期断开。'
    "完成后请通过 reply_to_app（带上同一个 data.request_id）简短回复「已续订」。"
)

PROGRESS_CHECK_PROMPT_TEMPLATE = (
    "【轻询进展 · 请勿取消原任务】请不要调用 cancel_request 取消或替代任何正在进行中的任务。"
    "请简短汇报当前所处阶段、已完成项与下一步动作（可用 report_progress 或直接 reply_to_app 回复）。"
)


_PROGRESS_EXPLICIT_TAG_RE = re.compile(
    r"(?:\[\s*(?:请示|需确认|待确认|需拍板|阻塞|停等|HOLD|ASK|BLOCKED|NEED[ _-]?CONFIRM)\s*\]|"
    r"【\s*(?:请示|需确认|待确认|需拍板|阻塞|停等)\s*】)",
    re.IGNORECASE,
)

_PROGRESS_STRONG_BLOCKER_RE = re.compile(
    r"(?:需要你(?:确认|拍板|定口径|决定|批准|授权|回复|放行|选择|裁定)|"
    r"需你(?:确认|拍板|定口径|决定|批准|回复|放行)|"
    r"等你(?:确认|拍板|定口径|决定|回复|指示|放行|同意)|"
    r"(?:确认|拍板|放行|批准|答复)前(?:不|暂不|先不|不会)|"
    r"等待(?:确认|拍板|定口径|指示|批准|放行|答复)|"
    r"请(?:确认|拍板|指示|决定|定口径|审批|批复|裁定|选择)|"
    r"\b(?:please\s+confirm|waiting\s+for\s+(?:confirmation|approval)|hard\s*hold)\b)",
    re.IGNORECASE,
)

_PROGRESS_QUESTION_RE = re.compile(
    r"(?:是否|能否|可否|要不要|还是|行不行|可不可以|同意吗|可以吗|对吗|好吗|该如何|怎么选|选哪个|"
    r"沿用|放行|定口径|确认|拍板|批准|继续|改不改|动不动|"
    r"\bdo\s+you\b|\bshould\s+i\b|\bcan\s+we\b|\bconfirm\b|\bapprove\b)",
    re.IGNORECASE,
)


def _progress_needs_attention(text: str) -> tuple[bool, list[str]]:
    """Return (is_question_or_approval, explicit_mentions) for mid-task Dot progress updates."""
    t = str(text or "").strip()
    if not t:
        return False, []
    mentions = extract_mentions(t, exclude_sender="dot")
    if _PROGRESS_EXPLICIT_TAG_RE.search(t) or _PROGRESS_STRONG_BLOCKER_RE.search(t):
        return True, mentions
    has_qmark = ("？" in t) or ("?" in t)
    is_question = bool(has_qmark and _PROGRESS_QUESTION_RE.search(t))
    return is_question, mentions


_FOLLOWUP_ACK_PREFIX_RE = re.compile(
    r"^(?:(?:收到|已收到|明白|好的|好[，。！!]|确认[，。：:！!]|已确认|收到指令|"
    r"按此执行|已按(?:你|此|要求|选定|上述|阶段))|"
    r"(?:got\s+it|understood|acknowledged|confirmed|copy\s+that)\b)",
    re.IGNORECASE,
)

_FOLLOWUP_ACK_CONTINUE_RE = re.compile(
    r"(?:最终(?:结果)?(?:仍)?回原(?:任务|请求)|回原(?:任务|请求)|"
    r"原(?:任务|请求)继续|继续推进原(?:任务|请求)|继续按原|"
    r"report\s+back\s+on\s+the\s+original|reply\s+on\s+the\s+original)",
    re.IGNORECASE,
)

_FOLLOWUP_ACK_DISQUALIFY_RE = re.compile(
    r"(?:已硬停|已停测|已暂停|已取消|已失败|已终止|已中止|已完成|已全部完成|已交付|验收通过|"
    r"最终汇总|最终结果如下|总结如下|结项|报错|异常|无法继续|未能完成|未通过|阻塞|"
    r"\b(?:HARD\s*HOLD|HOLD|FAILED|ERROR|ALL\s+PASS|COMPLETED)\b)",
    re.IGNORECASE,
)


def _is_followup_ack_only(text: str, *, has_other_room_pending: bool) -> bool:
    """Detect short Dot acknowledgement replies to follow-up instructions while a main task is still running.

    Prevents false 'Dot 完成任务' completion wakes when Dot simply replies
    '收到...最终仍回原任务' to a mid-task clarification.
    """
    if not has_other_room_pending:
        return False
    t = str(text or "").strip()
    if not t or len(t) > 650:
        return False
    is_q, mentions = _progress_needs_attention(t)
    if is_q or mentions or ("?" in t) or ("？" in t):
        return False
    if _FOLLOWUP_ACK_DISQUALIFY_RE.search(t):
        return False
    return bool(_FOLLOWUP_ACK_PREFIX_RE.search(t) or _FOLLOWUP_ACK_CONTINUE_RE.search(t))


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
        start_poller: bool = True,
        autostart_reg_subkey: str = AUTOSTART_REG_SUBKEY,
    ) -> None:
        self.hub = hub
        self._is_ui_host_fn = is_ui_host_fn or (lambda: True)
        self._bridge_dir = Path(bridge_dir) if bridge_dir else DEFAULT_DOT_BRIDGE_DIR
        self._autostart_reg_subkey = autostart_reg_subkey
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()

        # request_id -> {roomId, taskId, startedAtMs, prompt, steps: [{seq, text, tsMs}], isAutoRenew?: bool}
        self._pending: dict[str, dict[str, Any]] = {}
        self._pending_disk_mtime: float = 0.0
        self._pending_hydrated: bool = False
        self._cursor: int | None = None
        self._cursor_channel: str = ""
        self._load_pending_state()
        self._health_cache_ts: float = 0.0
        self._health_cache: dict[str, Any] = {}
        self._health_refreshing: bool = False
        self._public_probe_ts: float = 0.0
        self._public_probe_ok: bool = False
        self._public_probe_err: str = ""
        self._last_poll_error: str = ""
        self._last_renew_check_ts: float = 0.0
        self._last_auto_renew_ts: float = 0.0
        self._last_auto_renew_at_ms: int = 0
        # room_id -> (mono_ts, cwd, entries)
        self._radar_cache: dict[str, tuple[float, str, list[dict[str, Any]]]] = {}

        self._poll_thread: threading.Thread | None = None
        if start_poller:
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
        gw_ssh_target = ""
        gw_ssh_key = ""
        gw_path = self._bridge_dir / "start_dot_gateway.ps1"
        if gw_path.is_file():
            try:
                gw_txt = gw_path.read_text(encoding="utf-8", errors="replace")
                m_tgt = re.search(r'\$SshTarget\s*=\s*"([^"]+)"', gw_txt)
                m_key = re.search(r'\$SshKey\s*=\s*"([^"]+)"', gw_txt)
                if m_tgt:
                    gw_ssh_target = m_tgt.group(1).strip()
                if m_key:
                    gw_ssh_key = m_key.group(1).strip().replace("$env:USERPROFILE", str(Path.home()))
            except Exception:
                pass
        consumer_id = str(stored.get("consumerId") or "").strip() or DEFAULT_CONSUMER_ID
        ssh_target = str(stored.get("sshTarget") or "").strip() or os.environ.get("DOT_SSH_TARGET", "").strip() or gw_ssh_target or DEFAULT_SSH_TARGET
        ssh_key = str(stored.get("sshKeyPath") or "").strip() or os.environ.get("DOT_SSH_KEY", "").strip() or gw_ssh_key or DEFAULT_SSH_KEY
        default_push_room = str(stored.get("defaultPushRoomId") or "").strip()
        enabled = bool(stored.get("enabled", True))
        auto_renew = bool(stored.get("autoRenew", True))
        auto_wake_commander = bool(stored.get("autoWakeCommander", True))
        gateway_script = self._bridge_dir / "start_dot_gateway.ps1"
        silent_launcher = self._bridge_dir / "start_gateway_silent.vbs"

        return {
            "enabled": enabled,
            "autoRenew": auto_renew,
            "autoWakeCommander": auto_wake_commander,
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
            "silentLauncherPath": str(silent_launcher),
            "silentLauncherExists": silent_launcher.is_file(),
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
            self._public_probe_ts = 0.0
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

    def _probe_public_health(self, public_url: str, *, force: bool = False) -> tuple[bool, str]:
        url_base = str(public_url or "").strip().rstrip("/")
        if not url_base:
            return True, ""
        now = time.monotonic()
        with self._lock:
            if not force and self._public_probe_ts > 0 and (now - self._public_probe_ts) < 45.0:
                return self._public_probe_ok, self._public_probe_err

        target = f"{url_base}/health"
        req = urllib.request.Request(
            target,
            headers={"Accept": "application/json", "User-Agent": "codex-app-bridge/3.9"},
            method="GET",
        )
        ok = False
        err = ""
        # Try direct first (avoids proxy loops to own VPS), fallback to system opener on URL error.
        for use_direct in (True, False):
            opener = (
                urllib.request.build_opener(urllib.request.ProxyHandler({}))
                if use_direct
                else urllib.request.build_opener()
            )
            try:
                with opener.open(req, timeout=2.5) as resp:
                    status = int(getattr(resp, "status", 200))
                    if 200 <= status < 300:
                        ok = True
                        err = ""
                        break
                    err = f"公网反代返回 HTTP {status}"
                    break
            except urllib.error.HTTPError as exc:
                err = f"公网隧道未打通 (HTTP {exc.code})"
                break
            except Exception as exc:
                err = f"公网不可达: {exc}"
                if not use_direct:
                    break

        with self._lock:
            self._public_probe_ts = time.monotonic()
            self._public_probe_ok = ok
            self._public_probe_err = err[:200]
        return ok, err[:200]

    # ── Health & Subscription Status ──────────────────────────────────────────

    def _compute_health_base(self, *, force: bool = False) -> dict[str, Any]:
        cfg = self.get_effective_config()
        pub_cfg = self.get_public_config()
        has_public_url = bool(cfg.get("publicUrl"))
        base: dict[str, Any] = {
            **pub_cfg,
            "configured": bool(cfg["enabled"] and cfg["hasApiKey"] and cfg["bridgeUrl"]),
            "online": False,
            "localOnline": False,
            "publicOnline": False,
            "publicChecked": has_public_url,
            "publicError": "",
            "tunnelStatus": "disabled" if not cfg["enabled"] else "local_down",
            "subscribed": False,
            "ready": False,
            "subscriptions": [],
            "subscriptionsCount": 0,
            "expiresAt": "",
            "expiresInSec": 0,
            "expiringSoon": False,
            "autoRenewEnabled": bool(cfg.get("autoRenew", True)),
            "autoWakeCommander": bool(cfg.get("autoWakeCommander", True)),
            "lastAutoRenewAtMs": self._last_auto_renew_at_ms,
            "autostartEnabled": self.get_autostart_enabled(),
            "lastError": "",
            "subscriptionPrompt": SUBSCRIPTION_PROMPT_TEMPLATE.format(channel=cfg["channel"]),
        }
        if not cfg["enabled"]:
            base["lastError"] = "已在设置中关闭 Dot 桥接"
        else:
            try:
                self._http_json("GET", "/health", timeout=1.2, auth=False, cfg=cfg)
                base["online"] = True
                base["localOnline"] = True
                if has_public_url:
                    pub_ok, pub_err = self._probe_public_health(cfg["publicUrl"], force=force)
                    base["publicOnline"] = pub_ok
                    base["publicError"] = pub_err
                    base["tunnelStatus"] = "ok" if pub_ok else "tunnel_down"
                    if not pub_ok:
                        base["lastError"] = pub_err or "SSH 反向隧道未连通（公网 502/超时）"
                else:
                    base["publicOnline"] = True
                    base["tunnelStatus"] = "ok"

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
                    base["ready"] = bool(base["online"] and base["publicOnline"] and base["subscribed"])
                else:
                    base["lastError"] = "未找到 bridge.toml 中的 api_key"
            except Exception as exc:
                base["tunnelStatus"] = "local_down"
                base["lastError"] = str(exc)[:200]

        with self._lock:
            self._health_cache = dict(base)
            self._health_cache_ts = time.monotonic()
            self._health_refreshing = False
        return base

    def get_health(self, room_id: str | None = None, *, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            cached = dict(self._health_cache) if self._health_cache else None
            age = now - self._health_cache_ts
            refreshing = self._health_refreshing

        if cached is not None and not force:
            if age >= 15.0 and not refreshing:
                with self._lock:
                    if not self._health_refreshing:
                        self._health_refreshing = True
                        threading.Thread(
                            target=self._compute_health_base,
                            kwargs={"force": False},
                            name="dot-health-refresh",
                            daemon=True,
                        ).start()
            return self._attach_runtime_fields(cached, room_id)

        base = self._compute_health_base(force=force)
        return self._attach_runtime_fields(base, room_id)

    def _prune_stale_pending_locked(self) -> int:
        cutoff = _now_ms() - 4 * 3600 * 1000
        removed: set[str] = set()
        for req_id, entry in list(self._pending.items()):
            started = int(entry.get("startedAtMs") or 0)
            steps = entry.get("steps") if isinstance(entry.get("steps"), list) else []
            last_ts = max([started] + [int(s.get("tsMs") or 0) for s in steps if isinstance(s, dict)])
            if last_ts and last_ts < cutoff:
                self._pending.pop(req_id, None)
                removed.add(req_id)
        if removed:
            self._save_pending_state_locked(removed_req_ids=removed)
        return len(removed)

    def _attach_runtime_fields(self, base: dict[str, Any], room_id: str | None) -> dict[str, Any]:
        out = dict(base)
        with self._lock:
            self._prune_stale_pending_locked()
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

    # ── Lightweight Local Workspace Activity Radar (Zero Quota) ───────────────

    def _scan_workspace_radar(self, room_id: str) -> tuple[str, list[dict[str, Any]]]:
        now_m = time.monotonic()
        with self._lock:
            cached = self._radar_cache.get(room_id)
            if cached and (now_m - cached[0]) < 3.0:
                return cached[1], list(cached[2])

        cwd_str = ""
        try:
            rm = self.hub.get_room(room_id) if hasattr(self.hub, "get_room") else None
            if isinstance(rm, dict):
                cwd_str = str(rm.get("cwd") or "").strip()
        except Exception:
            cwd_str = ""
        if not cwd_str:
            return "", []

        root = Path(cwd_str)
        if not root.is_dir():
            return cwd_str, []

        now_wall = time.time()
        cutoff = now_wall - 900.0  # last 15 minutes
        found: list[tuple[float, str, int, bool]] = []
        visited_dirs = 0
        max_dirs = 360
        max_depth = 4
        root_parts_len = len(root.parts)

        try:
            for dirpath, dirnames, filenames in os.walk(root):
                visited_dirs += 1
                if visited_dirs > max_dirs:
                    break
                cur_p = Path(dirpath)
                depth = len(cur_p.parts) - root_parts_len
                if depth >= max_depth:
                    dirnames[:] = []
                else:
                    dirnames[:] = [
                        d for d in dirnames
                        if d not in _RADAR_IGNORE_DIRS and not d.startswith(".")
                    ][:40]
                for fn in filenames[:120]:
                    if fn.endswith((".pyc", ".tmp", ".wal", ".shm", "-journal")):
                        continue
                    fp = cur_p / fn
                    try:
                        st = fp.stat()
                    except OSError:
                        continue
                    if st.st_mtime < cutoff:
                        continue
                    try:
                        rel = str(fp.relative_to(root)).replace("\\", "/")
                    except Exception:
                        rel = fn
                    is_log = fn.lower().endswith((".log", ".txt", ".md", ".json", ".jsonl"))
                    found.append((st.st_mtime, rel, int(st.st_size), is_log))
        except Exception:
            pass

        found.sort(key=lambda x: x[0], reverse=True)
        entries = [
            {
                "path": rel,
                "ageSec": max(0, int(now_wall - mtime)),
                "sizeBytes": sz,
                "isLog": is_log,
            }
            for mtime, rel, sz, is_log in found[:5]
        ]
        with self._lock:
            self._radar_cache[room_id] = (time.monotonic(), cwd_str, list(entries))
        return cwd_str, entries

    # ── Live Items for UI Feed ────────────────────────────────────────────────

    def get_live_state(self, room_id: str) -> dict[str, Any]:
        with self._lock:
            self._merge_pending_from_disk_locked()
            self._prune_stale_pending_locked()
            room_pending = [
                (req_id, dict(info))
                for req_id, info in self._pending.items()
                if info.get("roomId") == room_id and not info.get("isAutoRenew")
            ]
        if not room_pending:
            return {"running": False, "liveItems": []}

        radar_cwd, radar_entries = self._scan_workspace_radar(room_id)
        live_items: list[dict[str, Any]] = []
        for req_id, info in room_pending:
            steps = list(info.get("steps") or [])
            task_id = str(info.get("taskId") or req_id)
            started_ms = int(info.get("startedAtMs") or _now_ms())
            structured_steps: list[dict[str, Any]] = []
            if steps:
                formatted_steps: list[str] = []
                for st in steps:
                    txt = str(st.get("text") or "").strip()
                    if not txt:
                        continue
                    ts_val = int(st.get("tsMs") or started_ms)
                    clock = time.strftime("%H:%M:%S", time.localtime(ts_val / 1000.0))
                    formatted_steps.append(f"[{clock}] {txt}")
                    structured_steps.append(
                        {
                            "seq": int(st.get("seq") or 0),
                            "tsMs": ts_val,
                            "text": txt,
                        }
                    )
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
                    "steps": structured_steps,
                    "taskId": task_id,
                    "tsMs": int(steps[-1]["tsMs"]) if steps else started_ms,
                    "running": True,
                    "radarCwd": radar_cwd,
                    "radar": radar_entries,
                }
            )
        return {
            "running": True,
            "activeTaskId": str(room_pending[0][1].get("taskId") or ""),
            "activeStartedAtMs": min(int(info.get("startedAtMs") or 0) for _, info in room_pending) or None,
            "liveItems": live_items,
            "radarCwd": radar_cwd,
            "radar": radar_entries,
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
        is_auto_renew: bool = False,
        is_progress_check: bool = False,
    ) -> dict[str, Any]:
        cfg = self.get_effective_config()
        if not cfg["enabled"]:
            return {"ok": False, "error": "Dot 桥接已禁用，请在设置中开启。"}
        if not cfg["hasApiKey"]:
            return {"ok": False, "error": f"未读取到 api_key（检查 {cfg['bridgeTomlPath']}）。"}

        ch = (channel or cfg["channel"] or DEFAULT_CHANNEL).strip()
        wire_text = prompt
        if (
            not is_auto_renew
            and not is_progress_check
            and "[协同台回呼约定：" not in prompt
        ):
            wire_text = prompt.rstrip() + DOT_CALLBACK_PROTOCOL_FOOTER
        payload = {
            "text": wire_text,
            "channel": ch,
            "metadata": {
                "roomId": room_id,
                "taskId": task_id,
                "sender": sender,
                "source": "codex-app-bridge",
                "autoRenew": bool(is_auto_renew),
                "progressCheck": bool(is_progress_check),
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

        relay_round: int | None = None
        try:
            rm = self.hub.get_room(room_id) if hasattr(self.hub, "get_room") else None
            if isinstance(rm, dict) and rm.get("relayRound") is not None:
                relay_round = int(rm["relayRound"])
        except Exception:
            relay_round = None

        with self._lock:
            self._pending[req_id] = {
                "roomId": room_id,
                "taskId": task_id,
                "sender": sender,
                "relayRound": relay_round,
                "startedAtMs": _now_ms(),
                "prompt": prompt[:200],
                "steps": [],
                "isAutoRenew": bool(is_auto_renew),
                "isProgressCheck": bool(is_progress_check),
            }
            self._health_cache_ts = 0.0
            self._save_pending_state_locked()
        self._wake_event.set()
        return {"ok": True, "requestId": req_id, "channel": ch, "response": res}

    def check_progress(self, room_id: str) -> dict[str, Any]:
        """Send a lightweight non-cancelling progress inquiry to Dot."""
        cfg = self.get_effective_config()
        rid = str(room_id or "").strip()
        if not rid:
            rid, _ = self._resolve_target_room(cfg, None)
        res = self.send_prompt(
            room_id=rid,
            prompt=PROGRESS_CHECK_PROMPT_TEMPLATE,
            sender="panel_progress_check",
            channel=cfg["channel"],
            is_progress_check=True,
        )
        if res.get("ok"):
            self.hub.add_message(
                rid,
                "panel",
                "我",
                "relay_notice",
                "🔎 已向 Dot 轻询当前进展（不取消原任务）",
                "",
                meta=str(res.get("requestId") or "dot_progress_check"),
            )
        return res

    def renew_subscription(self, room_id: str | None = None, *, auto: bool = False) -> dict[str, Any]:
        cfg = self.get_effective_config()
        rid = str(room_id or "").strip()
        if not rid:
            rid, _ = self._resolve_target_room(cfg, None)
        prompt = RENEWAL_PROMPT_TEMPLATE.format(channel=cfg["channel"])
        res = self.send_prompt(
            room_id=rid,
            prompt=prompt,
            sender="auto_renew" if auto else "panel",
            channel=cfg["channel"],
            is_auto_renew=auto,
        )
        if res.get("ok"):
            with self._lock:
                self._last_auto_renew_ts = time.monotonic()
                self._last_auto_renew_at_ms = _now_ms()
        return res

    # ── Local Persistent Gateway & Windows Autostart Control ──────────────────

    def _build_autostart_command(self) -> str:
        cfg = self.get_effective_config()
        vbs = Path(cfg["silentLauncherPath"])
        if vbs.is_file():
            return f'wscript.exe //B "{vbs}"'
        script = Path(cfg["gatewayScriptPath"])
        return (
            f'powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden '
            f'-File "{script}" -BridgeDir "{self._bridge_dir}" '
            f'-SshTarget "{cfg["sshTarget"]}" -SshKey "{cfg["sshKeyPath"]}"'
        )

    def get_autostart_enabled(self) -> bool:
        if os.name != "nt":
            return False
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._autostart_reg_subkey, 0, winreg.KEY_READ) as key:
                val, _ = winreg.QueryValueEx(key, AUTOSTART_REG_VALUE)
                return bool(str(val or "").strip())
        except Exception:
            return False

    def set_autostart_enabled(self, enabled: bool) -> dict[str, Any]:
        if os.name != "nt":
            return {"ok": False, "enabled": False, "error": "仅支持 Windows 登录自启"}
        try:
            import winreg

            if enabled:
                cmd_str = self._build_autostart_command()
                with winreg.CreateKeyEx(
                    winreg.HKEY_CURRENT_USER,
                    self._autostart_reg_subkey,
                    0,
                    winreg.KEY_SET_VALUE,
                ) as key:
                    winreg.SetValueEx(key, AUTOSTART_REG_VALUE, 0, winreg.REG_SZ, cmd_str)
            else:
                try:
                    with winreg.OpenKey(
                        winreg.HKEY_CURRENT_USER,
                        self._autostart_reg_subkey,
                        0,
                        winreg.KEY_SET_VALUE,
                    ) as key:
                        winreg.DeleteValue(key, AUTOSTART_REG_VALUE)
                except FileNotFoundError:
                    pass
            with self._lock:
                self._health_cache_ts = 0.0
            return {"ok": True, "enabled": self.get_autostart_enabled()}
        except Exception as exc:
            return {"ok": False, "enabled": self.get_autostart_enabled(), "error": str(exc)}

    def start_gateway(self) -> dict[str, Any]:
        cfg = self.get_effective_config()
        vbs = Path(cfg["silentLauncherPath"])
        script = Path(cfg["gatewayScriptPath"])
        if os.name == "nt" and vbs.is_file():
            cmd = ["wscript.exe", "//B", str(vbs)]
        elif script.is_file():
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
        else:
            return {"ok": False, "error": f"未找到网关脚本: {script}"}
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
            self._public_probe_ts = 0.0
        return {"ok": True, "health": self.get_health(force=True)}

    def ensure_gateway_running(
        self,
        *,
        remote_mcp_enabled: bool = True,
        remote_mcp_port: int = 8766,
    ) -> dict[str, Any]:
        """Idempotently auto-start the silent merged gateway (8765 + 8766 + SSH tunnel) when plugin/app boots."""
        cfg = self.get_effective_config()
        need_dot = bool(cfg.get("enabled", True))
        need_remote = bool(remote_mcp_enabled)
        if not need_dot and not need_remote:
            return {"ok": True, "skipped": True, "reason": "disabled"}

        def _loopback_ok(url: str) -> bool:
            req = urllib.request.Request(url, method="GET")
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                with opener.open(req, timeout=0.8) as resp:
                    return 200 <= int(getattr(resp, "status", 200)) < 300
            except Exception:
                return False

        dot_ok = (not need_dot) or _loopback_ok(f"{cfg['bridgeUrl'].rstrip('/')}/health")
        rm_ok = (not need_remote) or _loopback_ok(f"http://127.0.0.1:{int(remote_mcp_port)}/health")
        if dot_ok and rm_ok:
            pub_url = str(cfg.get("publicUrl") or "").strip()
            if not pub_url:
                return {"ok": True, "alreadyRunning": True}
            pub_ok, _ = self._probe_public_health(pub_url, force=True)
            if pub_ok:
                return {"ok": True, "alreadyRunning": True}

        res = self.start_gateway()
        return {**res, "autoStarted": True}

    # ── Durable Pending & Progress State + Startup Backfill ───────────────────

    def _pending_state_path(self) -> Path:
        return self._bridge_dir / "data" / "dot_pending_state.json"

    def _read_disk_pending_raw(self) -> tuple[dict[str, dict[str, Any]], float]:
        p = self._pending_state_path()
        try:
            st = p.stat()
        except OSError:
            return {}, 0.0
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return {}, st.st_mtime
        except Exception:
            return {}, st.st_mtime
        cutoff = _now_ms() - 4 * 3600 * 1000
        loaded: dict[str, dict[str, Any]] = {}
        for req_id, entry in raw.items():
            if not isinstance(req_id, str) or not req_id.strip() or not isinstance(entry, dict):
                continue
            started = int(entry.get("startedAtMs") or 0)
            steps = entry.get("steps") if isinstance(entry.get("steps"), list) else []
            last_ts = max([started] + [int(s.get("tsMs") or 0) for s in steps if isinstance(s, dict)])
            if last_ts and last_ts < cutoff:
                continue
            loaded[req_id] = dict(entry)
        return loaded, st.st_mtime

    @staticmethod
    def _merge_pending_entry(base: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
        merged = dict(base)
        for key in ("roomId", "taskId", "sender", "prompt"):
            if not str(merged.get(key) or "").strip() and str(incoming.get(key) or "").strip():
                merged[key] = incoming[key]
        if merged.get("relayRound") is None and incoming.get("relayRound") is not None:
            merged["relayRound"] = incoming["relayRound"]
        if not int(merged.get("startedAtMs") or 0) and int(incoming.get("startedAtMs") or 0):
            merged["startedAtMs"] = int(incoming["startedAtMs"])
        for bkey in ("isAutoRenew", "isProgressCheck"):
            if not merged.get(bkey) and incoming.get(bkey):
                merged[bkey] = True
        steps_by_seq: dict[int, dict[str, Any]] = {}
        for src in (base.get("steps") or [], incoming.get("steps") or []):
            if not isinstance(src, list):
                continue
            for st in src:
                if isinstance(st, dict) and st.get("text"):
                    sq = int(st.get("seq") or 0)
                    steps_by_seq[sq] = dict(st)
        merged["steps"] = [steps_by_seq[k] for k in sorted(steps_by_seq.keys())]
        return merged

    def _merge_pending_from_disk_locked(self, *, force: bool = False) -> bool:
        p = self._pending_state_path()
        try:
            mtime = p.stat().st_mtime
        except OSError:
            return False
        if not force and mtime <= self._pending_disk_mtime:
            return False
        disk_data, disk_mtime = self._read_disk_pending_raw()
        self._pending_disk_mtime = max(self._pending_disk_mtime, disk_mtime)
        changed = False
        for req_id, d_entry in disk_data.items():
            cur = self._pending.get(req_id)
            if cur is None:
                self._pending[req_id] = dict(d_entry)
                changed = True
            else:
                merged = self._merge_pending_entry(cur, d_entry)
                if merged != cur:
                    self._pending[req_id] = merged
                    changed = True
        return changed

    def _load_pending_state(self) -> None:
        loaded, mtime = self._read_disk_pending_raw()
        if not loaded:
            return
        with self._lock:
            self._pending = loaded
            self._pending_disk_mtime = mtime

    def _save_pending_state_locked(self, removed_req_ids: set[str] | None = None) -> None:
        try:
            p = self._pending_state_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            disk_data, _ = self._read_disk_pending_raw()
            merged_all: dict[str, dict[str, Any]] = {}
            removed = removed_req_ids or set()
            for req_id, d_entry in disk_data.items():
                if req_id in removed:
                    continue
                merged_all[req_id] = dict(d_entry)
            for req_id, m_entry in self._pending.items():
                if req_id in removed:
                    continue
                if req_id in merged_all:
                    merged_all[req_id] = self._merge_pending_entry(m_entry, merged_all[req_id])
                else:
                    merged_all[req_id] = dict(m_entry)
            tmp = p.with_name(f"{p.stem}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(merged_all, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, p)
            try:
                self._pending_disk_mtime = p.stat().st_mtime
            except OSError:
                pass
        except Exception:
            pass

    def _reconcile_room_dot_tasks(
        self,
        room_id: str,
        task_id: str,
        result_text: str,
        *,
        is_cancel: bool = False,
        is_push: bool = False,
    ) -> int:
        """Close the matched Dot task and reconcile any orphaned older running Dot tasks in this room."""
        closed = 0
        done_ids: set[str] = set()
        if task_id:
            try:
                if is_cancel and hasattr(self.hub, "fail_task"):
                    self.hub.fail_task(task_id, result_text or "Dot 已取消该请求。")
                    done_ids.add(task_id)
                    closed += 1
                elif hasattr(self.hub, "complete_task"):
                    self.hub.complete_task(task_id, result_text or "（Dot 已完成回复）")
                    done_ids.add(task_id)
                    closed += 1
            except Exception:
                pass

        if not hasattr(self.hub, "list_recent_tasks") or not hasattr(self.hub, "complete_task"):
            return closed

        with self._lock:
            self._merge_pending_from_disk_locked()
            active_task_ids = {
                str(info.get("taskId") or "").strip()
                for info in self._pending.values()
                if str(info.get("roomId") or "") == room_id
                and not info.get("isAutoRenew")
                and not info.get("isProgressCheck")
                and str(info.get("taskId") or "").strip()
            }

        try:
            recent = self.hub.list_recent_tasks(room_id, limit=50)
        except Exception:
            recent = []

        orphan_running = [
            t for t in recent
            if str(t.get("target") or "") == "dot"
            and str(t.get("status") or "") == "running"
            and str(t.get("id") or "") not in done_ids
            and str(t.get("id") or "") not in active_task_ids
        ]
        # Newest orphaned running task gets the actual reply/push text; older ones get a concise close note
        for idx, t in enumerate(orphan_running):
            tid = str(t.get("id") or "").strip()
            if not tid:
                continue
            note = (
                (result_text or "（Dot 主动推送已完成）")
                if (idx == 0 and not task_id)
                else ("（已由后续 Dot 主动推送自动收口）" if is_push else "（已由后续 Dot 回复自动收口）")
            )
            try:
                self.hub.complete_task(tid, note)
                closed += 1
            except Exception:
                pass
        return closed

    def _hydrate_inflight_from_bridge(self, cfg: dict[str, Any]) -> int:
        """Backfill active in-flight Dot progress timelines from dots-bridge after plugin restart."""
        if not cfg.get("enabled") or not cfg.get("hasApiKey"):
            return 0
        ch = cfg["channel"]
        after = 0
        all_msgs: list[dict[str, Any]] = []
        for _ in range(20):
            q = urllib.parse.urlencode({"channel": ch, "after": after, "limit": 100})
            res = self._http_json("GET", f"/api/received?{q}", timeout=2.5, auth=True, cfg=cfg)
            batch = res.get("messages") if isinstance(res.get("messages"), list) else []
            if not batch:
                break
            all_msgs.extend(m for m in batch if isinstance(m, dict))
            last_seq = max(int(m.get("sequence") or 0) for m in batch if isinstance(m, dict))
            if last_seq <= after or len(batch) < 100:
                break
            after = last_seq

        if not all_msgs:
            return 0

        closed_reqs: set[str] = set()
        progress_by_req: dict[str, list[dict[str, Any]]] = {}
        cutoff_ms = _now_ms() - 4 * 3600 * 1000
        for m in all_msgs:
            req_id = str(m.get("request_id") or "").strip()
            if not req_id:
                continue
            k = str(m.get("kind") or "").strip().lower()
            if k in ("reply", "cancel"):
                closed_reqs.add(req_id)
                continue
            if k == "progress":
                ts_sec = _parse_iso_utc(str(m.get("received_at") or m.get("created_at") or ""))
                ts_ms = int(ts_sec * 1000) if ts_sec else _now_ms()
                progress_by_req.setdefault(req_id, []).append(
                    {
                        "seq": int(m.get("sequence") or 0),
                        "text": str(m.get("text") or "").strip(),
                        "tsMs": ts_ms,
                    }
                )

        restored = 0
        fallback_room, _ = self._resolve_target_room(cfg, None)
        removed_closed: set[str] = set()
        closed_task_pairs: list[tuple[str, str]] = []
        with self._lock:
            self._merge_pending_from_disk_locked(force=True)
            changed = False
            # Drop any locally cached pending entry that already completed while plugin was down
            for rid_done in list(self._pending.keys()):
                if rid_done in closed_reqs:
                    popped = self._pending.pop(rid_done, None)
                    removed_closed.add(rid_done)
                    if isinstance(popped, dict) and str(popped.get("taskId") or "").strip():
                        closed_task_pairs.append((str(popped.get("roomId") or fallback_room), str(popped["taskId"])))
                    changed = True
            for req_id, steps in progress_by_req.items():
                if req_id in closed_reqs or not steps:
                    continue
                latest_ts = max(int(s.get("tsMs") or 0) for s in steps)
                if latest_ts < cutoff_ms:
                    continue
                entry = self._pending.get(req_id)
                if entry is None:
                    entry = {
                        "roomId": fallback_room,
                        "taskId": "",
                        "sender": "panel",
                        "relayRound": None,
                        "startedAtMs": min(int(s.get("tsMs") or _now_ms()) for s in steps),
                        "prompt": "",
                        "steps": [],
                        "isAutoRenew": False,
                        "isProgressCheck": False,
                    }
                    self._pending[req_id] = entry
                    restored += 1
                    changed = True
                existing_seqs = {int(s.get("seq") or 0) for s in entry.get("steps") or [] if isinstance(s, dict)}
                for st in sorted(steps, key=lambda x: int(x.get("seq") or 0)):
                    if int(st["seq"]) not in existing_seqs and st.get("text"):
                        entry.setdefault("steps", []).append(st)
                        existing_seqs.add(int(st["seq"]))
                        changed = True
            if changed:
                self._health_cache_ts = 0.0
                self._save_pending_state_locked(removed_req_ids=removed_closed or None)
        for c_rid, c_tid in closed_task_pairs:
            self._reconcile_room_dot_tasks(c_rid, c_tid, "（插件重启前已完成 Dot 回复，启动回填自动收口）")
        return restored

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
            if req_id and (not info or not str(info.get("taskId") or "").strip()):
                self._merge_pending_from_disk_locked()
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

    def _enqueue_completion_wakes(
        self,
        *,
        cfg: dict[str, Any],
        room_id: str,
        req_id: str,
        task_id: str,
        sender: str,
        relay_round: int | None,
        text: str,
        is_cancel: bool = False,
        is_progress_check: bool = False,
    ) -> list[str]:
        if not hasattr(self.hub, "enqueue_wake_event"):
            return []
        room = self.hub.get_room(room_id) if hasattr(self.hub, "get_room") else None
        if not isinstance(room, dict):
            return []
        summary_body = (text or "").strip()[:3600] or ("Dot 已取消请求。" if is_cancel else "Dot 已返回最终答复。")
        key_base = req_id or task_id or str(_now_ms())
        commander, _ = room_roles(room)
        enqueued: list[str] = []

        # 1) Tasks dispatched by a commander wake ONLY the room's CURRENT commander (never a retired former commander!)
        if sender in ("antigravity", "antigravity_director", "claude", "codex") and not is_progress_check:
            if commander and commander != "dot":
                ev = self.hub.enqueue_wake_event(
                    room_id,
                    "dot",
                    commander,
                    reason="task_completed",
                    summary_text=(
                        f"Dot 已{'取消' if is_cancel else '完成/停工回复'}频道任务（`{task_id or req_id}`）：\n\n{summary_body}"
                    ),
                    task_id=task_id or req_id,
                    relay_round=relay_round,
                    dedup_key=f"dot_done:{key_base}:{commander}",
                    allow_cross_round=True,
                )
                if ev:
                    enqueued.append(commander)

        # 2) Bidirectional explicit @mentions inside Dot's reply
        for tgt in extract_mentions(text or "", exclude_sender="dot"):
            if tgt in enqueued:
                continue
            ev = self.hub.enqueue_wake_event(
                room_id,
                "dot",
                tgt,
                reason="explicit_mention",
                summary_text=f"Dot 在回复（`{req_id or task_id}`）中 @ 了你：\n\n{summary_body}",
                task_id=task_id or req_id,
                relay_round=relay_round,
                dedup_key=f"dot_mention:{key_base}:{tgt}",
                allow_cross_round=True,
            )
            if ev:
                enqueued.append(tgt)

        # 3) Panel-sent (or wake-sent) Dot replies auto-wake the room's current commander when enabled (default ON)
        if not is_progress_check and bool(cfg.get("autoWakeCommander", True)):
            if commander and commander != "dot" and commander not in enqueued:
                ev = self.hub.enqueue_wake_event(
                    room_id,
                    "dot",
                    commander,
                    reason="auto_review",
                    summary_text=(
                        f"Dot 已{'取消任务' if is_cancel else '返回最终回复/停工请拍板'}（`{task_id or req_id}`，已开启 Dot 回复自动唤醒指挥端）：\n\n{summary_body}"
                    ),
                    task_id=task_id or req_id,
                    relay_round=relay_round,
                    dedup_key=f"dot_auto_wake:{key_base}:{commander}",
                    allow_cross_round=True,
                )
                if ev:
                    enqueued.append(commander)
        return enqueued

    def _handle_received_message(self, cfg: dict[str, Any], msg: dict[str, Any]) -> None:
        kind = str(msg.get("kind") or "").strip().lower()
        req_id = str(msg.get("request_id") or "").strip()
        text = str(msg.get("text") or "").strip()
        seq = int(msg.get("sequence") or 0)
        room_id, task_id = self._resolve_target_room(cfg, req_id)

        if kind == "progress":
            is_new_step = True
            pending_info: dict[str, Any] = {}
            if req_id:
                with self._lock:
                    entry = self._pending.setdefault(
                        req_id,
                        {"roomId": room_id, "taskId": task_id, "startedAtMs": _now_ms(), "prompt": "", "steps": []},
                    )
                    steps = entry.setdefault("steps", [])
                    if any(st.get("seq") == seq for st in steps):
                        is_new_step = False
                    else:
                        ts_sec = _parse_iso_utc(str(msg.get("received_at") or msg.get("created_at") or ""))
                        step_ts = int(ts_sec * 1000) if ts_sec else _now_ms()
                        steps.append({"seq": seq, "text": text, "tsMs": step_ts})
                        self._save_pending_state_locked()
                    pending_info = dict(entry)
            if is_new_step and text:
                is_q, mentions = _progress_needs_attention(text)
                if is_q or mentions:
                    self.hub.add_message(
                        room_id,
                        "dot",
                        "Dot",
                        "assistant",
                        "Dot · 进度中请示",
                        text,
                        meta=f"{req_id or 'dot'}:progress:{seq}",
                        task_id=task_id,
                    )
                    if hasattr(self.hub, "enqueue_wake_event"):
                        room = self.hub.get_room(room_id) if hasattr(self.hub, "get_room") else None
                        sender_origin = str(pending_info.get("sender") or "panel")
                        relay_round = pending_info.get("relayRound")
                        woke_targets: list[str] = []
                        key_base = f"{req_id or task_id or 'dot'}:p{seq}"
                        for tgt in mentions:
                            ev = self.hub.enqueue_wake_event(
                                room_id,
                                "dot",
                                tgt,
                                reason="explicit_mention",
                                summary_text=f"Dot 在任务进度中 @ 了你（原请求仍在执行中）：\n\n{text[:3600]}",
                                task_id=task_id or req_id,
                                relay_round=relay_round,
                                dedup_key=f"dot_prog_mention:{key_base}:{tgt}",
                                allow_cross_round=True,
                            )
                            if ev:
                                woke_targets.append(tgt)
                        if is_q and isinstance(room, dict) and (
                            sender_origin in ("antigravity", "antigravity_director")
                            or bool(cfg.get("autoWakeCommander", True))
                        ):
                            commander, _ = room_roles(room)
                            if commander and commander != "dot" and commander not in woke_targets:
                                ev = self.hub.enqueue_wake_event(
                                    room_id,
                                    "dot",
                                    commander,
                                    reason="progress_attention",
                                    summary_text=f"Dot 在任务进行中发起请示/询问（原请求仍在执行，未结束）：\n\n{text[:3600]}",
                                    task_id=task_id or req_id,
                                    relay_round=relay_round,
                                    dedup_key=f"dot_prog_ask:{key_base}:{commander}",
                                    allow_cross_round=True,
                                )
                                if ev:
                                    woke_targets.append(commander)
            return

        if kind == "reply":
            has_other_room_pending = False
            with self._lock:
                self._merge_pending_from_disk_locked()
                self._prune_stale_pending_locked()
                finished_info = self._pending.pop(req_id, None)
                removed_ids: set[str] = {req_id} if req_id else set()
                fin_started = int((finished_info or {}).get("startedAtMs") or _now_ms())
                stale_before = min(fin_started - 30 * 60 * 1000, _now_ms() - 4 * 3600 * 1000)
                for old_rid, old_info in list(self._pending.items()):
                    if str(old_info.get("roomId") or "") != room_id:
                        continue
                    old_steps = old_info.get("steps") if isinstance(old_info.get("steps"), list) else []
                    old_last = max([int(old_info.get("startedAtMs") or 0)] + [int(s.get("tsMs") or 0) for s in old_steps if isinstance(s, dict)])
                    if old_last and old_last < stale_before:
                        self._pending.pop(old_rid, None)
                        removed_ids.add(old_rid)
                has_other_room_pending = any(
                    str(other.get("roomId") or "") == room_id and not other.get("isAutoRenew")
                    for other in self._pending.values()
                )
                self._health_cache_ts = 0.0
                self._save_pending_state_locked(removed_req_ids=removed_ids or None)
            if finished_info and not task_id:
                task_id = str(finished_info.get("taskId") or "")
            is_auto_renew = bool(finished_info and finished_info.get("isAutoRenew"))
            is_progress_check = bool(finished_info and finished_info.get("isProgressCheck"))
            is_followup_ack = (not is_auto_renew) and (not is_progress_check) and _is_followup_ack_only(
                text, has_other_room_pending=has_other_room_pending
            )
            sender_origin = str((finished_info or {}).get("sender") or "panel")
            relay_round = (finished_info or {}).get("relayRound")
            if is_auto_renew:
                self.hub.add_message(
                    room_id,
                    "dot",
                    "Dot",
                    "relay_notice",
                    "Dot 自动续订",
                    f"Dot 已响应 24h 自动续订：{text or '已续订'}",
                    meta=req_id or "auto_renew",
                    task_id=task_id,
                )
                return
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
                reply_title = (
                    "Dot · 进展回复"
                    if is_progress_check
                    else "Dot · 已收到补充指令"
                    if is_followup_ack
                    else "Dot"
                )
                self.hub.add_message(
                    room_id,
                    "dot",
                    "Dot",
                    "assistant",
                    reply_title,
                    text,
                    meta=f"{req_id or 'dot'}:ack" if is_followup_ack else (req_id or "dot"),
                    task_id=task_id,
                )
            self._reconcile_room_dot_tasks(
                room_id,
                task_id,
                text or "（Dot 已完成回复）",
                is_cancel=False,
                is_push=False,
            )
            if not is_followup_ack:
                try:
                    self._enqueue_completion_wakes(
                        cfg=cfg,
                        room_id=room_id,
                        req_id=req_id,
                        task_id=task_id,
                        sender=sender_origin,
                        relay_round=relay_round,
                        text=text,
                        is_cancel=False,
                        is_progress_check=is_progress_check,
                    )
                except Exception:
                    pass
            return

        if kind == "cancel":
            with self._lock:
                self._merge_pending_from_disk_locked()
                cancelled_info = self._pending.pop(req_id, None)
                self._health_cache_ts = 0.0
                self._save_pending_state_locked(removed_req_ids={req_id} if req_id else None)
            if cancelled_info and not task_id:
                task_id = str(cancelled_info.get("taskId") or "")
            sender_origin = str((cancelled_info or {}).get("sender") or "panel")
            relay_round = (cancelled_info or {}).get("relayRound")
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
            self._reconcile_room_dot_tasks(
                room_id,
                task_id,
                note,
                is_cancel=True,
                is_push=False,
            )
            try:
                self._enqueue_completion_wakes(
                    cfg=cfg,
                    room_id=room_id,
                    req_id=req_id,
                    task_id=task_id,
                    sender=sender_origin,
                    relay_round=relay_round,
                    text=note,
                    is_cancel=True,
                    is_progress_check=False,
                )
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
                self._reconcile_room_dot_tasks(
                    room_id,
                    "",
                    text,
                    is_cancel=False,
                    is_push=True,
                )
                try:
                    self._enqueue_completion_wakes(
                        cfg=cfg,
                        room_id=room_id,
                        req_id=f"push_{seq}",
                        task_id="",
                        sender="dot_push",
                        relay_round=None,
                        text=text,
                        is_cancel=False,
                        is_progress_check=False,
                    )
                except Exception:
                    pass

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

    def maybe_auto_renew(self, *, force_check: bool = False) -> bool:
        """Check subscription expiry and trigger silent auto-renewal if < 2h remaining."""
        now = time.monotonic()
        with self._lock:
            if not force_check and (now - self._last_renew_check_ts) < 60.0:
                return False
            self._last_renew_check_ts = now
            if self._last_auto_renew_ts > 0 and (now - self._last_auto_renew_ts) < 1800.0:
                return False

        cfg = self.get_effective_config()
        if not cfg["enabled"] or not cfg.get("autoRenew", True) or not cfg["hasApiKey"]:
            return False
        health = self.get_health(force=force_check)
        rem_sec = int(health.get("expiresInSec") or 0)
        if not (health.get("online") and health.get("publicOnline") and health.get("subscribed") and 0 < rem_sec < 7200):
            return False
        res = self.renew_subscription(auto=True)
        return bool(res.get("ok"))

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
                if not self._pending_hydrated:
                    self._hydrate_inflight_from_bridge(cfg)
                    self._pending_hydrated = True
                count = self.poll_once()
                self.maybe_auto_renew(force_check=False)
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
