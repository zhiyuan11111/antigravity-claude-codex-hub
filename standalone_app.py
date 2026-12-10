#!/usr/bin/env python3
"""Standalone Desktop & Web/Mobile Application Launcher for 多端协同台 (v4.0.0).

Usage:
  python standalone_app.py              # Start daemon (if needed) + open native frameless desktop window
  python standalone_app.py --daemon     # Run persistent local HTTP + WebSocket daemon only
  python standalone_app.py --lan        # Bind 0.0.0.0 so phone/tablet on LAN can also connect with token
  python standalone_app.py --no-window  # Run server in foreground without opening desktop window
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import urllib.parse
import urllib.request

from hub_http_server import (
    DEFAULT_STANDALONE_HOST,
    DEFAULT_STANDALONE_PORT,
    HubStandaloneServer,
    get_or_create_standalone_token,
    get_standalone_runtime_info,
)


def _health_check(port: int, timeout: float = 1.0) -> dict | None:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/health", timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None


def _find_app_browser() -> str:
    candidates: list[Path] = []
    if os.name == "nt":
        pf = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        pf86 = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        local = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        # Prefer Edge or Chrome for crisp native --app desktop window
        candidates.extend(
            [
                pf86 / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                pf / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                pf / "Google" / "Chrome" / "Application" / "chrome.exe",
                pf86 / "Google" / "Chrome" / "Application" / "chrome.exe",
                local / "Google" / "Chrome" / "Application" / "chrome.exe",
                local / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            ]
        )
    else:
        for name in ("google-chrome", "chromium", "microsoft-edge"):
            found = shutil.which(name)
            if found:
                return found
    for p in candidates:
        if p.is_file():
            return str(p)
    return ""


def launch_desktop_window(url: str) -> bool:
    """Open the Hub in a dedicated frameless native app window (Edge/Chrome --app mode)."""
    browser = _find_app_browser()
    profile_dir = Path.home() / ".codex-hub-desktop-app"
    profile_dir.mkdir(parents=True, exist_ok=True)
    if browser:
        cmd = [
            browser,
            f"--app={url}",
            f"--user-data-dir={profile_dir}",
            "--window-size=1480,920",
            "--disable-features=TranslateUI",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        kwargs: dict = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "DETACHED_PROCESS", 0)
            )
        subprocess.Popen(cmd, **kwargs)
        return True
    # Fallback to system default browser
    if os.name == "nt":
        os.startfile(url)  # type: ignore[attr-defined]
        return True
    return False


def _spawn_background_daemon(host: str, port: int) -> None:
    """Launch `standalone_app.py --daemon` completely hidden in the background."""
    py = sys.executable
    if os.name == "nt":
        pyw = Path(py).with_name("pythonw.exe")
        if pyw.is_file():
            py = str(pyw)
    cmd = [py, str(Path(__file__).resolve()), "--daemon", "--host", host, "--port", str(port)]
    kwargs: dict = {
        "cwd": str(Path(__file__).resolve().parent),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    subprocess.Popen(cmd, **kwargs)


def _copy_text_to_clipboard(text: str) -> None:
    if not text:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command", "Set-Clipboard -Value $input"],
                input=text,
                text=True,
                encoding="utf-8",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                timeout=3.0,
            )
        except Exception:
            pass


def run_daemon(host: str, port: int, *, open_window: bool = False) -> None:
    """Run the persistent Hub backend (AppServerBridge + HTTP/WebSocket server + Windows System Tray)."""
    from server import BOOT_PLUGIN_VERSION, AppServerBridge, dispatch_tool, load_monitor_html
    from win_tray import WindowsTrayIcon

    stop_flag = False

    def _trigger_stop(*_args: object) -> None:
        nonlocal stop_flag
        stop_flag = True

    bridge = AppServerBridge()
    bridge.mark_ui_host()
    srv = HubStandaloneServer(
        bridge,
        dispatch_tool,
        load_monitor_html,
        host=host,
        port=port,
        version=BOOT_PLUGIN_VERSION,
        on_shutdown=_trigger_stop,
    )
    if not srv.start():
        raise RuntimeError(f"无法监听 {host}:{port}（端口可能已被占用）")

    info = get_standalone_runtime_info()
    print(f"[多端协同台 v{BOOT_PLUGIN_VERSION}] 独立服务已启动：{info['baseUrl']}", flush=True)
    if info.get("lanUrl"):
        print(f"[多端协同台] 局域网/手机访问：{info['lanUrl']}", flush=True)

    ico_path = Path(__file__).with_name("hub_icon.ico")
    tray = WindowsTrayIcon(
        tooltip=f"多端协同台 v{BOOT_PLUGIN_VERSION} · 独立版 (:{port})",
        icon_path=ico_path if ico_path.is_file() else None,
        status_label_fn=lambda: f"多端协同台 v{BOOT_PLUGIN_VERSION} · :{port} ({srv.ws_client_count()} 窗口在线)",
        on_open_window=lambda: launch_desktop_window(info["localUrl"]),
        on_open_browser=lambda: os.startfile(info["localUrl"]) if os.name == "nt" else None,  # type: ignore[attr-defined]
        on_copy_local_url=lambda: _copy_text_to_clipboard(info["localUrl"]),
        on_copy_lan_url=(lambda: _copy_text_to_clipboard(info["lanUrl"])) if info.get("lanUrl") else None,
        on_quit=_trigger_stop,
    )
    tray.start()

    if open_window:
        launch_desktop_window(info["localUrl"])

    try:
        signal.signal(signal.SIGINT, _trigger_stop)
        signal.signal(signal.SIGTERM, _trigger_stop)
    except Exception:
        pass

    try:
        while not stop_flag:
            time.sleep(0.4)
    finally:
        tray.stop()
        srv.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="多端协同台独立桌面软件启动器 (v4.0.0)")
    parser.add_argument("--daemon", action="store_true", help="以常驻后台服务模式运行")
    parser.add_argument("--foreground", action="store_true", help="前台运行服务并打开桌面窗口")
    parser.add_argument("--no-window", action="store_true", help="仅启动前台服务不弹窗口")
    parser.add_argument("--lan", action="store_true", help="允许局域网/手机通过令牌访问 (0.0.0.0)")
    parser.add_argument("--host", default="", help="监听主机（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=DEFAULT_STANDALONE_PORT, help="监听端口（默认 8768）")
    args = parser.parse_args()

    host = args.host.strip() or ("0.0.0.0" if args.lan else DEFAULT_STANDALONE_HOST)
    port = int(args.port or DEFAULT_STANDALONE_PORT)
    tok = get_or_create_standalone_token()
    local_url = f"http://127.0.0.1:{port}/?token={urllib.parse.quote(tok)}"

    if args.daemon:
        if _health_check(port):
            return
        run_daemon(host, port, open_window=False)
        return

    if args.foreground or args.no_window:
        run_daemon(host, port, open_window=not args.no_window)
        return

    # Default desktop app launch: reuse existing daemon if alive, otherwise spawn silent daemon + open native window
    if not _health_check(port):
        _spawn_background_daemon(host, port)
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            time.sleep(0.25)
            if _health_check(port, timeout=0.6):
                break
    launch_desktop_window(local_url)


if __name__ == "__main__":
    main()
