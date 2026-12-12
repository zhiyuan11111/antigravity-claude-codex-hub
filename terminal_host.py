"""Interactive Windows terminal for the authenticated loopback UI only.

The bridge never accepts shell commands through the MCP tool registry. Each tab
has a private random session handle, pinned to one room and its original cwd.
"""
from __future__ import annotations

import codecs
import logging
from collections import deque
import ctypes as c
from ctypes import wintypes as w
import os
from pathlib import Path
import secrets
import subprocess
import threading
import time


class _Startup(c.Structure):
    _fields_ = [("cb", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR),
                ("flags", w.DWORD * 8), ("show", w.WORD), ("reserved2", w.WORD),
                ("bytes", c.c_void_p), ("in", w.HANDLE), ("out", w.HANDLE), ("err", w.HANDLE),
                ("attribute_list", c.c_void_p)]


class _Process(c.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


def _coord(cols: int, rows: int) -> int:
    return min(500, max(20, int(cols))) | min(250, max(4, int(rows))) << 16


class Console:
    def __init__(self, cwd: str, cols: int, rows: int):
        if os.name != "nt":
            raise RuntimeError("内置终端需要支持 ConPTY 的 Windows 10 或 11。")
        import msvcrt
        self.k = k = c.WinDLL("kernel32", use_last_error=True)
        self.hpc = w.HANDLE()
        self.closed = False
        self.finished = threading.Event()
        self.buffer: deque[str] = deque(maxlen=256)
        self.lock = threading.Lock()
        self.io_lock = threading.Lock()
        self.cwd = str(Path(cwd).resolve(strict=True))
        self.touched = time.monotonic()
        self.fds = []
        process = _Process()
        try:
            r, self.writer = os.pipe()
            self.fds.extend((r, self.writer))
            self.reader, out = os.pipe()
            self.fds.extend((self.reader, out))
            hr = k.CreatePseudoConsole(_coord(cols, rows), w.HANDLE(msvcrt.get_osfhandle(r)),
                                       w.HANDLE(msvcrt.get_osfhandle(out)), 0, c.byref(self.hpc))
            if hr:
                raise OSError(f"CreatePseudoConsole HRESULT 0x{hr & 0xffffffff:08x}")
            size = c.c_size_t()
            k.InitializeProcThreadAttributeList(None, 1, 0, c.byref(size))
            attrs = c.create_string_buffer(size.value)
            if not k.InitializeProcThreadAttributeList(attrs, 1, 0, c.byref(size)):
                raise c.WinError(c.get_last_error())
            try:
                if not k.UpdateProcThreadAttribute(attrs, 0, 0x20016, self.hpc, c.sizeof(w.HANDLE), None, None):
                    raise c.WinError(c.get_last_error())
                si = _Startup()
                si.cb = c.sizeof(si)
                si.attribute_list = c.addressof(attrs)
                shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
                ps = shell
                shell = Path(os.environ["SystemRoot"]) / "System32/cmd.exe"
                command = c.create_unicode_buffer(f'"{shell}" /d /s /c ""{ps}" -NoLogo -NoProfile <CONIN$ >CONOUT$ 2>&1"')
                if not k.CreateProcessW(str(shell), command, None, None, False, 0x00080000, None,
                                        self.cwd, c.byref(si), c.byref(process)):
                    raise c.WinError(c.get_last_error())
            finally:
                k.DeleteProcThreadAttributeList(attrs)
            k.CloseHandle(w.HANDLE(process.thread))
            self.process = w.HANDLE(process.process)
            for fd in (r, out):
                os.close(fd)
                self.fds.remove(fd)
            threading.Thread(target=self._drain, name="hub-terminal", daemon=True).start()
        except BaseException:
            self.close()
            raise

    def _drain(self):
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        try:
            while chunk := os.read(self.reader, 8192):
                with self.lock:
                    self.buffer.append(decoder.decode(chunk))
        except OSError:
            pass
        finally:
            self.finished.set()

    def exchange(self, data: str = "", cols: int = 0, rows: int = 0) -> dict:
        self.touched = time.monotonic()
        if len(data) > 65536:
            raise ValueError("一次最多输入 64K 字符。")
        with self.io_lock:
            if self.closed:
                raise ValueError("终端已关闭。")
            if not self.finished.is_set():
                if cols and rows:
                    self.k.ResizePseudoConsole(self.hpc, _coord(cols, rows))
                if data:
                    payload = data.encode("utf-8")
                    while payload:
                        payload = payload[os.write(self.writer, payload):]
            with self.lock:
                out = "".join(self.buffer)
                self.buffer.clear()
        return {"ok": True, "output": out, "exited": self.finished.is_set()}

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.hpc:
            self.k.ClosePseudoConsole(self.hpc)
        if getattr(self, "process", None):
            self.k.WaitForSingleObject(self.process, 3000)
            self.k.CloseHandle(self.process)
            self.finished.wait(1)
        with self.io_lock:
            for fd in self.fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
            self.fds.clear()


class TerminalPool:
    """One lease per room, separate rotating capabilities for each console."""

    def __init__(self):
        self.sessions: dict[str, tuple[str, Console]] = {}
        self.ids: dict[str, int] = {}
        self.next_id = 1
        self.lock = threading.Lock()
        self.owner = secrets.token_hex(16)
        self.hub = None

    def _room_keys(self, rid: str) -> list[str]:
        return [key for key, (room, _) in self.sessions.items() if room == rid]

    def _end(self, key: str):
        rid, proc = self.sessions.pop(key)
        self.ids.pop(key)
        proc.close()
        if not self._room_keys(rid):
            self.hub.release_terminal(rid, self.owner)

    def _choices(self, keys: list[str]):
        # Never disclose handles in a listing. IDs can only be used for an explicit takeover.
        return [{"terminalId": self.ids[k], "cwd": self.sessions[k][1].cwd}
                for k in sorted(keys, key=self.ids.__getitem__)]

    def expire(self, *, shutdown: bool = False):
        with self.lock:
            for rid in {room for room, _ in self.sessions.values()}:
                try:
                    keep = not shutdown and self.hub.renew_terminal(rid, self.owner)
                    for key in self._room_keys(rid):
                        proc = self.sessions[key][1]
                        if not keep or time.monotonic() - proc.touched > 3600 or proc.finished.is_set():
                            self._end(key)
                except Exception:
                    logging.exception("Failed to refresh or release terminal session")

    def _open(self, hub, room, rid: str, args: dict, cols: int, rows: int) -> dict:
        if not room or not room.get("cwd") or not Path(room["cwd"]).is_dir():
            raise ValueError("请先为当前频道选择有效的本地工作区。")
        keys = self._room_keys(rid)
        cwd = str(Path(room["cwd"]).resolve())
        stale = [key for key in keys if self.sessions[key][1].cwd != cwd]
        if stale:
            previous = self.sessions[stale[0]][1].cwd
            if args.get("closePreviousCwd") != previous:
                return {"ok": False, "previousCwd": previous, "previousCount": len(stale)}
            for key in stale:
                if self.sessions[key][1].cwd == previous:
                    self._end(key)
            return {"ok": True, "closedPrevious": True}
        if args.get("closePreviousCwd"):
            raise ValueError("原目录已变更，请重新确认。")
        reconnect = args.get("reconnect") is True
        new = args.get("newSession") is True
        if reconnect and new:
            raise ValueError("无法同时新建并接回终端。")
        if args.get("op") == "list" or (keys and not reconnect and not new):
            return {"ok": args.get("op") == "list", "canReconnect": bool(keys), "cwd": cwd,
                    "terminals": self._choices(keys)}
        if reconnect:
            target = args.get("terminalId")
            if target is None and len(keys) > 1:
                return {"ok": False, "canReconnect": True, "cwd": cwd, "terminals": self._choices(keys)}
            previous = next((k for k in keys if target is None or
                             (type(target) is int and self.ids[k] == target)), None)
            if not previous or not hub.renew_terminal(rid, self.owner):
                raise ValueError("原终端已失效，请重新选择。")
            _, proc = self.sessions.pop(previous)
            number = self.ids.pop(previous)
            proc.touched = time.monotonic()
        else:
            if len(self.sessions) >= 12:
                raise ValueError("最多打开 12 个终端，请先关闭不用的终端。")
            if keys:
                if not hub.renew_terminal(rid, self.owner):
                    raise ValueError("当前频道的终端租约已失效。")
            else:
                hub.reserve_terminal(rid, room["cwd"], self.owner)
            try:
                proc = Console(room["cwd"], cols or 100, rows or 28)
            except BaseException:
                if not keys:
                    hub.release_terminal(rid, self.owner)
                raise
            number = self.next_id
            self.next_id += 1
        key = secrets.token_urlsafe(24)
        self.sessions[key] = (rid, proc)
        self.ids[key] = number
        return {"ok": True, "session": key, "terminalId": number, "cwd": proc.cwd, "resumed": reconnect}

    def handle(self, hub, args: dict) -> dict:
        rid = str(args.get("roomId") or "")
        key = str(args.get("session") or "")
        op = args.get("op")
        cols, rows = int(args.get("cols") or 0), int(args.get("rows") or 0)
        with self.lock:
            self.hub = hub
            room = hub.get_room(rid) if rid else None
            if op in ("open", "list"):
                return self._open(hub, room, rid, args, cols, rows)
            pair = self.sessions.get(key)
            if not pair or pair[0] != rid:
                raise ValueError("终端不存在、已在其他窗口接回或不属于当前频道。")
            proc = pair[1]
            changed = not room or not room.get("cwd") or str(Path(room["cwd"]).resolve()) != proc.cwd
            if op == "close" or changed:
                self._end(key)
                if changed:
                    raise ValueError("频道或工作区已变更，原终端已关闭。")
                return {"ok": True}
        if op != "exchange":
            raise ValueError("未知终端操作。")
        return proc.exchange(str(args.get("data") or ""), cols, rows)
