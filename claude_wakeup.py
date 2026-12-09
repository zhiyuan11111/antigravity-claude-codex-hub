#!/usr/bin/env python3
"""Safe Win32/clipboard wakeup & window control helper for an already-running Claude Desktop.

Strictly NEVER launches Claude.exe (so the user's `Claude 安全联网` guard flow is
always respected), never attaches CDP, and never injects JavaScript.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import subprocess
import time
from typing import Any


if os.name == "nt":
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel32.ReleaseMutex.restype = wintypes.BOOL

    SW_SHOW = 5
    SW_RESTORE = 9
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    TH32CS_SNAPPROCESS = 0x00000002

    INPUT_MOUSE = 0
    INPUT_KEYBOARD = 1
    KEYEVENTF_KEYUP = 0x0002
    MOUSEEVENTF_LEFTDOWN = 0x0002
    MOUSEEVENTF_LEFTUP = 0x0004
    VK_CONTROL = 0x11
    VK_RETURN = 0x0D
    VK_ESCAPE = 0x1B
    VK_N = 0x4E
    VK_V = 0x56

    ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    class POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", wintypes.LONG),
            ("top", wintypes.LONG),
            ("right", wintypes.LONG),
            ("bottom", wintypes.LONG),
        ]

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ULONG_PTR),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wintypes.DWORD),
            ("wParamL", wintypes.WORD),
            ("wParamH", wintypes.WORD),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]

    # Explicit 64-bit safe argtypes/restype for kernel32 & user32
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL
    kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalSize.restype = ctypes.c_size_t

    ole32.OleDuplicateData.argtypes = [wintypes.HANDLE, wintypes.WORD, wintypes.UINT]
    ole32.OleDuplicateData.restype = wintypes.HANDLE
    gdi32.DeleteObject.argtypes = [wintypes.HANDLE]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.CopyEnhMetaFileW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR]
    gdi32.CopyEnhMetaFileW.restype = wintypes.HANDLE
    gdi32.DeleteEnhMetaFile.argtypes = [wintypes.HANDLE]
    gdi32.DeleteEnhMetaFile.restype = wintypes.BOOL

    user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL
    user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    user32.SetCursorPos.restype = wintypes.BOOL

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.EnumClipboardFormats.argtypes = [wintypes.UINT]
    user32.EnumClipboardFormats.restype = wintypes.UINT
    user32.GetClipboardSequenceNumber.argtypes = []
    user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT


def _get_claude_pids() -> list[int]:
    """Fast pure-Win32 enumeration of running `claude.exe` process IDs (zero subprocesses)."""
    if os.name != "nt":
        return []
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == ctypes.c_void_p(-1).value:
        return []
    pids: list[int] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            while True:
                exe = (entry.szExeFile or "").lower()
                if exe == "claude.exe":
                    pids.append(int(entry.th32ProcessID))
                if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snap)
    return pids


def inspect_claude_window() -> dict[str, Any]:
    """Inspect whether Claude Desktop is running and whether its main window is visible or in tray."""
    if os.name != "nt":
        return {"online": False, "windowState": "offline", "hwnd": 0, "pid": 0, "title": ""}

    pids = _get_claude_pids()
    if not pids:
        return {"online": False, "windowState": "offline", "hwnd": 0, "pid": 0, "title": ""}

    pid_set = set(pids)
    visible_match: dict[str, Any] | None = None
    hidden_match: dict[str, Any] | None = None

    def _cb(hwnd: int, _lparam: int) -> bool:
        nonlocal visible_match, hidden_match
        win_pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
        if win_pid.value not in pid_set:
            return True

        cls_buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(hwnd, cls_buf, 128)
        cls_name = cls_buf.value or ""
        if cls_name != "Chrome_WidgetWin_1":
            return True

        tlen = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if tlen > 0:
            tbuf = ctypes.create_unicode_buffer(tlen + 1)
            user32.GetWindowTextW(hwnd, tbuf, tlen + 1)
            title = (tbuf.value or "").strip()

        if title.startswith("Developer Tools"):
            return True

        rect = RECT()
        width = 0
        height = 0
        if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            width = rect.right - rect.left
            height = rect.bottom - rect.top

        is_vis = bool(user32.IsWindowVisible(hwnd))
        if is_vis:
            # Prefer a titled or reasonably sized main chat window over tiny helper overlays
            if visible_match is None or (title and not visible_match.get("title")) or (width >= 300 and height >= 200):
                visible_match = {
                    "online": True,
                    "windowState": "visible",
                    "hwnd": int(hwnd),
                    "pid": int(win_pid.value),
                    "title": title or "Claude",
                }
        else:
            if hidden_match is None or (title and not hidden_match.get("title")) or (width >= 300 and height >= 200):
                hidden_match = {
                    "online": True,
                    "windowState": "tray",
                    "hwnd": int(hwnd),
                    "pid": int(win_pid.value),
                    "title": title or "Claude (托盘隐藏)",
                }
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    if visible_match is not None:
        return visible_match
    if hidden_match is not None:
        return hidden_match
    return {
        "online": True,
        "windowState": "tray",
        "hwnd": 0,
        "pid": pids[0],
        "title": "Claude (系统托盘)",
    }


def _restore_and_foreground(hwnd: int) -> bool:
    if not user32.IsWindowVisible(hwnd):
        user32.ShowWindow(hwnd, SW_SHOW)
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    for _ in range(3):
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.12)
        if int(user32.GetForegroundWindow() or 0) == int(hwnd):
            return True
    return int(user32.GetForegroundWindow() or 0) == int(hwnd)


def _open_clipboard(hwnd: int) -> bool:
    for _ in range(5):
        if user32.OpenClipboard(hwnd):
            return True
        time.sleep(0.03)
    return False


def _duplicate_clipboard_format(fmt: int, handle: int) -> int | None:
    if not handle:
        return None
    if fmt == 14:  # CF_ENHMETAFILE
        return gdi32.CopyEnhMetaFileW(handle, None)
    if fmt in (3, 0x80, 0x83, 0x8E) or 0x0200 <= fmt <= 0x03FF:
        # Owner-managed formats may contain pointers or non-copyable handles.
        return None
    if fmt not in (2, 9, 0x82) and not kernel32.GlobalSize(handle):
        return None
    return ole32.OleDuplicateData(handle, 2 if fmt == 0x82 else fmt, GMEM_MOVEABLE)


def _free_clipboard_format(fmt: int, handle: int) -> None:
    if fmt in (2, 9, 0x82):  # CF_BITMAP, CF_PALETTE, CF_DSPBITMAP
        gdi32.DeleteObject(handle)
    elif fmt == 14:
        gdi32.DeleteEnhMetaFile(handle)
    else:
        kernel32.GlobalFree(handle)


class _ClipboardPaste:
    """Snapshot clipboard formats and restore only while we still own that revision."""

    def __init__(self) -> None:
        self.hwnd = 0
        self.sequence = 0
        self.formats: dict[int, int] = {}

    def install(self, text: str) -> bool:
        # A message-only owner avoids NULL clipboard ownership and does not change focus.
        self.hwnd = user32.CreateWindowExW(0, "STATIC", "", 0, 0, 0, 0, 0, wintypes.HWND(-3), None, None, None)
        if not self.hwnd or not _open_clipboard(self.hwnd):
            return False
        try:
            fmt = 0
            while True:
                ctypes.set_last_error(0)
                fmt = user32.EnumClipboardFormats(fmt)
                if not fmt:
                    if ctypes.get_last_error():
                        return False
                    break
                backup = _duplicate_clipboard_format(fmt, user32.GetClipboardData(fmt))
                if not backup:
                    return False
                self.formats[fmt] = backup

            encoded = (text + "\x00").encode("utf-16-le")
            handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
            if not handle:
                return False
            try:
                ptr = kernel32.GlobalLock(handle)
                if not ptr:
                    return False
                try:
                    ctypes.memmove(ptr, encoded, len(encoded))
                finally:
                    kernel32.GlobalUnlock(handle)
                if not user32.EmptyClipboard():
                    return False
                if not user32.SetClipboardData(CF_UNICODETEXT, handle):
                    self._restore_open_clipboard()
                    return False
                handle = None  # Ownership transferred to Windows.
                self.sequence = user32.GetClipboardSequenceNumber()
                return True
            finally:
                if handle:
                    kernel32.GlobalFree(handle)
        finally:
            user32.CloseClipboard()

    def _restore_open_clipboard(self) -> bool:
        if not user32.EmptyClipboard():
            return False
        for fmt, handle in list(self.formats.items()):
            if user32.SetClipboardData(fmt, handle):
                del self.formats[fmt]
        return not self.formats

    def dispose(self) -> bool:
        restored = True
        try:
            if self.sequence and user32.GetClipboardSequenceNumber() == self.sequence:
                if not _open_clipboard(self.hwnd):
                    return False
                try:
                    if user32.GetClipboardSequenceNumber() == self.sequence:
                        restored = self._restore_open_clipboard()
                finally:
                    user32.CloseClipboard()
            return restored
        finally:
            for fmt, handle in self.formats.items():
                _free_clipboard_format(fmt, handle)
            self.formats.clear()
            if self.hwnd:
                user32.DestroyWindow(self.hwnd)


def _send_key_inputs(events: list[tuple[int, int]]) -> bool:
    arr = (INPUT * len(events))()
    for idx, (vk, flags) in enumerate(events):
        arr[idx].type = INPUT_KEYBOARD
        arr[idx].union.ki = KEYBDINPUT(vk, 0, flags, 0, 0)
    return user32.SendInput(len(events), arr, ctypes.sizeof(INPUT)) == len(events)


def _try_uia_focus_editor(hwnd: int) -> bool:
    """Best-effort UIA focus on Claude's Edit/Document composer without moving the mouse."""
    ps_script = f"""
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]{hwnd})
if ($null -eq $root) {{ exit 1 }}
$cond = New-Object System.Windows.Automation.OrCondition(
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Edit)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Document))
)
$els = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
$target = $null
$bestBottom = -1
foreach ($el in $els) {{
    try {{
        if ($el.Current.IsKeyboardFocusable -and -not $el.Current.IsOffscreen) {{
            $r = $el.Current.BoundingRectangle
            if ($r.Width -gt 120 -and $r.Height -gt 18 -and $r.Bottom -gt $bestBottom) {{
                $bestBottom = $r.Bottom
                $target = $el
            }}
        }}
    }} catch {{}}
}}
if ($null -ne $target) {{
    $target.SetFocus()
    Write-Output 'FOCUSED'
}}
"""
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            startupinfo=si,
        )
        return "FOCUSED" in (proc.stdout or "")
    except Exception:
        return False


def read_claude_model_state(hwnd: int = 0) -> dict[str, str]:
    """Read the currently selected Claude model & thinking effort via read-only UIA (no focus steal)."""
    if os.name != "nt":
        return {"model": "", "effort": ""}
    target_hwnd = int(hwnd or 0)
    if target_hwnd <= 0:
        info = inspect_claude_window()
        if not info.get("online") or info.get("windowState") != "visible":
            return {"model": "", "effort": ""}
        target_hwnd = int(info.get("hwnd") or 0)
    if target_hwnd <= 0:
        return {"model": "", "effort": ""}

    ps_script = f"""
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]{target_hwnd})
if ($null -eq $root) {{ exit 0 }}
$cond = New-Object System.Windows.Automation.OrCondition(
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Button)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Text))
)
$els = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
$model = ''
$effort = ''
foreach ($el in $els) {{
    try {{
        if ($el.Current.IsOffscreen) {{ continue }}
        $n = ($el.Current.Name -as [string]).Trim()
        if (-not $n -or $n.Length -gt 48) {{ continue }}
        if (-not $model -and $n -match '(Sonnet|Opus|Haiku)(\\s*[\\d.]+)?') {{
            $model = $matches[0].Trim()
        }}
        if (-not $effort -and $n -match '^(Off|Low|Medium|High|Extended)$') {{
            $effort = $matches[1]
        }}
    }} catch {{}}
}}
Write-Output ("MODEL=" + $model)
Write-Output ("EFFORT=" + $effort)
"""
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            startupinfo=si,
        )
        model_val = ""
        effort_val = ""
        for line in (proc.stdout or "").splitlines():
            if line.startswith("MODEL="):
                model_val = line[6:].strip()
            elif line.startswith("EFFORT="):
                effort_val = line[7:].strip()
        return {"model": model_val, "effort": effort_val}
    except Exception:
        return {"model": "", "effort": ""}


def set_claude_model_state(
    model_name: str = "",
    effort_name: str = "",
    restore_focus: bool = True,
) -> dict[str, Any]:
    """Best-effort UIA switch of Claude Desktop's model or thinking effort selector."""
    if os.name != "nt":
        return {"ok": False, "reason": "unsupported_os"}
    info = inspect_claude_window()
    if not info.get("online"):
        return {"ok": False, "reason": "claude_not_running", "hint": "Claude Desktop 未启动，已先保存偏好。"}
    hwnd = int(info.get("hwnd") or 0)
    if hwnd <= 0:
        return {"ok": False, "reason": "tray_no_hwnd", "hint": "Claude 窗口当前在系统托盘，已保存偏好，请打开窗口后生效。"}

    want_model = (model_name or "").strip()
    want_effort = (effort_name or "").strip()
    if not want_model and not want_effort:
        return {"ok": True, "skipped": True}

    prev_hwnd = user32.GetForegroundWindow()
    try:
        _restore_and_foreground(hwnd)
        # Escape single quotes safely for PowerShell literals
        ps_model = want_model.replace("'", "''")
        ps_effort = want_effort.replace("'", "''")
        ps_script = f"""
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]{hwnd})
if ($null -eq $root) {{ Write-Output 'ERR=no_root'; exit 0 }}

function Click-El($el) {{
    try {{
        $pat = $null
        if ($el.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$pat)) {{
            $pat.Invoke()
            return $true
        }}
    }} catch {{}}
    return $false
}}

function Select-From-Menu($triggerRegex, $targetText) {{
    if (-not $targetText) {{ return 'SKIP' }}
    $btnCond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Button)
    $btns = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $btnCond)
    $trigger = $null
    foreach ($b in $btns) {{
        try {{
            if ($b.Current.IsOffscreen) {{ continue }}
            $n = ($b.Current.Name -as [string]).Trim()
            if ($n -match $triggerRegex) {{ $trigger = $b; break }}
        }} catch {{}}
    }}
    if ($null -eq $trigger) {{ return 'NO_TRIGGER' }}
    if (-not (Click-El $trigger)) {{ return 'NO_INVOKE' }}
    Start-Sleep -Milliseconds 220
    $all = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
    foreach ($it in $all) {{
        try {{
            if ($it.Current.IsOffscreen -or -not $it.Current.IsEnabled) {{ continue }}
            $n = ($it.Current.Name -as [string]).Trim()
            $ct = $it.Current.ControlType.ProgrammaticName
            if (($ct -eq 'ControlType.MenuItem' -or $ct -eq 'ControlType.ListItem' -or $ct -eq 'ControlType.Button') -and $n -like "*$targetText*") {{
                if (Click-El $it) {{ return 'OK' }}
            }}
        }} catch {{}}
    }}
    return 'NOT_FOUND'
}}

$r1 = Select-From-Menu '(Sonnet|Opus|Haiku)' '{ps_model}'
Start-Sleep -Milliseconds 120
$r2 = Select-From-Menu '^(Off|Low|Medium|High|Extended)$' '{ps_effort}'
Write-Output ("MODEL_RES=" + $r1)
Write-Output ("EFFORT_RES=" + $r2)
"""
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            startupinfo=si,
        )
        m_res = "SKIP"
        e_res = "SKIP"
        for line in (proc.stdout or "").splitlines():
            if line.startswith("MODEL_RES="):
                m_res = line.split("=", 1)[1].strip()
            elif line.startswith("EFFORT_RES="):
                e_res = line.split("=", 1)[1].strip()

        ok_m = m_res in ("OK", "SKIP")
        ok_e = e_res in ("OK", "SKIP")
        if not (ok_m and ok_e):
            # Dismiss any open popup cleanly with Escape
            _send_key_inputs([(VK_ESCAPE, 0), (VK_ESCAPE, KEYEVENTF_KEYUP)])
            time.sleep(0.06)
            return {
                "ok": False,
                "modelResult": m_res,
                "effortResult": e_res,
                "hint": "已保存偏好，但当前 Claude 窗口/订阅方案未能自动切换到该档位（可在 Claude 窗口手动确认）。",
            }
        return {"ok": True, "modelResult": m_res, "effortResult": e_res}
    except Exception as exc:
        return {"ok": False, "hint": f"Claude 窗口切换异常: {exc}"}
    finally:
        if restore_focus and prev_hwnd and prev_hwnd != hwnd:
            user32.SetForegroundWindow(prev_hwnd)


def focus_claude_desktop() -> dict[str, Any]:
    """Restore (if minimized/hidden in tray) and bring Claude Desktop window to the foreground."""
    if os.name != "nt":
        return {"ok": False, "reason": "unsupported_os"}
    info = inspect_claude_window()
    if not info.get("online"):
        return {
            "ok": False,
            "reason": "claude_not_running",
            "hint": "请先通过桌面『Claude 安全联网』启动 Claude Desktop。",
        }
    hwnd = int(info.get("hwnd") or 0)
    if hwnd <= 0:
        return {
            "ok": False,
            "reason": "tray_no_hwnd",
            "hint": "Claude 正在右下角系统托盘运行，请点击托盘图标打开主窗口。",
        }
    _restore_and_foreground(hwnd)
    return {"ok": True, "windowState": "visible", "hwnd": hwnd, "title": info.get("title") or "Claude"}


def new_claude_chat(restore_focus: bool = True) -> dict[str, Any]:
    """Send Ctrl+N to the already-running Claude Desktop window to start a fresh chat."""
    if os.name != "nt":
        return {"ok": False, "reason": "unsupported_os"}
    info = inspect_claude_window()
    if not info.get("online"):
        return {
            "ok": False,
            "reason": "claude_not_running",
            "hint": "请先通过桌面『Claude 安全联网』启动 Claude Desktop。",
        }
    hwnd = int(info.get("hwnd") or 0)
    if hwnd <= 0:
        return {
            "ok": False,
            "reason": "tray_no_hwnd",
            "hint": "Claude 正在右下角系统托盘运行，请先点托盘图标显示窗口后再新开对话。",
        }
    prev_hwnd = user32.GetForegroundWindow()
    try:
        if not _restore_and_foreground(hwnd):
            return {
                "ok": False,
                "reason": "foreground_denied",
                "hint": "Windows 阻止了后台切窗，为防止误操作当前窗口已中止 Ctrl+N，请手动切到 Claude 窗口新开对话。",
            }
        _send_key_inputs(
            [
                (VK_CONTROL, 0),
                (VK_N, 0),
                (VK_N, KEYEVENTF_KEYUP),
                (VK_CONTROL, KEYEVENTF_KEYUP),
            ]
        )
        time.sleep(0.16)
        return {"ok": True, "hwnd": hwnd, "title": info.get("title") or "Claude"}
    finally:
        if restore_focus and prev_hwnd and prev_hwnd != hwnd:
            user32.SetForegroundWindow(prev_hwnd)


def wake_claude_desktop(trigger_text: str) -> dict[str, Any]:
    """Paste a short trigger phrase into an already-running Claude Desktop window and restore focus."""
    if os.name != "nt":
        return {"woke": False, "reason": "unsupported_os"}

    mutex = kernel32.CreateMutexW(None, False, r"Local\CodexAppBridge.ClaudeDesktopWake")
    if not mutex:
        return {"woke": False, "reason": "wake_mutex_unavailable"}
    try:
        # Both WAIT_OBJECT_0 and WAIT_ABANDONED grant ownership.
        if kernel32.WaitForSingleObject(mutex, 8000) not in (0, 0x80):
            return {"woke": False, "reason": "wake_busy"}
        try:
            return _wake_with_foreground_and_clipboard(trigger_text)
        finally:
            kernel32.ReleaseMutex(mutex)
    finally:
        kernel32.CloseHandle(mutex)


def _wake_with_foreground_and_clipboard(trigger_text: str) -> dict[str, Any]:
    info = inspect_claude_window()
    if not info.get("online"):
        return {
            "woke": False,
            "reason": "claude_not_running",
            "hint": "任务已写入待办队列。请先双击桌面『Claude 安全联网』打开 Claude Desktop。",
        }

    claude_hwnd = int(info.get("hwnd") or 0)
    if claude_hwnd <= 0:
        return {
            "woke": False,
            "reason": "tray_no_hwnd",
            "hint": "任务已入队，但 Claude 窗口当前收缩在系统托盘，请点击托盘图标打开窗口后继续。",
        }

    prev_hwnd = user32.GetForegroundWindow()
    clipboard = _ClipboardPaste()
    prev_cursor = POINT()
    has_cursor = bool(user32.GetCursorPos(ctypes.byref(prev_cursor)))

    try:
        if not _restore_and_foreground(claude_hwnd):
            return {
                "woke": False,
                "reason": "foreground_denied",
                "hwnd": claude_hwnd,
                "hint": "任务已入队，但 Windows 阻止了后台切窗；为防止误粘贴到当前窗口（如 IDE）已安全中止自动输入，请切到 Claude 窗口或改用「Claude Code CLI (隔离)」模式。",
            }

        focused = _try_uia_focus_editor(claude_hwnd)
        # Re-verify foreground window right before any mouse click or keystroke!
        if int(user32.GetForegroundWindow() or 0) != int(claude_hwnd):
            return {
                "woke": False,
                "reason": "foreground_lost",
                "hwnd": claude_hwnd,
                "hint": "切窗焦点丢失，为防止误粘贴到其他窗口已中止唤醒；请切到 Claude 窗口或改用「Claude Code CLI (隔离)」模式。",
            }
        if not focused:
            rect = RECT()
            if user32.GetWindowRect(claude_hwnd, ctypes.byref(rect)):
                click_x = int(rect.left + (rect.right - rect.left) * 0.50)
                click_y = int(rect.bottom - 72)
                user32.SetCursorPos(click_x, click_y)
                click_arr = (INPUT * 2)()
                click_arr[0].type = INPUT_MOUSE
                click_arr[0].union.mi = MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTDOWN, 0, 0)
                click_arr[1].type = INPUT_MOUSE
                click_arr[1].union.mi = MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTUP, 0, 0)
                user32.SendInput(2, click_arr, ctypes.sizeof(INPUT))
                time.sleep(0.06)

        if int(user32.GetForegroundWindow() or 0) != int(claude_hwnd):
            return {
                "woke": False,
                "reason": "foreground_lost",
                "hwnd": claude_hwnd,
                "hint": "发送前检测到焦点已离开 Claude 窗口，已中止粘贴防止串台。",
            }

        if not clipboard.install(trigger_text):
            return {
                "woke": False, "reason": "clipboard_snapshot_unavailable", "hwnd": claude_hwnd,
                "hint": "任务已入队。剪贴板当前无法安全备份，请在 Claude 中领取任务。",
            }
        if (user32.GetForegroundWindow() != claude_hwnd
                or user32.GetClipboardSequenceNumber() != clipboard.sequence):
            return {"woke": False, "reason": "input_context_changed", "hwnd": claude_hwnd}
        pasted = _send_key_inputs(
            [
                (VK_CONTROL, 0),
                (VK_V, 0),
                (VK_V, KEYEVENTF_KEYUP),
                (VK_CONTROL, KEYEVENTF_KEYUP),
            ]
        )
        time.sleep(0.08)
        if (not pasted or user32.GetForegroundWindow() != claude_hwnd
                or user32.GetClipboardSequenceNumber() != clipboard.sequence):
            return {"woke": False, "reason": "input_context_changed", "hwnd": claude_hwnd}
        if not _send_key_inputs([(VK_RETURN, 0), (VK_RETURN, KEYEVENTF_KEYUP)]):
            return {"woke": False, "reason": "send_input_failed", "hwnd": claude_hwnd}
        time.sleep(0.15)
        return {
            "woke": True,
            "hwnd": claude_hwnd,
            "title": info["title"],
            "uiaFocused": focused,
        }
    finally:
        clipboard.dispose()
        if has_cursor:
            user32.SetCursorPos(prev_cursor.x, prev_cursor.y)
        if prev_hwnd and prev_hwnd != claude_hwnd and user32.GetForegroundWindow() == claude_hwnd:
            user32.SetForegroundWindow(prev_hwnd)
