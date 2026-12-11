#!/usr/bin/env python3
"""Unified Account & CLI Health/Login Service for 多端协同台 (v4.1.0).

Inspects local installation & authentication state for all 5 engines:
- Antigravity CLI (`agy`)
- Claude Code CLI (`claude` + fail-closed network guard)
- OpenAI Codex CLI (`codex` + config.toml fast-tier check)
- Gemini Web (delegates to live GeminiWebBridgeManager)
- OpenAI Dot (delegates to live DotBridgeManager)

Security: NEVER reads or returns raw API keys, OAuth access/refresh tokens, or secret headers.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any


def _run_silent(cmd: list[str], timeout: float = 4.0) -> tuple[int, str, str]:
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(cmd, **kwargs)
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except Exception as exc:
        return -1, "", str(exc)


def _mask_email(email: str) -> str:
    s = str(email or "").strip()
    if "@" not in s:
        return s
    name, domain = s.split("@", 1)
    if len(name) <= 2:
        return f"{name[:1]}***@{domain}"
    return f"{name[:2]}***{name[-1:]}@{domain}"


def _find_cli_binary(name: str, extra_paths: list[Path] | None = None) -> str:
    found = shutil.which(name)
    if found:
        return found
    for p in extra_paths or []:
        if p.is_file():
            return str(p)
    return ""


def _probe_antigravity_cli() -> dict[str, Any]:
    local_app = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    bin_path = _find_cli_binary(
        "agy",
        [local_app / "agy" / "bin" / "agy.EXE", local_app / "agy" / "bin" / "agy.exe"],
    )
    version = ""
    if bin_path:
        rc, out, _ = _run_silent([bin_path, "--version"], timeout=3.0)
        if rc == 0 and out:
            version = out.splitlines()[0].strip()[:48]

    # Check non-secret Antigravity auth/settings presence
    ag_dir = Path.home() / ".gemini" / "antigravity"
    ag_cli_dir = Path.home() / ".gemini" / "antigravity-cli"
    has_auth = False
    identity = ""
    for candidate in (
        ag_cli_dir / "settings.json",
        ag_dir / "user_settings.pb",
        ag_dir / "conversations",
        ag_dir / "brain",
    ):
        if candidate.exists():
            has_auth = True
    settings_p = ag_cli_dir / "settings.json"
    if settings_p.is_file():
        try:
            sd = json.loads(settings_p.read_text(encoding="utf-8", errors="replace"))
            if isinstance(sd, dict):
                prov = str(sd.get("modelProvider") or "").strip()
                if prov:
                    identity = f"Provider: {prov}"
        except Exception:
            pass

    return {
        "id": "antigravity",
        "name": "Antigravity CLI (agy)",
        "installed": bool(bin_path),
        "binaryPath": bin_path,
        "version": version,
        "loggedIn": bool(bin_path and has_auth),
        "accountLabel": identity or ("已检测到本地登录态" if (bin_path and has_auth) else ("未检测到登录态" if bin_path else "未安装 agy CLI")),
        "canLogin": bool(bin_path),
        "loginLabel": "打开 agy 登录终端",
        "installHint": "请先安装 Antigravity IDE 或 agy CLI",
    }


def _probe_claude_cli() -> dict[str, Any]:
    home = Path.home()
    local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
    bin_path = _find_cli_binary(
        "claude",
        [home / ".local" / "bin" / "claude.exe", local_app / "Programs" / "claude-code" / "claude.exe"],
    )
    version = ""
    if bin_path:
        rc, out, _ = _run_silent([bin_path, "--version"], timeout=3.5)
        if rc == 0 and out:
            version = out.splitlines()[0].strip()[:48]

    logged_in = False
    account_parts: list[str] = []
    cred_p = home / ".claude" / ".credentials.json"
    if cred_p.is_file():
        try:
            cd = json.loads(cred_p.read_text(encoding="utf-8", errors="replace"))
            if isinstance(cd, dict) and isinstance(cd.get("claudeAiOauth"), dict):
                oauth = cd["claudeAiOauth"]
                if oauth.get("accessToken") or oauth.get("refreshToken"):
                    logged_in = True
                sub_type = str(oauth.get("subscriptionType") or "").strip()
                if sub_type:
                    account_parts.append(sub_type.upper())
        except Exception:
            pass

    cfg_p = home / ".claude.json"
    if cfg_p.is_file():
        try:
            cf = json.loads(cfg_p.read_text(encoding="utf-8", errors="replace"))
            if isinstance(cf, dict) and isinstance(cf.get("oauthAccount"), dict):
                oa = cf["oauthAccount"]
                email = str(oa.get("emailAddress") or "").strip()
                if email:
                    logged_in = True
                    account_parts.append(_mask_email(email))
        except Exception:
            pass

    guard_root = home / ".claude-network-guard"
    guard_note = ""
    if (guard_root / "guard.py").is_file():
        if (guard_root / "hold.block").is_file():
            guard_note = "安全网关已锁定 (hold.block)"
        elif (guard_root / "status.json").is_file():
            try:
                st = json.loads((guard_root / "status.json").read_text(encoding="utf-8", errors="replace"))
                if st.get("allowed") is True:
                    guard_note = "隔离网关放行中"
                else:
                    guard_note = "隔离网关未放行"
            except Exception:
                guard_note = "已配置隔离网关"

    label = " · ".join(p for p in account_parts if p)
    if not label:
        label = "已登录 Claude OAuth" if logged_in else ("未登录 Claude Code" if bin_path else "未安装 claude CLI")
    if guard_note:
        label = f"{label} ({guard_note})"

    return {
        "id": "claude",
        "name": "Claude Code CLI",
        "installed": bool(bin_path),
        "binaryPath": bin_path,
        "version": version,
        "loggedIn": bool(bin_path and logged_in),
        "accountLabel": label,
        "guardNote": guard_note,
        "canLogin": bool(bin_path),
        "loginLabel": "隔离 OAuth 登录" if (guard_root / "guard.py").is_file() else "Claude OAuth 登录",
        "installHint": "运行 npm i -g @anthropic-ai/claude-code 或官方安装器",
    }


def _probe_codex_cli() -> dict[str, Any]:
    home = Path.home()
    appdata = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
    bin_path = ""
    try:
        from codex_cli_bridge import resolve_codex_cli_binary

        bin_path = resolve_codex_cli_binary()
    except Exception:
        bin_path = ""
    if not bin_path:
        bin_path = _find_cli_binary(
            "codex",
            [appdata / "npm" / "codex.cmd", appdata / "npm" / "codex.CMD"],
        )
    version = ""
    login_status_text = ""
    logged_in = False
    if bin_path:
        rc, out, _ = _run_silent([bin_path, "--version"], timeout=3.5)
        if rc == 0 and out:
            version = out.splitlines()[0].strip()[:48]
        rc_s, out_s, err_s = _run_silent([bin_path, "login", "status"], timeout=4.0)
        combined = (out_s or err_s).strip()
        if rc_s == 0 and combined:
            login_status_text = combined.splitlines()[0].strip()[:80]
            if "logged in" in combined.lower():
                logged_in = True

    auth_p = home / ".codex" / "auth.json"
    if not logged_in and auth_p.is_file():
        try:
            ad = json.loads(auth_p.read_text(encoding="utf-8", errors="replace"))
            if isinstance(ad, dict) and (ad.get("tokens") or ad.get("OPENAI_API_KEY")):
                logged_in = True
                mode = str(ad.get("auth_mode") or "auth.json").strip()
                login_status_text = login_status_text or f"已登录 ({mode})"
        except Exception:
            pass

    tier_note = ""
    cfg_toml = home / ".codex" / "config.toml"
    if cfg_toml.is_file():
        try:
            for ln in cfg_toml.read_text(encoding="utf-8", errors="replace").splitlines():
                clean = ln.split("#", 1)[0].strip()
                if clean.lower().startswith("service_tier"):
                    parts = clean.split("=", 1)
                    if len(parts) == 2:
                        val = parts[1].strip().strip('"').strip("'")
                        if val:
                            tier_note = f"默认档位: {val}"
                            break
        except Exception:
            pass

    label = login_status_text or ("已登录 Codex" if logged_in else ("未登录 Codex" if bin_path else "未安装 codex CLI"))
    if tier_note:
        label = f"{label} · {tier_note}"

    return {
        "id": "codex",
        "name": "OpenAI Codex CLI",
        "installed": bool(bin_path),
        "binaryPath": bin_path,
        "version": version,
        "loggedIn": bool(bin_path and logged_in),
        "accountLabel": label,
        "canLogin": bool(bin_path),
        "loginLabel": "运行 codex login",
        "installHint": "运行 npm i -g @openai/codex",
    }


def get_all_accounts_status(bridge: Any) -> dict[str, Any]:
    ag = _probe_antigravity_cli()
    cl = _probe_claude_cli()
    cx = _probe_codex_cli()

    gem_h = {}
    dot_h = {}
    try:
        gem_h = bridge.gemini_web.get_health(force=False) if getattr(bridge, "gemini_web", None) else {}
    except Exception:
        gem_h = {}
    try:
        dot_h = bridge.dot.get_health(force=False) if getattr(bridge, "dot", None) else {}
    except Exception:
        dot_h = {}

    gem = {
        "id": "gemini",
        "name": "Gemini 网页端 (CDP)",
        "installed": bool(gem_h.get("browserAvailable", True)),
        "version": f"CDP :{gem_h.get('cdpPort', 9225)}",
        "loggedIn": bool(gem_h.get("ready")),
        "accountLabel": (
            f"已登录就绪 · {gem_h.get('activeModel') or gem_h.get('model') or '默认模型'}"
            if gem_h.get("ready")
            else ("专用浏览器已开，等待登录 Google" if gem_h.get("browserRunning") else "专用浏览器未启动（点右侧登录）")
        ),
        "canLogin": True,
        "loginLabel": "打开登录窗口",
    }
    dot = {
        "id": "dot",
        "name": "OpenAI Dot (云端)",
        "installed": True,
        "version": f"channel:{dot_h.get('channel') or 'default'}",
        "loggedIn": bool(dot_h.get("online") and dot_h.get("subscribed")),
        "accountLabel": (
            "网关在线 · 已订阅实时事件"
            if (dot_h.get("online") and dot_h.get("subscribed"))
            else ("网关在线 · 待在 ChatGPT 订阅" if dot_h.get("online") else "本地网关未启动")
        ),
        "canLogin": True,
        "loginLabel": "前往 Dot 配置",
    }

    return {
        "ok": True,
        "checkedAtMs": int(time.time() * 1000),
        "accounts": [ag, cl, cx, gem, dot],
    }


def launch_cli_login(provider: str, plugin_root: Path) -> dict[str, Any]:
    """Open an interactive login terminal window for `claude`, `codex`, or `antigravity`."""
    prov = str(provider or "").strip().lower()
    if prov not in ("antigravity", "claude", "codex"):
        return {"ok": False, "error": f"不支持的 CLI 登录目标：{provider}"}

    if os.name != "nt":
        return {"ok": False, "error": "当前一键终端登录仅支持 Windows 平台，请在系统终端运行对应登录命令。"}

    create_console = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)

    if prov == "claude":
        script = plugin_root / "claude_cli_login.ps1"
        if script.is_file():
            cmd = ["powershell.exe", "-NoExit", "-ExecutionPolicy", "Bypass", "-File", str(script)]
        else:
            cmd = [
                "powershell.exe",
                "-NoExit",
                "-Command",
                "Write-Host '正在启动 Claude Code OAuth 登录...' -ForegroundColor Cyan; claude auth login --claudeai",
            ]
        subprocess.Popen(cmd, cwd=str(plugin_root), creationflags=create_console)
        return {
            "ok": True,
            "provider": "claude",
            "message": "已弹出 Claude Code 隔离 OAuth 登录终端；请复制终端里的授权链接到隔离浏览器完成登录，完成后点击「刷新检测」。",
        }

    if prov == "codex":
        ps_cmd = (
            "Write-Host '=== OpenAI Codex CLI 官方登录 ===' -ForegroundColor Cyan; "
            "Write-Host '请在浏览器或终端按提示完成登录授权（不会开启 fast 档位）。' -ForegroundColor Gray; "
            "codex login; "
            "Write-Host ''; Write-Host '登录状态校验：' -ForegroundColor Green; codex login status; "
            "Write-Host '完成后可直接关闭此窗口，并回到多端协同台点击「刷新检测」。' -ForegroundColor Cyan"
        )
        subprocess.Popen(
            ["powershell.exe", "-NoExit", "-Command", ps_cmd],
            cwd=str(plugin_root),
            creationflags=create_console,
        )
        return {
            "ok": True,
            "provider": "codex",
            "message": "已打开 OpenAI Codex 官方登录终端（codex login），完成浏览器授权后点击「刷新检测」即可。",
        }

    # antigravity (`agy`)
    ps_cmd = (
        "Write-Host '=== Antigravity CLI (agy) 登录与自检 ===' -ForegroundColor Cyan; "
        "Write-Host '提示：若未登录，请在启动后的 agy 交互界面输入 /login 按指引完成账号授权，完成后按 Ctrl+C 退出并回到协同台点击刷新。' -ForegroundColor Gray; "
        "agy"
    )
    subprocess.Popen(
        ["powershell.exe", "-NoExit", "-Command", ps_cmd],
        cwd=str(plugin_root),
        creationflags=create_console,
    )
    return {
        "ok": True,
        "provider": "antigravity",
        "message": "已打开 Antigravity CLI (agy) 交互登录终端，完成登录后点击「刷新检测」。",
    }
