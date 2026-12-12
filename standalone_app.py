#!/usr/bin/env python3
"""Standalone Native Desktop App & Web/LAN Server for 多端协同台 (v4.5.0).

Uses native Windows WebView2 via `pywebview` (zero Edge browser profile, zero browser
welcome/settings popups, native Win32 dark titlebar + custom icon + dedicated taskbar AppID
+ close-to-tray!). Gracefully falls back to Edge/Chrome `--app` mode only if `pywebview`
is unavailable.

Usage:
  python standalone_app.py              # Launch native desktop app (or focus existing window!)
  python standalone_app.py --daemon     # Run persistent local HTTP + WebSocket daemon + tray only
  python standalone_app.py --lan        # Bind 0.0.0.0 so phone/tablet on LAN can connect with token
  python standalone_app.py --no-window  # Run headless server in foreground without window
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

from hub_http_server import (
    DEFAULT_STANDALONE_HOST,
    DEFAULT_STANDALONE_PORT,
    HubStandaloneServer,
    get_or_create_standalone_token,
    get_standalone_runtime_info,
    _data_dir,
)


def _health_check(port: int, timeout: float = 1.0) -> dict | None:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/health", timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None


def _request_existing_show_window(port: int, token: str) -> bool:
    """Ask an already-running native desktop instance to restore/focus its window."""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/show-window",
            data=b"{}",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req, timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return bool(data.get("shown"))
    except Exception:
        return False


def _copy_text_to_clipboard(text: str) -> None:
    if not text or os.name != "nt":
        return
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


def _find_app_browser() -> str:
    candidates: list[Path] = []
    if os.name == "nt":
        pf = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        pf86 = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        local = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        candidates.extend(
            [
                pf / "Google" / "Chrome" / "Application" / "chrome.exe",
                pf86 / "Google" / "Chrome" / "Application" / "chrome.exe",
                local / "Google" / "Chrome" / "Application" / "chrome.exe",
                pf86 / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                pf / "Microsoft" / "Edge" / "Application" / "msedge.exe",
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


def _launch_browser_app_fallback(url: str) -> bool:
    """Fallback launcher if pywebview isn't installed (suppresses browser first-run popups)."""
    browser = _find_app_browser()
    profile_dir = _data_dir() / "app-browser"
    profile_dir.mkdir(parents=True, exist_ok=True)
    if browser:
        cmd = [
            browser,
            f"--app={url}",
            f"--user-data-dir={profile_dir}",
            "--window-size=1480,920",
            "--no-first-run",
            "--disable-fre",
            "--disable-sync",
            "--no-default-browser-check",
            "--disable-features=TranslateUI,msEdgeSidebarV2",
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
    if os.name == "nt":
        os.startfile(url)  # type: ignore[attr-defined]
        return True
    return False


def _find_desktop_venv_python() -> str:
    if os.name != "nt":
        return ""
    base = _data_dir() / "desktop-venv" / "Scripts"
    for exe in ("pythonw.exe", "python.exe"):
        p = base / exe
        if p.is_file():
            return str(p)
    return ""


def _has_pywebview() -> bool:
    try:
        import webview  # noqa: F401
        return True
    except Exception:
        return False


def launch_desktop_window(url: str, *, port: int = DEFAULT_STANDALONE_PORT, token: str = "") -> bool:
    """Open or focus the native desktop window (called from MCP Settings or CLI)."""
    if token and _request_existing_show_window(port, token):
        return True
    # Spawn native pywebview viewer window via desktop-venv if available
    venv_py = _find_desktop_venv_python()
    if venv_py:
        cmd = [venv_py, str(Path(__file__).resolve()), "--window-only", "--url", url, "--port", str(port)]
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
            )
        subprocess.Popen(cmd, **kwargs)
        return True
    return _launch_browser_app_fallback(url)


APP_USER_MODEL_ID = "MultiAIHub.Independent.Desktop.v1"


def _set_windows_app_user_model_id() -> None:
    """Assign a dedicated Win32 AppUserModelID BEFORE creating any window/tray.

    Prevents Windows 11 taskbar from grouping/stacking our pythonw.exe desktop window
    under other pythonw.exe apps or browsers.
    """
    if os.name != "nt":
        return
    try:
        shell32 = ctypes.windll.shell32
        shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [ctypes.c_wchar_p]
        shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:
        pass


def _find_own_webview_hwnd(title_match: str) -> int:
    """Locate our own process's top-level WebView2 HWND safely on 64-bit Windows."""
    if os.name != "nt":
        return 0
    user32 = ctypes.windll.user32
    user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
    user32.FindWindowW.restype = ctypes.c_void_p
    hwnd = int(user32.FindWindowW(None, title_match) or 0)
    if hwnd:
        return hwnd

    my_pid = os.getpid()
    found: list[int] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    user32.EnumWindows.argtypes = [WNDENUMPROC, ctypes.c_void_p]
    user32.EnumWindows.restype = ctypes.c_bool
    user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    user32.GetWindowThreadProcessId.restype = ctypes.c_ulong
    user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    user32.IsWindowVisible.restype = ctypes.c_bool
    user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int

    def _cb(h: int, _lp: int) -> bool:
        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
        if pid.value == my_pid and user32.IsWindowVisible(h):
            n = user32.GetWindowTextLengthW(h)
            if n > 0:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(h, buf, n + 1)
                if "多端协同台" in buf.value or buf.value == title_match:
                    found.append(int(h))
                    return False
        return True

    try:
        user32.EnumWindows(WNDENUMPROC(_cb), 0)
    except Exception:
        pass
    return found[0] if found else 0


def _apply_win32_dark_chrome_and_icon(title_match: str, ico_path: Path | None) -> None:
    """Apply Windows 11 native dark titlebar (DWMWA_USE_IMMERSIVE_DARK_MODE) and custom .ico icon."""
    if os.name != "nt":
        return
    try:
        user32 = ctypes.windll.user32
        dwmapi = ctypes.windll.dwmapi
        hwnd = 0
        for _ in range(30):
            hwnd = _find_own_webview_hwnd(title_match)
            if hwnd:
                break
            time.sleep(0.15)
        if not hwnd:
            return

        # Enable native dark titlebar (attr 20 on Win11/Win10 2004+, attr 19 fallback)
        dark = ctypes.c_int(1)
        dwmapi.DwmSetWindowAttribute.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_uint,
        ]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
        for attr in (20, 19):
            try:
                dwmapi.DwmSetWindowAttribute(
                    ctypes.c_void_p(hwnd),
                    ctypes.c_uint(attr),
                    ctypes.byref(dark),
                    ctypes.sizeof(dark),
                )
            except Exception:
                pass

        # Apply custom anime hub_icon.ico to titlebar & taskbar with 64-bit safe ctypes signatures
        if ico_path and ico_path.is_file():
            IMAGE_ICON = 1
            LR_LOADFROMFILE = 0x0010
            WM_SETICON = 0x0080
            user32.LoadImageW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_wchar_p,
                ctypes.c_uint,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint,
            ]
            user32.LoadImageW.restype = ctypes.c_void_p
            user32.SendMessageW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint,
                ctypes.c_size_t,
                ctypes.c_void_p,
            ]
            user32.SendMessageW.restype = ctypes.c_ssize_t
            for icon_type, sz in ((1, 32), (0, 16)):
                hicon = user32.LoadImageW(None, str(ico_path), IMAGE_ICON, sz, sz, LR_LOADFROMFILE)
                if hicon:
                    user32.SendMessageW(ctypes.c_void_p(hwnd), WM_SETICON, icon_type, ctypes.c_void_p(hicon))
    except Exception:
        pass


def _run_native_webview_window(
    url: str,
    title: str,
    *,
    close_to_tray: bool = False,
    on_real_quit: object | None = None,
    window_holder: list | None = None,
) -> None:
    """Run native Windows WebView2 window using pywebview (must run on main thread)."""
    _set_windows_app_user_model_id()
    import webview

    ico_path = Path(__file__).with_name("hub_icon.ico")
    wv_storage = _data_dir() / "webview2-profile"
    wv_storage.mkdir(parents=True, exist_ok=True)
    quitting = {"flag": False}

    win = webview.create_window(
        title=title,
        url=url,
        width=1480,
        height=920,
        min_size=(900, 620),
        background_color="#0e0e11",
        text_select=True,
    )
    if window_holder is not None:
        window_holder.append((win, quitting))

    if close_to_tray:
        def _on_closing() -> bool:
            if quitting["flag"]:
                return True
            try:
                win.hide()
            except Exception:
                pass
            return False  # Cancel close -> hide silently to system tray!

        win.events.closing += _on_closing

    def _on_shown() -> None:
        threading.Thread(
            target=_apply_win32_dark_chrome_and_icon,
            args=(title, ico_path if ico_path.is_file() else None),
            daemon=True,
        ).start()

    win.events.shown += _on_shown
    start_kwargs: dict = {
        "gui": "edgechromium",
        "storage_path": str(wv_storage),
        "private_mode": False,
    }
    if ico_path.is_file():
        start_kwargs["icon"] = str(ico_path)
    webview.start(**start_kwargs)
    if callable(on_real_quit):
        on_real_quit()


def run_standalone_native(host: str, port: int, *, headless_daemon: bool = False) -> None:
    """Run persistent Hub backend + Windows System Tray + Native WebView2 window in one cohesive desktop app."""
    from server import BOOT_PLUGIN_VERSION, AppServerBridge, dispatch_tool, load_monitor_html
    from win_tray import WindowsTrayIcon

    stop_flag = False
    window_holder: list = []
    win_title = f"多端协同台 v{BOOT_PLUGIN_VERSION}"

    def _show_native_window() -> None:
        if window_holder:
            win, _q = window_holder[0]
            try:
                win.show()
                win.restore()
            except Exception:
                pass
            return
        info_now = get_standalone_runtime_info()
        launch_desktop_window(info_now["localUrl"], port=port, token=info_now["token"])

    def _trigger_quit(*_args: object) -> None:
        nonlocal stop_flag
        stop_flag = True
        if window_holder:
            win, q = window_holder[0]
            q["flag"] = True
            try:
                win.destroy()
            except Exception:
                pass

    bridge = AppServerBridge()
    bridge._gateway_boot_started = True
    srv = HubStandaloneServer(
        bridge,
        dispatch_tool,
        load_monitor_html,
        host=host,
        port=port,
        version=BOOT_PLUGIN_VERSION,
        on_shutdown=_trigger_quit,
        on_show_window=_show_native_window,
    )
    if not srv.start():
        raise RuntimeError(f"无法监听 {host}:{port}（端口可能已被占用）")

    bridge.mark_ui_host()
    # HTTP desktop hosts do not pass through McpStdioServer.run(). They need
    # the same lease renewal and durable handoff consumer as the IDE host.
    bridge.start_handoff_watcher()
    info = get_standalone_runtime_info()
    ico_path = Path(__file__).with_name("hub_icon.ico")
    tray = WindowsTrayIcon(
        tooltip=f"多端协同台 v{BOOT_PLUGIN_VERSION} · 独立版 (:{port})",
        icon_path=ico_path if ico_path.is_file() else None,
        status_label_fn=lambda: f"多端协同台 v{BOOT_PLUGIN_VERSION} · :{port} ({srv.ws_client_count()} 窗口在线)",
        on_open_window=_show_native_window,
        on_open_browser=lambda: os.startfile(info["localUrl"]) if os.name == "nt" else None,  # type: ignore[attr-defined]
        on_copy_local_url=lambda: _copy_text_to_clipboard(info["localUrl"]),
        on_copy_lan_url=(lambda: _copy_text_to_clipboard(info["lanUrl"])) if info.get("lanUrl") else None,
        on_quit=_trigger_quit,
    )
    tray.start()

    try:
        signal.signal(signal.SIGINT, _trigger_quit)
        signal.signal(signal.SIGTERM, _trigger_quit)
    except Exception:
        pass

    try:
        if not headless_daemon and _has_pywebview():
            # Native Win32 WebView2 main loop — close button minimizes to tray, tray Quit exits cleanly!
            _run_native_webview_window(
                info["localUrl"],
                win_title,
                close_to_tray=True,
                on_real_quit=_trigger_quit,
                window_holder=window_holder,
            )
        else:
            if not headless_daemon:
                _launch_browser_app_fallback(info["localUrl"])
            while not stop_flag:
                time.sleep(0.4)
    finally:
        bridge.stop_waits()
        tray.stop()
        srv.stop()


def main() -> None:
    _set_windows_app_user_model_id()
    parser = argparse.ArgumentParser(description="多端协同台独立原生桌面软件 (v4.5.0)")
    parser.add_argument("--daemon", action="store_true", help="仅后台常驻服务 + 系统托盘（不主动弹窗）")
    parser.add_argument("--no-window", action="store_true", help="同 --daemon，前台无窗口运行")
    parser.add_argument("--window-only", action="store_true", help="仅打开原生 WebView2 窗口连接到已有后台")
    parser.add_argument("--url", default="", help="配合 --window-only 使用的目标 URL")
    parser.add_argument("--lan", action="store_true", help="允许局域网/手机通过令牌访问 (0.0.0.0)")
    parser.add_argument("--host", default="", help="监听主机（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=DEFAULT_STANDALONE_PORT, help="监听端口（默认 8768）")
    args = parser.parse_args()

    host = args.host.strip() or ("0.0.0.0" if args.lan else DEFAULT_STANDALONE_HOST)
    port = int(args.port or DEFAULT_STANDALONE_PORT)
    tok = get_or_create_standalone_token()
    local_url = args.url.strip() or f"http://127.0.0.1:{port}/?token={urllib.parse.quote(tok)}"

    if args.window_only:
        if _has_pywebview():
            _run_native_webview_window(local_url, "多端协同台 · 独立窗口", close_to_tray=False)
        else:
            _launch_browser_app_fallback(local_url)
        return

    # Single-instance check: if daemon is already alive on :port, just bring its window to front (or open a native viewer)!
    health = _health_check(port)
    if health and health.get("service") != "codex-app-bridge-standalone" and not health.get("hubDesktop"):
        raise RuntimeError(f"端口 {port} 已被另一服务占用，请指定不同端口。")
    if health:
        if args.daemon or args.no_window:
            return
        if _request_existing_show_window(port, tok):
            return
        if _has_pywebview():
            _run_native_webview_window(local_url, "多端协同台 · 独立窗口", close_to_tray=False)
        else:
            _launch_browser_app_fallback(local_url)
        return

    run_standalone_native(host, port, headless_daemon=bool(args.daemon or args.no_window))


if __name__ == "__main__":
    main()
