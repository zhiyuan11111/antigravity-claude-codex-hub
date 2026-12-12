#!/usr/bin/env python3
"""Standalone Local HTTP + RFC 6455 WebSocket Control Plane for 多端协同台 (v4.0.0).

Zero external dependencies (100% Python stdlib):
- Serves live `monitor.html` with injected `window.__HUB_STANDALONE__` bootstrap config.
- `POST /api/rpc`: Executes any Hub tool via `dispatch_tool(bridge, name, args)`.
- `GET /ws`: Full RFC 6455 WebSocket server supporting BOTH real-time server push
  (`hub_dirty` / `stream_tick`) AND multiplexed RPC calls over WebSocket.
- Token-protected (`~/.gemini/antigravity/plugin_data/codex-app-bridge/standalone_token.txt`)
  so local desktop windows auto-authenticate seamlessly while LAN/mobile clients can unlock cleanly.
"""

from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import struct
import threading
import time
from typing import Any, Callable
import urllib.parse

_UI_INTENT = secrets.token_hex(32)


def _require_panel(args: dict[str, Any]) -> None:
    if not secrets.compare_digest(str(args.get("uiIntent") or "").encode(), _UI_INTENT.encode()):
        raise PermissionError("请在协同台界面中确认该操作，旧版面板请刷新后重试。")


DEFAULT_STANDALONE_HOST = os.environ.get("CODEX_HUB_HTTP_HOST", "127.0.0.1").strip() or "127.0.0.1"
DEFAULT_STANDALONE_PORT = int(os.environ.get("CODEX_HUB_HTTP_PORT", "8768") or "8768")
WS_MAGIC_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

_RUNTIME_LOCK = threading.RLock()
_ACTIVE_SERVER: "HubStandaloneServer | None" = None


def _data_dir() -> Path:
    home = os.environ.get("COLLAB_DESKTOP_HOME", "")
    d = Path(home) if home else Path.home() / ".gemini" / "antigravity" / "plugin_data" / "codex-app-bridge"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_or_create_standalone_token() -> str:
    env_tok = os.environ.get("CODEX_HUB_STANDALONE_TOKEN", "").strip()
    if env_tok:
        return env_tok
    p = _data_dir() / "standalone_token.txt"
    try:
        if p.is_file():
            existing = p.read_text(encoding="utf-8").strip()
            if len(existing) >= 16:
                return existing
    except OSError:
        pass
    tok = secrets.token_urlsafe(24)
    try:
        p.write_text(tok, encoding="utf-8")
    except OSError:
        pass
    return tok


def _get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return str(s.getsockname()[0])
        finally:
            s.close()
    except Exception:
        return "127.0.0.1"


def get_standalone_runtime_info() -> dict[str, Any]:
    tok = get_or_create_standalone_token()
    with _RUNTIME_LOCK:
        srv = _ACTIVE_SERVER
        running = bool(srv and srv.is_running)
        host = srv.host if srv else DEFAULT_STANDALONE_HOST
        port = srv.port if srv else DEFAULT_STANDALONE_PORT
        ws_count = srv.ws_client_count() if srv else 0
    local_url = f"http://127.0.0.1:{port}/?token={urllib.parse.quote(tok)}"
    lan_ip = _get_lan_ip()
    lan_url = f"http://{lan_ip}:{port}/?token={urllib.parse.quote(tok)}" if host == "0.0.0.0" else ""
    return {
        "running": running,
        "host": host,
        "port": port,
        "wsClients": ws_count,
        "localUrl": local_url,
        "baseUrl": f"http://127.0.0.1:{port}",
        "lanUrl": lan_url,
        "token": tok,
        "launcherScript": str(Path(__file__).with_name("launch_hub.vbs")),
    }


# ── Minimal RFC 6455 Server WebSocket Connection ──────────────────────────────


class _ServerWebSocket:
    """Thread-safe RFC 6455 WebSocket wrapper over a raw client socket."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self._send_lock = threading.Lock()
        self.closed = False

    def send_frame(self, opcode: int, payload: bytes) -> bool:
        if self.closed:
            return False
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(length)
        elif length < 65536:
            header.append(126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(127)
            header.extend(struct.pack("!Q", length))
        with self._send_lock:
            if self.closed:
                return False
            try:
                self._sock.sendall(bytes(header) + payload)
                return True
            except OSError:
                self.closed = True
                return False

    def send_json(self, obj: dict[str, Any]) -> bool:
        raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return self.send_frame(0x1, raw)

    def _recv_exact(self, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = self._sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("WebSocket closed")
            buf.extend(chunk)
        return bytes(buf)

    def recv_message(self) -> str | None:
        fragments = bytearray()
        while not self.closed:
            b1, b2 = self._recv_exact(2)
            fin = (b1 & 0x80) != 0
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            if length > 8 * 1024 * 1024:
                raise ValueError("WebSocket frame too large")
            mask_key = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
            if opcode == 0x8:
                self.close()
                return None
            if opcode == 0x9:
                self.send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            fragments.extend(payload)
            if fin:
                return fragments.decode("utf-8", errors="replace")
        return None

    def close(self) -> None:
        self.closed = True
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass


# ── Standalone HTTP + WebSocket Server ────────────────────────────────────────


_LOGIN_GATE_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>多端协同台 · 解锁访问</title>
<style>
  body { margin:0; min-height:100vh; display:grid; place-items:center; background:#0d1018; color:#e6ecff; font-family:system-ui,-apple-system,"Segoe UI",sans-serif; }
  .card { width:min(92vw,380px); padding:28px 24px; border-radius:16px; background:rgba(24,29,43,.92); border:1px solid rgba(148,163,184,.22); box-shadow:0 20px 50px rgba(0,0,0,.45); }
  h1 { margin:0 0 8px; font-size:18px; }
  p { margin:0 0 18px; font-size:13px; color:#9aa6c4; line-height:1.5; }
  input { width:100%; box-sizing:border-box; padding:10px 12px; border-radius:10px; border:1px solid rgba(148,163,184,.3); background:#0f1422; color:#fff; font-size:14px; outline:none; }
  button { width:100%; margin-top:12px; padding:10px; border-radius:10px; border:none; background:#6366f1; color:#fff; font-size:14px; font-weight:600; cursor:pointer; }
  button:hover { background:#4f46e5; }
</style>
</head>
<body>
  <form class="card" method="GET" action="/">
    <h1>多端协同台 · 独立版</h1>
    <p>请输入本地访问令牌（位于 <code>%LOCALAPPDATA%/MultiAIHub/standalone_token.txt</code>（独立版）），或在桌面直接双击「多端协同台」快捷方式自动进入。</p>
    <input name="token" type="password" placeholder="输入访问令牌..." required autofocus />
    <button type="submit">解锁进入工作台</button>
  </form>
</body>
</html>
"""


class HubStandaloneServer:
    """Hosts monitor.html, /api/rpc, /health, and /ws real-time push over a single ThreadingHTTPServer."""

    def __init__(
        self,
        bridge: Any,
        dispatch_fn: Callable[..., dict[str, Any]],
        html_loader: Callable[[], str],
        *,
        host: str = DEFAULT_STANDALONE_HOST,
        port: int = DEFAULT_STANDALONE_PORT,
        version: str = "4.2.0",
        on_shutdown: Callable[[], None] | None = None,
        on_show_window: Callable[[], None] | None = None,
    ) -> None:
        self.bridge = bridge
        self.dispatch_fn = dispatch_fn
        self.html_loader = html_loader
        self.host = host
        self.port = int(port)
        self.version = version
        self.on_shutdown = on_shutdown
        self.on_show_window = on_show_window
        from terminal_host import TerminalPool
        self.terminals = TerminalPool()
        self.token = get_or_create_standalone_token()
        self._httpd: ThreadingHTTPServer | None = None
        self._server_thread: threading.Thread | None = None
        self._watcher_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._ws_lock = threading.Lock()
        self._ws_clients: set[_ServerWebSocket] = set()
        self.is_running = False

    def ws_client_count(self) -> int:
        with self._ws_lock:
            return len(self._ws_clients)

    def broadcast(self, event: dict[str, Any]) -> None:
        with self._ws_lock:
            clients = list(self._ws_clients)
        dead: list[_ServerWebSocket] = []
        for ws in clients:
            if not ws.send_json(event):
                dead.append(ws)
        if dead:
            with self._ws_lock:
                for ws in dead:
                    self._ws_clients.discard(ws)

    def _watch_loop(self) -> None:
        """Broadcast lightweight real-time push ticks whenever DB messages/rooms/board or live streams change."""
        last_wm = (0, 0, 0)
        last_live_sig = ""
        tick = 0
        while not self._stop_event.is_set():
            time.sleep(0.35)
            tick += 1
            if tick % 60 == 0:
                self.terminals.expire()
            if self.ws_client_count() <= 0:
                continue
            try:
                wm = self.bridge.hub.get_global_activity_watermark()
            except Exception:
                wm = last_wm
            # Also track active streaming deltas (Codex / Claude / AG / Dot / Gemini)
            live_parts: list[str] = []
            try:
                with self.bridge._lock:
                    live_parts.append(str(self.bridge._event_cursor))
            except Exception:
                pass
            try:
                gem_live = self.bridge.gemini_web.get_live_state("")
                if isinstance(gem_live, dict) and gem_live.get("running"):
                    live_parts.append(f"g:{gem_live.get('updatedAtMs') or ''}:{len(str(gem_live.get('liveText') or ''))}")
            except Exception:
                pass
            try:
                dot_live = self.bridge.dot.get_live_state("")
                if isinstance(dot_live, dict) and dot_live.get("running"):
                    live_parts.append(f"d:{dot_live.get('stepCount') or 0}:{dot_live.get('updatedAtMs') or ''}")
            except Exception:
                pass
            live_sig = "|".join(live_parts)

            if wm != last_wm or live_sig != last_live_sig:
                last_wm = wm
                last_live_sig = live_sig
                self.broadcast(
                    {
                        "type": "hub_dirty",
                        "msgSeq": wm[0],
                        "roomUpdatedMs": wm[1],
                        "boardSeq": wm[2],
                        "liveSig": live_sig,
                        "ts": int(time.time() * 1000),
                    }
                )
            elif tick % 25 == 0:
                # Keepalive ping every ~9s
                self.broadcast({"type": "ping", "ts": int(time.time() * 1000)})

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _extract_token(self, parsed_q: dict[str, list[str]]) -> str:
                q_tok = (parsed_q.get("token") or [""])[0].strip()
                if q_tok:
                    return q_tok
                auth = str(self.headers.get("Authorization") or "").strip()
                if auth.lower().startswith("bearer "):
                    return auth[7:].strip()
                cookie_hdr = str(self.headers.get("Cookie") or "")
                for part in cookie_hdr.split(";"):
                    if "=" in part:
                        k, v = part.strip().split("=", 1)
                        if k == "hub_token":
                            return urllib.parse.unquote(v.strip())
                return ""

            def _is_authorized(self, parsed_q: dict[str, list[str]]) -> bool:
                tok = self._extract_token(parsed_q)
                if tok and secrets.compare_digest(tok, parent.token):
                    return True
                return False

            def _send_bytes(
                self,
                status: int,
                body: bytes,
                content_type: str,
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                try:
                    self.end_headers()
                    self.wfile.write(body)
                except ConnectionError:
                    # A tab may have closed during an in-flight poll. Do not retry a response.
                    self.close_connection = True

            def _send_json(self, status: int, obj: dict[str, Any]) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self._send_bytes(status, raw, "application/json; charset=utf-8")

            def do_OPTIONS(self) -> None:  # noqa: N802
                self._send_bytes(
                    204,
                    b"",
                    "text/plain",
                    {
                        "Access-Control-Allow-Origin": "*",
                        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                        "Access-Control-Allow-Headers": "Content-Type, Authorization",
                    },
                )

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path or "/"
                qs = urllib.parse.parse_qs(parsed.query)

                if path == "/favicon.ico":
                    ico_p = Path(__file__).with_name("hub_icon.ico")
                    if ico_p.is_file():
                        try:
                            self._send_bytes(200, ico_p.read_bytes(), "image/x-icon", {"Cache-Control": "public, max-age=86400"})
                            return
                        except OSError:
                            pass
                    self._send_bytes(204, b"", "image/x-icon")
                    return

                if path == "/health":
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "mode": "standalone",
                            "hubDesktop": True,
                            "independent": bool(os.environ.get("COLLAB_DESKTOP_HOME")),
                            "version": parent.version,
                            "pid": os.getpid(),
                            "host": parent.host,
                            "port": parent.port,
                            "wsClients": parent.ws_client_count(),
                        },
                    )
                    return

                if path == "/ws":
                    if not self._is_authorized(qs):
                        self._send_json(401, {"ok": False, "error": "Unauthorized"})
                        return
                    self._handle_websocket()
                    return

                if path in ("/", "/index.html", "/monitor.html"):
                    if not self._is_authorized(qs):
                        # Auto-authorize localhost when opened directly on 127.0.0.1? Require token for security, show unlock form
                        self._send_bytes(200, _LOGIN_GATE_HTML.encode("utf-8"), "text/html; charset=utf-8")
                        return
                    try:
                        html = parent.html_loader()
                    except Exception as exc:
                        self._send_bytes(500, f"Failed to load monitor.html: {exc}".encode("utf-8"), "text/plain; charset=utf-8")
                        return
                    bootstrap = {
                        "mode": "standalone",
                        "independent": bool(os.environ.get("COLLAB_DESKTOP_HOME")),
                        "version": parent.version,
                        "token": parent.token,
                        "rpcUrl": "/api/rpc",
                        "wsPath": "/ws",
                        "port": parent.port,
                    }
                    inject = f"<script>window.__HUB_STANDALONE__={json.dumps(bootstrap, ensure_ascii=False)};</script>"
                    if "</head>" in html:
                        html = html.replace("</head>", inject + "</head>", 1)
                    else:
                        html = inject + html
                    cookie = f"hub_token={urllib.parse.quote(parent.token)}; Path=/; HttpOnly; SameSite=Lax"
                    self._send_bytes(
                        200,
                        html.encode("utf-8"),
                        "text/html; charset=utf-8",
                        {"Set-Cookie": cookie},
                    )
                    return

                self._send_json(404, {"ok": False, "error": f"Not found: {path}"})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path or "/"
                qs = urllib.parse.parse_qs(parsed.query)
                if path == "/api/show-window":
                    if not self._is_authorized(qs):
                        self._send_json(401, {"ok": False, "error": "Unauthorized"})
                        return
                    if parent.on_show_window:
                        threading.Thread(target=parent.on_show_window, daemon=True).start()
                        self._send_json(200, {"ok": True, "shown": True})
                    else:
                        self._send_json(200, {"ok": True, "shown": False})
                    return
                if path == "/api/shutdown":
                    if not self._is_authorized(qs):
                        self._send_json(401, {"ok": False, "error": "Unauthorized"})
                        return
                    self._send_json(200, {"ok": True, "message": "正在安全退出独立后台服务…"})
                    def _do_shutdown() -> None:
                        time.sleep(0.25)
                        if parent.on_shutdown:
                            parent.on_shutdown()
                        else:
                            parent.stop()
                    threading.Thread(target=_do_shutdown, daemon=True).start()
                    return
                if path != "/api/rpc":
                    self._send_json(404, {"ok": False, "error": f"Not found: {path}"})
                    return
                if not self._is_authorized(qs):
                    self._send_json(401, {"ok": False, "error": "Unauthorized"})
                    return
                try:
                    clen = int(self.headers.get("Content-Length") or "0")
                    if clen <= 0 or clen > 25 * 1024 * 1024:
                        raise ValueError("Invalid Content-Length")
                    raw = self.rfile.read(clen)
                    req = json.loads(raw.decode("utf-8"))
                    tool_name = str(req.get("name") or "").strip()
                    tool_args = req.get("arguments") if isinstance(req.get("arguments"), dict) else {}
                    if not tool_name:
                        raise ValueError("Missing tool name")
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": f"Bad request: {exc}"})
                    return

                try:
                    if tool_name == "collab_set_pipeline" and tool_args.get("action") in ("terminal","workspace_editor","model_center","desktop_policy"):
                        # This transport-only operation is deliberately absent from MCP.
                        host = self.headers.get("Host", "")
                        if (self.client_address[0] not in ("127.0.0.1", "::1")
                                or host not in (f"127.0.0.1:{parent.port}", f"localhost:{parent.port}")
                                or self.headers.get("Origin") != "http://" + host
                                or not secrets.compare_digest(self.headers.get("Authorization", ""),
                                                              "Bearer " + parent.token)):
                            raise PermissionError("此操作仅限已登录的本机独立窗口。")
                        _require_panel(tool_args)
                        if tool_args["action"] in ("model_center","desktop_policy"):
                            from model_gateway import model_center
                            result = model_center(parent.bridge.hub, tool_args)
                        elif tool_args["action"] == "terminal":
                            result = parent.terminals.handle(parent.bridge.hub, tool_args)
                        else:
                            from workspace_editor import workspace_editor
                            rid = str(tool_args.get("roomId") or "")
                            room = parent.bridge.hub.get_room(rid) if rid else None
                            if not room or not room["cwd"]:
                                raise ValueError("频道未绑定工作区。")
                            op = str(tool_args.get("operation") or "")
                            if op == "save" and tool_args.get("workspace") != room["cwd"]:
                                raise ValueError("工作区已经变更，请重新打开文件。")
                            if op == "save" and not isinstance(tool_args.get("text"), str):
                                raise ValueError("缺少要保存的文本。")
                            result = workspace_editor(room["cwd"], operation=op, workspace=str(tool_args.get("workspace") or ""),
                                path=str(tool_args.get("path") or ""), text=str(tool_args.get("text") or ""),
                                revision=str(tool_args.get("revision") or ""), archive_index=tool_args.get("archiveIndex"),
                                query=str(tool_args.get("query") or ""))
                    else:
                        result = parent.dispatch_fn(parent.bridge, tool_name, tool_args, request_meta={"standalone": True})
                    self._send_json(200, {"ok": True, "result": result})
                except Exception as exc:
                    self._send_json(200, {"ok": False, "isError": True, "error": str(exc)})

            def _handle_websocket(self) -> None:
                ws_key = str(self.headers.get("Sec-WebSocket-Key") or "").strip()
                if not ws_key:
                    self._send_json(400, {"ok": False, "error": "Missing Sec-WebSocket-Key"})
                    return
                accept = base64.b64encode(
                    hashlib.sha1((ws_key + WS_MAGIC_GUID).encode("ascii")).digest()
                ).decode("ascii")
                resp = (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("ascii")
                self.connection.sendall(resp)
                self.close_connection = True

                ws = _ServerWebSocket(self.connection)
                with parent._ws_lock:
                    parent._ws_clients.add(ws)
                try:
                    ws.send_json(
                        {
                            "type": "hello",
                            "mode": "standalone",
                            "version": parent.version,
                            "ts": int(time.time() * 1000),
                        }
                    )
                    while not parent._stop_event.is_set() and not ws.closed:
                        msg_text = ws.recv_message()
                        if msg_text is None:
                            break
                        try:
                            pkt = json.loads(msg_text)
                        except Exception:
                            continue
                        if not isinstance(pkt, dict):
                            continue
                        ptype = str(pkt.get("type") or "")
                        if ptype == "pong":
                            continue
                        if ptype == "ping":
                            ws.send_json({"type": "pong", "ts": int(time.time() * 1000)})
                            continue
                        if ptype == "rpc":
                            req_id = pkt.get("id")
                            tname = str(pkt.get("name") or "").strip()
                            targs = pkt.get("arguments") if isinstance(pkt.get("arguments"), dict) else {}

                            def _run_rpc(_ws=ws, _rid=req_id, _tn=tname, _ta=targs) -> None:
                                try:
                                    res = parent.dispatch_fn(parent.bridge, _tn, _ta, request_meta={"standalone": True, "ws": True})
                                    _ws.send_json({"type": "rpc_result", "id": _rid, "ok": True, "result": res})
                                except Exception as exc:
                                    _ws.send_json({"type": "rpc_result", "id": _rid, "ok": False, "isError": True, "error": str(exc)})

                            threading.Thread(target=_run_rpc, name=f"hub-ws-rpc-{tname[:16]}", daemon=True).start()
                except Exception:
                    pass
                finally:
                    with parent._ws_lock:
                        parent._ws_clients.discard(ws)
                    ws.close()

        return _Handler

    def start(self) -> bool:
        if self.is_running:
            return True
        try:
            class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
                allow_reuse_address = True
                daemon_threads = True

            self._httpd = _ReusableThreadingHTTPServer((self.host, self.port), self._make_handler())
            self.port = self._httpd.server_port
        except OSError:
            return False

        self._stop_event.clear()
        self.is_running = True
        with _RUNTIME_LOCK:
            global _ACTIVE_SERVER
            _ACTIVE_SERVER = self

        self._server_thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.4},
            name=f"hub-http-{self.port}",
            daemon=True,
        )
        self._server_thread.start()

        self._watcher_thread = threading.Thread(
            target=self._watch_loop,
            name=f"hub-ws-watcher-{self.port}",
            daemon=True,
        )
        self._watcher_thread.start()
        return True

    def stop(self) -> None:
        self._stop_event.set()
        self.terminals.expire(shutdown=True)
        self.is_running = False
        with self._ws_lock:
            clients = list(self._ws_clients)
            self._ws_clients.clear()
        for ws in clients:
            ws.close()
        if self._httpd:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None


def ensure_standalone_http_server(
    bridge: Any,
    dispatch_fn: Callable[..., dict[str, Any]],
    html_loader: Callable[[], str],
    *,
    host: str = DEFAULT_STANDALONE_HOST,
    port: int = DEFAULT_STANDALONE_PORT,
    version: str = "4.0.0",
) -> HubStandaloneServer | None:
    """Opportunistically start the local HTTP+WS server if this port is free; never fails if another host already owns it."""
    with _RUNTIME_LOCK:
        if _ACTIVE_SERVER and _ACTIVE_SERVER.is_running:
            return _ACTIVE_SERVER
    srv = HubStandaloneServer(bridge, dispatch_fn, html_loader, host=host, port=port, version=version)
    if srv.start():
        return srv
    return None
