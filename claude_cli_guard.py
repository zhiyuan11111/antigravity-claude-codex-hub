#!/usr/bin/env python3
"""Fail-closed network isolation helper for Claude Code CLI (`claude.exe`).

Automatically integrates with a local `~/.claude-network-guard` HTTP CONNECT gate
(`127.0.0.1:27894`) when present — without mutating any `~/.claude-network-guard`
files — and enforces fail-closed preflight verification before launching `claude.exe`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time
from typing import Any
from urllib.parse import urlparse


DEFAULT_GUARD_PROXY = "http://127.0.0.1:27894"
_WFP_CACHE: tuple[float, bool] = (0.0, False)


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


def get_guard_proxy_url() -> str:
    custom = os.environ.get("CLAUDE_GUARD_PROXY", "").strip()
    return custom or DEFAULT_GUARD_PROXY


def has_local_network_guard() -> bool:
    root = get_guard_root()
    return root.is_dir() and (root / "guard.py").is_file()


def _parse_host_port(proxy_url: str) -> tuple[str, int]:
    parsed = urlparse(proxy_url if "://" in proxy_url else f"http://{proxy_url}")
    host = parsed.hostname or "127.0.0.1"
    port = int(parsed.port or 27894)
    return host, port


def _check_tcp_listening(host: str, port: int, timeout: float = 0.8) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _check_wfp_lock_installed(claude_exe: str = "") -> bool:
    global _WFP_CACHE
    now = time.monotonic()
    if now - _WFP_CACHE[0] < 30.0:
        return _WFP_CACHE[1]
    helper_exe = Path(__file__).resolve().parent / "ClaudeCliWfpLock.exe"
    locked = False
    live_checked = False
    if helper_exe.is_file():
        try:
            kwargs: dict[str, Any] = {
                "capture_output": True,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "timeout": 3.0,
            }
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.run([str(helper_exe), "list"], **kwargs)
            if proc.returncode == 0 and proc.stdout.strip():
                info = json.loads(proc.stdout.strip())
                locked = bool(info.get("providerPresent") and int(info.get("filterCount") or 0) >= 4)
                live_checked = True
        except Exception:
            locked = False
    if not live_checked:
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            state_path = Path(local_app) / "codex-app-bridge" / "claude_cli_wfp_state.json"
            if state_path.is_file():
                try:
                    st = json.loads(state_path.read_text(encoding="utf-8-sig"))
                    if bool(st.get("installed")) and int(st.get("filterCount") or 0) >= 4:
                        rec_app = str(st.get("app") or "").strip().lower()
                        cur_app = str(claude_exe or resolve_claude_cli_binary() or "").strip().lower()
                        locked = (not rec_app) or (not cur_app) or (rec_app == cur_app)
                except Exception:
                    locked = False
    _WFP_CACHE = (now, locked)
    return locked


def check_cli_network_guard(wait_sec: float = 0.0) -> dict[str, Any]:
    """Verify whether Claude Code CLI is permitted to connect under fail-closed guard rules."""
    guard_root = get_guard_root()
    proxy_url = get_guard_proxy_url()
    wfp_locked = _check_wfp_lock_installed()

    if not has_local_network_guard():
        custom_proxy = os.environ.get("CLAUDE_GUARD_PROXY", "").strip()
        if custom_proxy:
            host, port = _parse_host_port(custom_proxy)
            ok = _check_tcp_listening(host, port)
            return {
                "mode": "custom_proxy",
                "isolated": True,
                "ready": ok,
                "proxy": custom_proxy,
                "exitIp": "",
                "wfpLocked": wfp_locked,
                "reason": "Custom proxy reachable" if ok else f"Proxy {custom_proxy} unreachable",
            }
        return {
            "mode": "direct",
            "isolated": False,
            "ready": True,
            "proxy": "",
            "exitIp": "",
            "wfpLocked": wfp_locked,
            "reason": "Direct mode (no local .claude-network-guard detected)",
        }

    host, port = _parse_host_port(proxy_url)
    deadline = time.monotonic() + max(0.0, float(wait_sec))
    last_reason = "Guard status unknown"
    last_exit_ip = ""

    while True:
        if (guard_root / "hold.block").exists():
            return {
                "mode": "guard_fail_closed",
                "isolated": True,
                "ready": False,
                "proxy": proxy_url,
                "exitIp": "",
                "wfpLocked": wfp_locked,
                "reason": "Manual offline hold.block is active",
            }

        if not _check_tcp_listening(host, port, timeout=0.8):
            last_reason = f"安全网关 {host}:{port} 未运行（请先启动『Claude 安全联网』）"
        else:
            status_path = guard_root / "status.json"
            if not status_path.is_file():
                last_reason = "未找到安全网关 status.json"
            else:
                try:
                    data = json.loads(status_path.read_text(encoding="utf-8-sig"))
                    allowed = bool(data.get("allowed"))
                    tx_state = str(data.get("environment_transmission_state") or "")
                    updated = float(data.get("updated") or 0.0)
                    age_s = max(0.0, time.time() - updated) if updated > 0 else 9999.0
                    last_exit_ip = str(data.get("exit_ip") or "")
                    reason = str(data.get("reason") or "")
                    if allowed and tx_state in ("permitted", "") and age_s <= 60.0:
                        return {
                            "mode": "guard_fail_closed",
                            "isolated": True,
                            "ready": True,
                            "proxy": proxy_url,
                            "exitIp": last_exit_ip,
                            "wfpLocked": wfp_locked,
                            "reason": reason or "Verified pinned exit",
                        }
                    if age_s > 60.0:
                        last_reason = f"安全网关状态已过期 ({int(age_s)}s)"
                    else:
                        last_reason = reason or f"安全网关暂未放行 (allowed={allowed}, tx={tx_state})"
                except Exception as exc:
                    last_reason = f"读取安全网关状态失败: {exc}"

        if time.monotonic() >= deadline:
            break
        time.sleep(0.4)

    return {
        "mode": "guard_fail_closed",
        "isolated": True,
        "ready": False,
        "proxy": proxy_url,
        "exitIp": last_exit_ip,
        "wfpLocked": wfp_locked,
        "reason": last_reason,
    }


def build_isolated_cli_env(
    extra_env: dict[str, str] | None = None,
    *,
    disable_browser_auto_open: bool = False,
) -> dict[str, str]:
    """Build subprocess environment pinning Claude Code CLI traffic strictly to the guard proxy."""
    env = dict(os.environ)
    use_proxy = has_local_network_guard() or bool(os.environ.get("CLAUDE_GUARD_PROXY", "").strip())
    if use_proxy:
        proxy = get_guard_proxy_url()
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
    if extra_env:
        env.update(extra_env)
    return env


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
