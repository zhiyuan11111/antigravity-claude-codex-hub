#!/usr/bin/env python3
"""Fail-closed network isolation helper for Claude Code CLI (`claude.exe`).

Automatically integrates with a local `~/.claude-network-guard` HTTP CONNECT gate
(`127.0.0.1:27894`) when present — without mutating any `~/.claude-network-guard`
files — and enforces fail-closed preflight verification before launching `claude.exe`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import threading
import time
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import urlparse


DEFAULT_GUARD_PROXY = "http://127.0.0.1:27894"
_CLAUDE_VER_CACHE: str | None = None
_CLAUDE_OAUTH_LOCK = threading.Lock()
_CLAUDE_OAUTH_LAST_OK_MONO = 0.0
_CLAUDE_OAUTH_LAST_ATTEMPT_MONO = 0.0
_CLAUDE_OAUTH_BACKOFF_UNTIL_MONO = 0.0
_CLAUDE_OAUTH_INFLIGHT = False
_CLAUDE_OAUTH_LAST_DATA: dict[str, Any] | None = None


def resolve_claude_cli_binary() -> str | None:
    """Locate standalone `claude.exe` (preferring native binary over npm shims for WFP AppId isolation)."""
    env_bin = os.environ.get("CLAUDE_CLI_PATH", "").strip()
    if env_bin and Path(env_bin).is_file():
        return str(Path(env_bin).resolve())

    candidates = [
        Path.home() / ".local" / "bin" / "claude.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "claude-code" / "claude.exe",
        Path.home() / ".claude" / "local" / "claude.exe",
    ]
    for p in candidates:
        if p.is_file():
            return str(p.resolve())

    for name in ("claude.exe", "claude", "claude.cmd"):
        found = shutil.which(name)
        if found and Path(found).is_file():
            return str(Path(found).resolve())
    return None


def get_guard_root() -> Path:
    custom = os.environ.get("CLAUDE_GUARD_ROOT", "").strip()
    return Path(custom).expanduser() if custom else (Path.home() / ".claude-network-guard")


def _validated_proxy(proxy_url: str, *, local_guard: bool) -> tuple[str, str, int]:
    parsed = urlparse(proxy_url if "://" in proxy_url else f"http://{proxy_url}")
    host = parsed.hostname or ""
    port = parsed.port or 27894
    if (not host or not port or parsed.scheme not in ("http", "https", "socks5", "socks5h")
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ValueError("Invalid Claude gateway URL")
    if host == "localhost":
        host = "127.0.0.1"
    if local_guard and (parsed.scheme != "http" or host != "127.0.0.1" or parsed.username is not None):
        raise ValueError("The local guard must use an unauthenticated IPv4 loopback HTTP gateway")
    credentials = parsed.netloc.rsplit("@", 1)[0] + "@" if "@" in parsed.netloc else ""
    address = f"[{host}]" if ":" in host else host
    return f"{parsed.scheme}://{credentials}{address}:{port}", host, port


def _check_tcp_listening(host: str, port: int, timeout: float = 0.8) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _check_wfp_lock_installed(claude_exe: str, host: str, port: int) -> bool:
    """Read the live BFE rules for this executable, address, protocol and port."""
    if os.name != "nt" or host != "127.0.0.1" or Path(claude_exe).name.lower() != "claude.exe":
        return False
    directory = Path(__file__).resolve().parent
    helper = directory / "ClaudeCliWfpLock.exe"
    script = directory / "claude_cli_wfp_lock.ps1"
    if not helper.is_file():
        return False
    try:
        cmd = [str(helper), "verify", "--app", claude_exe, "--port", str(port)]
        if script.stat().st_mtime_ns > helper.stat().st_mtime_ns:
            cmd = [
                "powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-File", str(script),
                "-Action", "verify", "-ClaudeExe", claude_exe, "-GatewayPort", str(port),
            ]
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=6.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            startupinfo=si,
        )
        if proc.returncode != 0:
            return False
        info = json.loads(proc.stdout)
        return (
            isinstance(info, dict) and info.get("verified") is True
            and os.path.normcase(str(info.get("app") or "")) == os.path.normcase(claude_exe)
            and info.get("gateway") == f"127.0.0.1:{port}/TCP"
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


@dataclass(frozen=True)
class CliIsolationContext:
    mode: str
    isolated: bool
    proxy: str
    guard_root: str
    wfp_locked: bool

    @classmethod
    def from_guard(cls, guard: dict[str, Any]) -> CliIsolationContext:
        return cls(str(guard["mode"]), bool(guard["isolated"]), str(guard["proxy"]),
                   str(guard.get("guardRoot") or ""), guard.get("wfpLocked") is True)

    def revalidate(self, binary: str) -> None:
        current = check_cli_network_guard(claude_exe=binary)
        current_context = self.from_guard(current)
        # A rule may have been installed since preflight; it may not disappear after being verified.
        if not current.get("ready") or (self.wfp_locked and not current_context.wfp_locked) or (
            self.mode, self.isolated, self.proxy, self.guard_root
        ) != (current_context.mode, current_context.isolated, current_context.proxy, current_context.guard_root):
            raise RuntimeError("Fail-Closed 隔离拦截：Claude CLI 网关或 WFP 校验状态已变化")


def check_cli_network_guard(wait_sec: float = 0.0, *, claude_exe: str | None = None) -> dict[str, Any]:
    """Verify whether Claude Code CLI is permitted to connect under fail-closed guard rules."""
    guard_root = get_guard_root().resolve()
    local_guard = (guard_root / "guard.py").is_file()
    custom_proxy = os.environ.get("CLAUDE_GUARD_PROXY", "").strip()
    mode = "guard_fail_closed" if local_guard else "custom_proxy" if custom_proxy else "direct"
    guard: dict[str, Any] = {
        "mode": mode, "isolated": mode != "direct",
        "ready": False, "proxy": "", "exitIp": "", "wfpLocked": False,
    }
    if mode == "direct":
        return {**guard, "ready": True, "reason": "Direct mode (no local .claude-network-guard detected)"}

    try:
        proxy_url, host, port = _validated_proxy(custom_proxy or DEFAULT_GUARD_PROXY, local_guard=local_guard)
    except ValueError as exc:
        return {**guard, "reason": str(exc)}

    guard["proxy"] = proxy_url
    guard["wfpLocked"] = _check_wfp_lock_installed(claude_exe or resolve_claude_cli_binary() or "", host, port)
    if not local_guard:
        ok = _check_tcp_listening(host, port)
        return {**guard, "ready": ok, "reason": "Custom proxy reachable" if ok else f"Proxy {host}:{port} unreachable"}
    guard["guardRoot"] = str(guard_root)

    deadline = time.monotonic() + max(0.0, float(wait_sec))
    last_reason = "Guard status unknown"
    last_exit_ip = ""

    while True:
        if (guard_root / "hold.block").exists():
            return {**guard, "reason": "Manual offline hold.block is active"}

        if not _check_tcp_listening(host, port, timeout=0.8):
            last_reason = f"安全网关 {host}:{port} 未运行（请先启动『Claude 安全联网』）"
        else:
            status_path = guard_root / "status.json"
            if not status_path.is_file():
                last_reason = "未找到安全网关 status.json"
            else:
                try:
                    data = json.loads(status_path.read_text(encoding="utf-8-sig"))
                    allowed = data.get("allowed") is True
                    tx_state = str(data.get("environment_transmission_state") or "")
                    updated = float(data.get("updated") or 0.0)
                    age_s = max(0.0, time.time() - updated) if updated > 0 else 9999.0
                    last_exit_ip = str(data.get("exit_ip") or "")
                    reason = str(data.get("reason") or "")
                    if allowed and tx_state in ("permitted", "") and age_s <= 60.0:
                        return {**guard, "ready": True, "exitIp": last_exit_ip, "reason": reason or "Verified pinned exit"}
                    if age_s > 60.0:
                        last_reason = f"安全网关状态已过期 ({int(age_s)}s)"
                    else:
                        last_reason = reason or f"安全网关暂未放行 (allowed={allowed}, tx={tx_state})"
                except Exception as exc:
                    last_reason = f"读取安全网关状态失败: {exc}"

        if time.monotonic() >= deadline:
            break
        time.sleep(0.4)

    return {**guard, "exitIp": last_exit_ip, "reason": last_reason}


def build_isolated_cli_env(
    extra_env: dict[str, str] | None = None,
    *,
    isolation: CliIsolationContext,
    disable_browser_auto_open: bool = False,
) -> dict[str, str]:
    """Build the launch environment from the verified, immutable isolation context."""
    env = {**os.environ, **(extra_env or {})}
    if isolation.isolated:
        if not isolation.proxy:
            raise RuntimeError("Fail-Closed 隔离拦截：缺少已经验证的 Claude CLI 网关")
        proxy = isolation.proxy
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            env[k] = proxy
        env["NO_PROXY"] = "127.0.0.1,localhost"
        env["no_proxy"] = "127.0.0.1,localhost"
        # Match isolated timezone & locale to avoid fingerprint mismatch with the pinned exit
        env.setdefault("TZ", "America/New_York")
        env.setdefault("LANG", "en_US.UTF-8")
        env.setdefault("LC_ALL", "en_US.UTF-8")

    # Disable non-essential background telemetry / auto-updater traffic
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    env["DISABLE_TELEMETRY"] = "1"
    env["DISABLE_ERROR_REPORTING"] = "1"
    env["CLAUDE_CODE_DISABLE_AUTOUPDATER"] = "1"
    if disable_browser_auto_open:
        env["BROWSER"] = "none"
    return env


def _parse_iso_unix(raw: Any) -> int:
    if not isinstance(raw, str) or not raw.strip():
        return 0
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return int(datetime.fromisoformat(s).timestamp())
    except ValueError:
        return 0


def _detect_claude_code_ua() -> str:
    global _CLAUDE_VER_CACHE
    if _CLAUDE_VER_CACHE is not None:
        return _CLAUDE_VER_CACHE
    ver = "2.1.0"
    binary = resolve_claude_cli_binary()
    if binary:
        try:
            kwargs: dict[str, Any] = {
                "capture_output": True,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "timeout": 2.5,
            }
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                si.wShowWindow = 0
                kwargs["startupinfo"] = si
            proc = subprocess.run([binary, "--version"], **kwargs)
            m = re.search(r"(\d+\.\d+\.\d+)", (proc.stdout or "") + " " + (proc.stderr or ""))
            if m:
                ver = m.group(1)
        except Exception:
            pass
    _CLAUDE_VER_CACHE = f"claude-code/{ver}"
    return _CLAUDE_VER_CACHE


def _read_claude_oauth_credentials() -> tuple[str, str]:
    """Read local Claude Code CLI OAuth access token and subscription type from ~/.claude/.credentials.json."""
    cred_path = Path.home() / ".claude" / ".credentials.json"
    if not cred_path.is_file():
        return "", ""
    try:
        raw = json.loads(cred_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return "", ""
    if not isinstance(raw, dict):
        return "", ""
    oauth = raw.get("claudeAiOauth")
    if not isinstance(oauth, dict):
        return "", ""
    tok = str(oauth.get("accessToken") or "").strip()
    sub = str(oauth.get("subscriptionType") or "").strip()
    exp_ms = int(oauth.get("expiresAt") or 0)
    if exp_ms > 0 and int(time.time() * 1000) > exp_ms + 30_000:
        return "", sub
    return tok, sub


def _parse_oauth_usage_payload(data: dict[str, Any], sub_type: str = "") -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    fh = data.get("five_hour") if isinstance(data.get("five_hour"), dict) else None
    sd = data.get("seven_day") if isinstance(data.get("seven_day"), dict) else None
    if not fh and not sd:
        return None

    out: dict[str, Any] = {
        "source": "oauth_usage",
        "rateLimitType": "five_hour",
    }
    if sub_type:
        out["planType"] = sub_type.capitalize() if sub_type.islower() else sub_type

    max_used = 0.0
    if fh:
        raw_u = fh.get("utilization_precise")
        if raw_u is None:
            raw_u = fh.get("utilization")
        if raw_u is not None:
            try:
                u5 = round(max(0.0, min(100.0, float(raw_u))), 1)
                rem5 = round(max(0.0, 100.0 - u5), 1)
                out["fiveHourUsedPct"] = u5
                out["fiveHourRemainingPct"] = rem5
                out["usedPct"] = u5
                out["remainingPct"] = rem5
                max_used = max(max_used, u5)
            except (ValueError, TypeError):
                pass
        r5 = _parse_iso_unix(fh.get("resets_at"))
        if r5 > 0:
            out["fiveHourResetsAt"] = r5
            out["resetsAt"] = r5
            if "fiveHourRemainingPct" in out:
                out["fiveHourPctResetsAt"] = r5

    if sd:
        raw_u7 = sd.get("utilization_precise")
        if raw_u7 is None:
            raw_u7 = sd.get("utilization")
        if raw_u7 is not None:
            try:
                u7 = round(max(0.0, min(100.0, float(raw_u7))), 1)
                rem7 = round(max(0.0, 100.0 - u7), 1)
                out["sevenDayUsedPct"] = u7
                out["sevenDayRemainingPct"] = rem7
                if "remainingPct" not in out:
                    out["usedPct"] = u7
                    out["remainingPct"] = rem7
                max_used = max(max_used, u7)
            except (ValueError, TypeError):
                pass
        r7 = _parse_iso_unix(sd.get("resets_at"))
        if r7 > 0:
            out["sevenDayResetsAt"] = r7
            if "resetsAt" not in out:
                out["resetsAt"] = r7
            if "sevenDayRemainingPct" in out:
                out["sevenDayPctResetsAt"] = r7

    if "fiveHourRemainingPct" not in out and "sevenDayRemainingPct" not in out:
        return None
    if max_used >= 100.0:
        out["status"] = "rejected"
    elif max_used >= 80.0:
        out["status"] = "allowed_warning"
    else:
        out["status"] = "allowed"
    return out


class ClaudeOAuthIsolationError(RuntimeError):
    """The isolated quota request could not use the verified gateway."""


def _fetch_isolated_oauth_usage(proxy: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
    try:
        parsed = urlparse(proxy if "://" in proxy else f"http://{proxy}")
        host = parsed.hostname or ""
        if host == "localhost":
            host = "127.0.0.1"
        if (
            parsed.scheme != "http" or not ipaddress.ip_address(host).is_loopback
            or not parsed.port or parsed.username is not None or parsed.password is not None
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment
        ):
            raise ValueError("expected an unauthenticated loopback HTTP CONNECT gateway")
        conn = http.client.HTTPSConnection(host, parsed.port, timeout=timeout)
        try:
            conn.set_tunnel("api.anthropic.com", 443)
            conn.request("GET", "/api/oauth/usage", headers=headers)
            with conn.getresponse() as reply:
                return reply.status, reply.read() if 200 <= reply.status < 300 else b""
        finally:
            conn.close()
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise ClaudeOAuthIsolationError("Claude OAuth quota request could not use the isolated gateway") from exc


def fetch_claude_oauth_quota(
    force_refresh: bool = False,
    min_interval_sec: float = 180.0,
    timeout: float = 6.0,
) -> dict[str, Any] | None:
    """Query Anthropic's official Claude Code OAuth usage endpoint strictly via the fail-closed guard proxy.

    Safety guarantees:
    - Fail-Closed: if `~/.claude-network-guard` (or `CLAUDE_GUARD_PROXY`) is configured,
      refuses any network call unless `check_cli_network_guard()["ready"]` is True, and
      connects through an explicit CONNECT tunnel with no system proxy exceptions.
    - Gentle cadence: 180s default cache TTL, 15s minimum cooldown on manual refresh,
      and automatic 600s backoff on HTTP 429/401/403.
    """
    global _CLAUDE_OAUTH_LAST_OK_MONO, _CLAUDE_OAUTH_LAST_ATTEMPT_MONO
    global _CLAUDE_OAUTH_BACKOFF_UNTIL_MONO, _CLAUDE_OAUTH_INFLIGHT, _CLAUDE_OAUTH_LAST_DATA

    now_m = time.monotonic()
    with _CLAUDE_OAUTH_LOCK:
        if now_m < _CLAUDE_OAUTH_BACKOFF_UNTIL_MONO:
            return dict(_CLAUDE_OAUTH_LAST_DATA) if _CLAUDE_OAUTH_LAST_DATA else None
        cooldown = 15.0 if force_refresh else max(30.0, float(min_interval_sec))
        if _CLAUDE_OAUTH_LAST_DATA and (now_m - _CLAUDE_OAUTH_LAST_OK_MONO) < cooldown:
            return dict(_CLAUDE_OAUTH_LAST_DATA)
        if _CLAUDE_OAUTH_LAST_ATTEMPT_MONO and (now_m - _CLAUDE_OAUTH_LAST_ATTEMPT_MONO) < min(30.0, cooldown):
            return dict(_CLAUDE_OAUTH_LAST_DATA) if _CLAUDE_OAUTH_LAST_DATA else None
        if _CLAUDE_OAUTH_INFLIGHT:
            return dict(_CLAUDE_OAUTH_LAST_DATA) if _CLAUDE_OAUTH_LAST_DATA else None
        _CLAUDE_OAUTH_INFLIGHT = True
        _CLAUDE_OAUTH_LAST_ATTEMPT_MONO = now_m

    try:
        guard = check_cli_network_guard(wait_sec=0.0)
        isolated = bool(guard.get("isolated"))
        proxy = str(guard.get("proxy") or "").strip()
        if isolated and (not guard.get("ready") or not proxy):
            raise ClaudeOAuthIsolationError("The isolated Claude OAuth gateway is not ready")
        if not guard.get("ready"):
            return None

        tok, sub_type = _read_claude_oauth_credentials()
        if not tok:
            return None

        headers = {
            "Authorization": f"Bearer {tok}",
            "anthropic-beta": "oauth-2025-04-20",
            "Accept": "application/json",
            "User-Agent": _detect_claude_code_ua(),
        }
        if isolated:
            status, body = _fetch_isolated_oauth_usage(proxy, headers, timeout)
            if status in (401, 403, 429):
                with _CLAUDE_OAUTH_LOCK:
                    _CLAUDE_OAUTH_BACKOFF_UNTIL_MONO = time.monotonic() + 600.0
            if not 200 <= status < 300:
                return None
            raw = body.decode("utf-8", errors="replace")
        else:
            req = urllib_request.Request("https://api.anthropic.com/api/oauth/usage", headers=headers, method="GET")
            with urllib_request.build_opener().open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        parsed_json = json.loads(raw)
        quota = _parse_oauth_usage_payload(parsed_json, sub_type=sub_type)
        if quota:
            quota["sampledAtMs"] = int(time.time() * 1000)
            with _CLAUDE_OAUTH_LOCK:
                _CLAUDE_OAUTH_LAST_DATA = dict(quota)
                _CLAUDE_OAUTH_LAST_OK_MONO = time.monotonic()
                _CLAUDE_OAUTH_BACKOFF_UNTIL_MONO = 0.0
        return quota
    except ClaudeOAuthIsolationError:
        raise
    except urllib_error.HTTPError as exc:
        if exc.code in (401, 403, 429):
            with _CLAUDE_OAUTH_LOCK:
                _CLAUDE_OAUTH_BACKOFF_UNTIL_MONO = time.monotonic() + 600.0
        return None
    except Exception:
        return None
    finally:
        with _CLAUDE_OAUTH_LOCK:
            _CLAUDE_OAUTH_INFLIGHT = False


def refresh_claude_oauth_quota_async(
    hub_store: Any,
    *,
    force_refresh: bool = False,
    min_interval_sec: float = 180.0,
) -> None:
    """Trigger a non-blocking background Claude OAuth quota fetch and persist to hub_store."""
    now_m = time.monotonic()
    with _CLAUDE_OAUTH_LOCK:
        if _CLAUDE_OAUTH_INFLIGHT:
            return
        if now_m < _CLAUDE_OAUTH_BACKOFF_UNTIL_MONO:
            return
        cooldown = 15.0 if force_refresh else max(30.0, float(min_interval_sec))
        if _CLAUDE_OAUTH_LAST_DATA and (now_m - _CLAUDE_OAUTH_LAST_OK_MONO) < cooldown:
            return
        if _CLAUDE_OAUTH_LAST_ATTEMPT_MONO and (now_m - _CLAUDE_OAUTH_LAST_ATTEMPT_MONO) < min(30.0, cooldown):
            return

    def _worker() -> None:
        try:
            q = fetch_claude_oauth_quota(force_refresh=force_refresh, min_interval_sec=min_interval_sec)
            if q and hub_store is not None:
                hub_store.set_claude_quota(q)
        except Exception:
            pass

    threading.Thread(target=_worker, name="claude-oauth-quota", daemon=True).start()


if __name__ == "__main__":
    print(
        json.dumps(
            {
                "binary": resolve_claude_cli_binary(),
                "guard": check_cli_network_guard(wait_sec=2.0),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
