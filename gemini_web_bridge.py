#!/usr/bin/env python3
"""Direct Gemini Web Chat Bridge via Dedicated Chrome/Edge Profile & CDP WebSocket.

Zero external dependencies: uses Python stdlib urllib + socket + RFC 6455 WebSocket.
Launches an isolated Chrome/Edge user-data-dir (`~/.codex-hub-gemini-profile`) on a
dedicated CDP port (default 9225) without touching the user's daily browser profile.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import struct
import subprocess
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from hub_store import extract_mentions

DEFAULT_GEMINI_URL = "https://gemini.google.com/app"
DEFAULT_GEMINI_CDP_PORT = 9225
DEFAULT_GEMINI_PROFILE_DIR = Path.home() / ".codex-hub-gemini-profile"

GEMINI_WORKSPACE_PERMISSIONS = ("chat_only", "read_only", "read_write")
DEFAULT_GEMINI_WORKSPACE_PERMISSION = "read_write"
MAX_GEMINI_TOOL_ROUNDS = 6
MAX_GEMINI_TOOL_CALLS_PER_ROUND = 5
GEMINI_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
GEMINI_SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".godot",
    ".import",
    ".venv",
    "venv",
    "dist",
    "build",
    ".mypy_cache",
    ".pytest_cache",
}

FALLBACK_GEMINI_MODELS: list[dict[str, Any]] = [
    {"id": "自动", "label": "自动", "desc": "根据需求调整回答"},
    {"id": "4 Hydrogen", "label": "4 Hydrogen", "desc": "日常帮助"},
    {"id": "4 Neon", "label": "4 Neon", "desc": "更深入的分析"},
    {"id": "4 Carbon", "label": "4 Carbon", "desc": "代码和复杂工作"},
]
FALLBACK_GEMINI_THINKING_LEVELS: list[dict[str, Any]] = [
    {"id": "低", "label": "低", "desc": "快速、高效"},
    {"id": "中", "label": "中", "desc": "深度适中"},
    {"id": "高", "label": "高", "desc": "超级详尽"},
]


def _now_ms() -> int:
    return int(time.time() * 1000)


def _clip_ctx(text: str, max_chars: int) -> str:
    s = (text or "").strip()
    if len(s) <= max_chars:
        return s
    return s[: max(0, max_chars - 1)].rstrip() + "…"


def _normalize_gemini_chat_url(url: str) -> str:
    """Return canonical conversation URL if it points to a specific Gemini chat (/app/<id>), else ''."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    m = re.match(r"^(https://gemini\.google\.com(?:/u/\d+)?/app/[A-Za-z0-9_-]{6,})", raw, re.IGNORECASE)
    return m.group(1) if m else ""


def _strip_gemini_mention(text: str) -> str:
    return re.sub(r"^\s*@gemini\b[\s:：,，-]*", "", str(text or ""), flags=re.IGNORECASE).strip()


def _detect_browser_executable(preferred: str = "") -> str:
    pref = str(preferred or "").strip()
    if pref and Path(pref).is_file():
        return pref
    candidates: list[Path] = []
    if os.name == "nt":
        pf = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        pf86 = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        local_app = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        candidates.extend(
            [
                pf / "Google" / "Chrome" / "Application" / "chrome.exe",
                pf86 / "Google" / "Chrome" / "Application" / "chrome.exe",
                local_app / "Google" / "Chrome" / "Application" / "chrome.exe",
                pf86 / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                pf / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                local_app / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            ]
        )
    else:
        for bin_name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge"):
            found = shutil.which(bin_name)
            if found:
                return found
    for c in candidates:
        if c.is_file():
            return str(c)
    return ""


# ── Pure-Python RFC 6455 Minimal CDP WebSocket Client ─────────────────────────


class _CdpWebSocket:
    """Minimal synchronous RFC 6455 WebSocket client for localhost Chrome DevTools Protocol."""

    def __init__(self, ws_url: str, timeout: float = 10.0) -> None:
        parsed = urllib.parse.urlsplit(ws_url)
        if parsed.scheme not in ("ws", "http"):
            raise ValueError(f"Unsupported CDP scheme: {parsed.scheme}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buf = bytearray()
        self._next_id = 1

        ws_key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self._sock.sendall(handshake)

        header_raw = bytearray()
        while b"\r\n\r\n" not in header_raw:
            chunk = self._sock.recv(4096)
            if not chunk:
                self.close()
                raise RuntimeError("CDP WebSocket handshake closed unexpectedly")
            header_raw.extend(chunk)
            if len(header_raw) > 65536:
                self.close()
                raise RuntimeError("CDP WebSocket handshake header too large")

        idx = header_raw.index(b"\r\n\r\n")
        head = header_raw[:idx].decode("utf-8", errors="replace")
        rest = header_raw[idx + 4 :]
        if rest:
            self._buf.extend(rest)
        first_line = head.splitlines()[0] if head else ""
        if " 101 " not in first_line:
            self.close()
            raise RuntimeError(f"CDP WebSocket handshake failed: {first_line}")

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise RuntimeError("CDP WebSocket closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask_key = secrets.token_bytes(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self) -> str:
        fragments = bytearray()
        while True:
            b1, b2 = self._read_exact(2)
            fin = (b1 & 0x80) != 0
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask_key = self._read_exact(4) if masked else b""
            payload = self._read_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == 0x8:  # close
                raise RuntimeError("CDP WebSocket closed by peer")
            if opcode == 0x9:  # ping -> pong
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            fragments.extend(payload)
            if fin:
                return fragments.decode("utf-8", errors="replace")

    def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 15.0) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        self._sock.settimeout(timeout)
        self.send_text(json.dumps({"id": req_id, "method": method, "params": params or {}}, ensure_ascii=False))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            raw = self.recv_text()
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if isinstance(msg, dict) and msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return msg.get("result") if isinstance(msg.get("result"), dict) else {}
        raise TimeoutError(f"CDP {method} timed out")

    def eval_js(self, expression: str, *, await_promise: bool = True, timeout: float = 15.0) -> Any:
        res = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
                "userGesture": True,
            },
            timeout=timeout,
        )
        if res.get("exceptionDetails"):
            ex = res["exceptionDetails"]
            desc = ex.get("exception", {}).get("description") or ex.get("text") or "JS evaluation error"
            raise RuntimeError(str(desc)[:300])
        return res.get("result", {}).get("value")

    def close(self) -> None:
        try:
            self._sock.close()
        except Exception:
            pass

    def __enter__(self) -> "_CdpWebSocket":
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()


# ── Gemini Web DOM JavaScript Snippets ────────────────────────────────────────

_JS_PROBE_STATE = r"""
(() => {
  const url = String(location.href || '');
  const title = String(document.title || '');
  const onAccounts = /accounts\.google\.com/i.test(url);
  const editor =
    document.querySelector('rich-textarea div.ql-editor[contenteditable="true"]') ||
    document.querySelector('div.ql-editor[contenteditable="true"]') ||
    document.querySelector('[role="textbox"][contenteditable="true"]') ||
    document.querySelector('textarea[aria-label*="Gemini" i], textarea[placeholder]');
  const signInBtn = Array.from(document.querySelectorAll('a, button')).find((el) => {
    const t = (el.textContent || '').trim();
    return /^(Sign in|登录|登入)$/i.test(t);
  });
  const stopBtn =
    document.querySelector('button[aria-label*="Stop" i]') ||
    document.querySelector('button[aria-label*="停止"]') ||
    document.querySelector('[data-mat-icon-name="stop"], .stop-icon');
  const responses = document.querySelectorAll('model-response, .model-response-text, message-content.model-response-text');
  const modeBtn = document.querySelector('button[data-test-id="bard-mode-menu-button"], bard-mode-switcher button');
  const currentModel = modeBtn ? String(modeBtn.innerText || '').trim().replace(/\s+/g, ' ') : '';
  const isChatPage = /gemini\.google\.com\/(app|u\/\d+\/app)/i.test(url);
  const loggedIn = !onAccounts && Boolean(editor) && !signInBtn;
  const loggedInOtherPage = !onAccounts && !signInBtn && !editor && /gemini\.google\.com/i.test(url) && !isChatPage;
  return {
    url,
    title,
    onAccounts,
    hasEditor: Boolean(editor),
    isChatPage,
    loggedIn,
    loggedInOtherPage,
    generating: Boolean(stopBtn && stopBtn.offsetParent !== null),
    responseCount: responses.length,
    currentModel,
  };
})()
"""


_JS_LIST_MODELS = r"""
(async () => {
  const btn = document.querySelector('button[data-test-id="bard-mode-menu-button"], bard-mode-switcher button');
  if (!btn) {
    return { ok: false, error: '当前页面未找到 Gemini 模型选择器' };
  }
  const currentBtnText = String(btn.innerText || '').trim().replace(/\s+/g, ' ');
  const wasExpanded = btn.getAttribute('aria-expanded') === 'true';
  if (!wasExpanded) {
    btn.click();
    await new Promise((r) => setTimeout(r, 320));
  }

  const parseModelItem = (el) => {
    const rawLines = String(el.innerText || '')
      .split(/\r?\n/)
      .map((s) => s.trim())
      .filter(Boolean);
    const fullText = rawLines.join(' ').trim();
    const testId = el.getAttribute('data-test-id') || '';
    const selected =
      el.getAttribute('aria-checked') === 'true' ||
      el.getAttribute('aria-selected') === 'true' ||
      el.classList.contains('selected') ||
      el.classList.contains('is-selected');
    let label = rawLines[0] || fullText;
    let desc = rawLines.slice(1).join(' ');
    if (rawLines.length >= 2) {
      const looksModel = (s) => /^(4\s|3\s|2\.|Gemini|Flash|Pro|Ultra|Neon|Carbon|Hydrogen|自动|Auto|Fast|Thinking)/i.test(s);
      if (!looksModel(rawLines[0]) && looksModel(rawLines[1])) {
        label = rawLines[1];
        desc = rawLines[0];
      }
    }
    return { id: testId || label, testId, label, desc, rawText: fullText, selected };
  };

  const models = [];
  const seenModels = new Set();
  const modelEls = Array.from(
    document.querySelectorAll(
      'gem-menu gem-menu-item[role="menuitemradio"][data-test-id^="bard-mode-option-"], ' +
      '.cdk-overlay-container [data-test-id^="bard-mode-option-"], ' +
      'button.bard-mode-list-button'
    )
  );
  for (const el of modelEls) {
    const item = parseModelItem(el);
    if (!item.label || seenModels.has(item.label)) continue;
    seenModels.add(item.label);
    models.push(item);
  }

  const thinkingLevels = [];
  const seenThinking = new Set();
  const menus = Array.from(document.querySelectorAll('gem-menu'));
  const thinkMenu = menus.length >= 2 ? menus[menus.length - 1] : menus[0];
  if (thinkMenu) {
    const thinkEls = Array.from(
      thinkMenu.querySelectorAll('gem-menu-item[role="menuitemradio"]:not([data-test-id^="bard-mode-option-"])')
    );
    for (const el of thinkEls) {
      const rawLines = String(el.innerText || '')
        .split(/\r?\n/)
        .map((s) => s.trim())
        .filter(Boolean);
      if (!rawLines.length) continue;
      const tokens = rawLines[0].split(/\s+/).filter(Boolean);
      const label = tokens[0] || rawLines[0];
      const desc = tokens.slice(1).join(' ') || rawLines.slice(1).join(' ');
      if (seenThinking.has(label)) continue;
      seenThinking.add(label);
      const selected =
        el.getAttribute('aria-checked') === 'true' ||
        el.getAttribute('aria-selected') === 'true' ||
        el.classList.contains('selected');
      thinkingLevels.push({ id: label, label, desc, rawText: rawLines.join(' '), selected });
    }
  }

  if (!wasExpanded && btn.getAttribute('aria-expanded') === 'true') {
    btn.click();
    await new Promise((r) => setTimeout(r, 100));
  }

  const activeModel = (models.find((m) => m.selected)?.label) || currentBtnText;
  const activeThinkingLevel = (thinkingLevels.find((t) => t.selected)?.label) || '';
  return {
    ok: true,
    currentModel: activeModel,
    currentThinkingLevel: activeThinkingLevel,
    models,
    thinkingLevels,
  };
})()
"""


def _build_js_set_model(model: str, thinking_level: str) -> str:
    enc_model = json.dumps((model or "").strip(), ensure_ascii=False)
    enc_think = json.dumps((thinking_level or "").strip(), ensure_ascii=False)
    return f"""
(async () => {{
  const wantModel = {enc_model};
  const wantThink = {enc_think};
  const btn = document.querySelector('button[data-test-id="bard-mode-menu-button"], bard-mode-switcher button');
  if (!btn) {{
    return {{ ok: false, error: '当前页面未找到 Gemini 模型选择器（请确认已登录 gemini.google.com/app）' }};
  }}
  const ensureOpen = async () => {{
    if (btn.getAttribute('aria-expanded') !== 'true') {{
      btn.click();
      await new Promise((r) => setTimeout(r, 320));
    }}
  }};
  const ensureClosed = async () => {{
    if (btn.getAttribute('aria-expanded') === 'true') {{
      btn.click();
      await new Promise((r) => setTimeout(r, 120));
    }}
  }};
  const norm = (s) => String(s || '').trim().toLowerCase().replace(/\\s+/g, ' ');
  const isSelected = (el) =>
    el.getAttribute('aria-checked') === 'true' ||
    el.getAttribute('aria-selected') === 'true' ||
    el.classList.contains('selected') ||
    el.classList.contains('is-selected');

  let matchedModel = '';
  let matchedThinking = '';

  if (wantModel) {{
    await ensureOpen();
    const targetNorm = norm(wantModel);
    const modelEls = Array.from(
      document.querySelectorAll(
        'gem-menu gem-menu-item[role="menuitemradio"][data-test-id^="bard-mode-option-"], ' +
        '.cdk-overlay-container [data-test-id^="bard-mode-option-"], ' +
        'button.bard-mode-list-button'
      )
    );
    let chosen = null;
    for (const el of modelEls) {{
      const tid = norm(el.getAttribute('data-test-id'));
      const lines = String(el.innerText || '').split(/\\r?\\n/).map((s) => norm(s)).filter(Boolean);
      const full = lines.join(' ');
      if (tid && tid === targetNorm) {{ chosen = el; break; }}
      if (lines.includes(targetNorm) || full === targetNorm) {{ chosen = el; break; }}
    }}
    if (!chosen) {{
      for (const el of modelEls) {{
        const full = norm(el.innerText);
        if (full.includes(targetNorm) || (targetNorm.length >= 3 && full.split(' ').some((w) => w && targetNorm.includes(w) && w.length >= 3))) {{
          chosen = el;
          break;
        }}
      }}
    }}
    if (!chosen) {{
      await ensureClosed();
      return {{ ok: false, error: '未在 Gemini 网页端找到模型：' + wantModel }};
    }}
    const rawLines = String(chosen.innerText || '').split(/\\r?\\n/).map((s) => s.trim()).filter(Boolean);
    const looksModel = (s) => /^(4\\s|3\\s|2\\.|Gemini|Flash|Pro|Ultra|Neon|Carbon|Hydrogen|自动|Auto|Fast|Thinking)/i.test(s);
    matchedModel = (rawLines.length >= 2 && !looksModel(rawLines[0]) && looksModel(rawLines[1])) ? rawLines[1] : (rawLines[0] || wantModel);
    if (!isSelected(chosen)) {{
      chosen.click();
      await new Promise((r) => setTimeout(r, 320));
    }}
  }}

  if (wantThink) {{
    await ensureOpen();
    const aliasMap = {{
      'low': ['低', 'low'],
      '低': ['低', 'low'],
      'medium': ['中', 'medium', 'med'],
      '中': ['中', 'medium', 'med'],
      'high': ['高', 'high'],
      '高': ['高', 'high'],
    }};
    const thinkInputToken = norm(wantThink).split(/\\s+/)[0] || norm(wantThink);
    const candidates = aliasMap[thinkInputToken] || [thinkInputToken];
    const menus = Array.from(document.querySelectorAll('gem-menu'));
    const thinkMenu = menus.length >= 2 ? menus[menus.length - 1] : menus[0];
    const thinkEls = thinkMenu
      ? Array.from(thinkMenu.querySelectorAll('gem-menu-item[role="menuitemradio"]:not([data-test-id^="bard-mode-option-"])'))
      : [];
    let chosenThink = null;
    for (const el of thinkEls) {{
      const firstLine = String(el.innerText || '').split(/\\r?\\n/).map((s) => s.trim()).filter(Boolean)[0] || '';
      const firstToken = norm(firstLine.split(/\\s+/)[0] || firstLine);
      if (candidates.some((c) => firstToken === c)) {{
        chosenThink = el;
        break;
      }}
    }}
    if (chosenThink) {{
      const fl = String(chosenThink.innerText || '').split(/\\r?\\n/).map((s) => s.trim()).filter(Boolean)[0] || '';
      matchedThinking = (fl.split(/\\s+/)[0] || fl) || wantThink;
      if (!isSelected(chosenThink)) {{
        chosenThink.click();
        await new Promise((r) => setTimeout(r, 260));
      }}
    }}
  }}

  await ensureClosed();
  const btnNow = String(btn.innerText || '').trim().replace(/\\s+/g, ' ');
  return {{
    ok: true,
    currentModel: matchedModel || btnNow,
    currentThinkingLevel: matchedThinking,
    buttonLabel: btnNow,
  }};
}})()
"""


def _build_js_send_prompt(prompt: str) -> str:
    encoded = json.dumps(prompt, ensure_ascii=False)
    return f"""
(async () => {{
  const promptText = {encoded};
  const editor =
    document.querySelector('rich-textarea div.ql-editor[contenteditable="true"]') ||
    document.querySelector('div.ql-editor[contenteditable="true"]') ||
    document.querySelector('[role="textbox"][contenteditable="true"]') ||
    document.querySelector('textarea');
  if (!editor) {{
    return {{ ok: false, error: '未找到 Gemini 输入框，请确认已在专用浏览器中登录 https://gemini.google.com/app' }};
  }}
  const countNodes = () => document.querySelectorAll('model-response, message-content').length;
  const countQueries = () => document.querySelectorAll('user-query').length;
  const getLastText = () => {{
    const nodes = document.querySelectorAll('model-response, .model-response-text, message-content');
    if (!nodes.length) return '';
    return String(nodes[nodes.length - 1].innerText || '').trim();
  }};
  const getEditorLen = () => String(editor.tagName === 'TEXTAREA' || editor.tagName === 'INPUT' ? (editor.value || '') : (editor.innerText || '')).trim().length;
  const isGeneratingNow = () => Boolean(
    document.querySelector('button[aria-label*="Stop" i], button[aria-label*="停止"], [data-mat-icon-name="stop"], .stop-icon')
  );
  const prevCount = countNodes();
  const prevQueries = countQueries();
  const prevLastText = getLastText();

  editor.focus();
  if (editor.tagName === 'TEXTAREA' || editor.tagName === 'INPUT') {{
    editor.value = promptText;
    editor.dispatchEvent(new Event('input', {{ bubbles: true }}));
  }} else {{
    try {{
      const sel = window.getSelection();
      const range = document.createRange();
      range.selectNodeContents(editor);
      sel.removeAllRanges();
      sel.addRange(range);
      document.execCommand('delete', false);
    }} catch (_e) {{}}

    // Method 1 (Primary): Native ClipboardEvent('paste') — Quill ingests full multi-line text cleanly in one atomic op
    try {{
      const dt = new DataTransfer();
      dt.setData('text/plain', promptText);
      const pasteEv = new ClipboardEvent('paste', {{ clipboardData: dt, bubbles: true, cancelable: true }});
      editor.dispatchEvent(pasteEv);
      await new Promise((r) => setTimeout(r, 140));
    }} catch (_e) {{}}

    // Method 2 (TrustedHTML-safe fallback): Build <p> paragraph nodes via replaceChildren() if paste was short/truncated
    const minExpected = Math.min(Math.floor(promptText.length * 0.75), 120);
    if (getEditorLen() < minExpected) {{
      try {{
        const nodes = [];
        for (const line of promptText.split(/\\r?\\n/)) {{
          const p = document.createElement('p');
          if (line) p.textContent = line;
          else p.appendChild(document.createElement('br'));
          nodes.push(p);
        }}
        editor.replaceChildren(...nodes);
        editor.classList.remove('ql-blank');
        editor.dispatchEvent(new Event('input', {{ bubbles: true }}));
        await new Promise((r) => setTimeout(r, 160));
      }} catch (_e) {{
        editor.textContent = promptText;
        editor.dispatchEvent(new Event('input', {{ bubbles: true }}));
      }}
    }}
  }}
  const insertedLen = getEditorLen();
  if (!insertedLen || (promptText.length >= 40 && insertedLen < Math.min(Math.floor(promptText.length * 0.5), 40))) {{
    return {{ ok: false, error: '未能将完整上下文填入 Gemini 输入框（实填 ' + insertedLen + '/' + promptText.length + ' 字）' }};
  }}

  const findSendBtn = () => {{
    const sels = [
      'button[aria-label*="发送"]',
      'button[aria-label*="Send" i]',
      'button.send-button',
      '.send-button-container button',
      'button[mattooltip*="发送"]',
      'button[mattooltip*="Send" i]',
    ];
    for (const s of sels) {{
      const list = document.querySelectorAll(s);
      for (const b of list) {{
        const r = b.getBoundingClientRect();
        if (r.width > 10 && r.height > 10 && !b.disabled && b.getAttribute('aria-disabled') !== 'true') {{
          return b;
        }}
      }}
    }}
    return null;
  }};

  // Wait up to 3.5s for Quill/Angular to finish ingesting long context and enable Send button
  let btn = null;
  const waitDeadline = Date.now() + 3500;
  while (Date.now() < waitDeadline) {{
    await new Promise((r) => setTimeout(r, 120));
    btn = findSendBtn();
    if (btn) break;
  }}

  const checkSubmitted = () => {{
    const curLen = getEditorLen();
    const cleared = curLen === 0 || (insertedLen >= 20 && curLen < insertedLen * 0.25);
    return cleared || countQueries() > prevQueries || countNodes() > prevCount || isGeneratingNow();
  }};

  let sendBtnCenter = null;
  let submitted = false;
  if (btn) {{
    const r = btn.getBoundingClientRect();
    sendBtnCenter = [Math.round(r.x + r.width / 2), Math.round(r.y + r.height / 2)];
    for (let attempt = 0; attempt < 2 && !submitted; attempt++) {{
      btn.click();
      for (let t = 0; t < 8; t++) {{
        await new Promise((r) => setTimeout(r, 140));
        if (checkSubmitted()) {{
          submitted = true;
          break;
        }}
      }}
      if (!submitted) {{
        btn = findSendBtn() || btn;
      }}
    }}
  }}
  return {{ ok: true, submitted, sendBtnCenter, prevCount, prevQueries, prevLastText, insertedLen, editorLen: getEditorLen() }};
}})()
"""


_JS_READ_LATEST_RESPONSE = r"""
(() => {
  const stopBtn =
    document.querySelector('button[aria-label*="Stop" i]') ||
    document.querySelector('button[aria-label*="停止"]') ||
    document.querySelector('[data-mat-icon-name="stop"], .stop-icon');
  const generating = Boolean(
    (stopBtn && stopBtn.offsetParent !== null) ||
    document.querySelector('model-response .avatar_spinner_animation, .pending-response, mat-progress-bar')
  );
  const containers = Array.from(document.querySelectorAll('model-response'));
  const latestResp = containers.length ? containers[containers.length - 1] : null;
  let target = latestResp;
  if (target) {
    const contentEl =
      target.querySelector('message-content .markdown') ||
      target.querySelector('.markdown') ||
      target.querySelector('message-content') ||
      target.querySelector('.model-response-text') ||
      target;
    target = contentEl;
  } else {
    const fallback = document.querySelectorAll('.model-response-text, message-content');
    target = fallback.length ? fallback[fallback.length - 1] : null;
  }

  let thoughtText = '';
  if (latestResp) {
    const thEl = latestResp.querySelector('model-thoughts, [class*="thought"], [data-test-id*="thought"]');
    if (thEl) {
      thoughtText = String(thEl.innerText || '')
        .replace(/Gemini\s*说/g, '')
        .replace(/立即回答/g, '')
        .replace(/\s+/g, ' ')
        .trim()
        .slice(0, 260);
    }
  }

  const extractClean = (root) => {
    if (!root) return '';
    const clone = root.cloneNode(true);
    clone.querySelectorAll('button, .code-block-decoration, .response-footer, .tts-button, mat-icon, .feedback-buttons').forEach((n) => n.remove());
    return String(clone.innerText || clone.textContent || '').replace(/\n{3,}/g, '\n\n').trim();
  };

  const count = document.querySelectorAll('model-response, message-content').length;
  return {
    count,
    generating,
    text: extractClean(target),
    thoughtText,
  };
})()
"""


_JS_DISMISS_BENIGN_DIALOG = r"""
(() => {
  const dialogs = Array.from(document.querySelectorAll('[role="dialog"], .mat-mdc-dialog-container, .cdk-overlay-pane'));
  for (const dlg of dialogs) {
    const txt = String(dlg.innerText || '').trim();
    if (!txt) continue;
    // Strictly only dismiss Google Gemini benign wellbeing / break reminders (never touch auth/payment/permission prompts)
    const isBreakNudge = /(休息一下|聊了好一会儿|稍微休息一下|Take a break|chatting with Gemini for a while|AI 助理，而不是真人)/i.test(txt);
    if (!isBreakNudge) continue;
    const btns = Array.from(dlg.querySelectorAll('button'));
    const okBtn = btns.find((b) => /^(知道了|好的|关闭|Got it|Dismiss|OK)$/i.test(String(b.innerText || '').trim()));
    if (okBtn) {
      okBtn.click();
      return { dismissed: true, reason: 'wellbeing_break_nudge' };
    }
  }
  return { dismissed: false };
})()
"""


# ── Local Workspace Tool Sandbox & Protocol for Gemini Web ────────────────────


def _normalize_workspace_permission(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if raw in GEMINI_WORKSPACE_PERMISSIONS:
        return raw
    return DEFAULT_GEMINI_WORKSPACE_PERMISSION


def _build_workspace_tool_instructions(cwd: str, permission: str) -> str:
    """Concise, unambiguous tool protocol injected when workspace tools are enabled."""
    perm = _normalize_workspace_permission(permission)
    if perm == "chat_only" or not cwd:
        return ""
    can_write = perm == "read_write"
    perm_label = "读写工作区（可读取、看图与写入/修改工作区文件）" if can_write else "只读工作区（可读取、搜索与看图，禁止修改文件）"
    tools_lines = [
        '- `list_dir`: `{"tool":"list_dir","path":"","max_depth":2,"glob":"*"}` — 列出目录内容',
        '- `search_files`: `{"tool":"search_files","query":"关键词","path":"","glob":"*","is_regex":false}` — 搜索工作区文件内容',
        '- `read_file`: `{"tool":"read_file","path":"相对路径或文件名","start_line":1,"end_line":260}` — 读取文本/代码文件（带行号）',
        '- `view_image`: `{"tool":"view_image","path":"图片路径或文件名.png"}` — 让宿主将本地图片直接上传给你亲眼查看',
    ]
    if can_write:
        tools_lines.extend(
            [
                '- `write_file`: `{"tool":"write_file","path":"相对路径","content":"完整文本","overwrite":true}` — 创建或覆盖写入工作区文件',
                '- `edit_file`: `{"tool":"edit_file","path":"相对路径","target":"原文片段","replacement":"替换文本","replace_all":false}` — 精准局部替换工作区文件',
            ]
        )
    return "\n".join(
        [
            f"【本地工作区工具能力 · 权限：{perm_label}】",
            f"- 工作区根目录：`{cwd}`（严格限定在此目录内，禁止路径逃逸或改写 `.git/`）",
            "- 可用工具：",
            *tools_lines,
            "- 调用格式（极重要）：当你需要读取/搜索/查看本地图片或写入/修改文件时，请输出一个或多个以下标记块并**立即停止**等待宿主回传结果，不要猜测或编造文件内容：",
            '  [[HUB_TOOL]]{"tool":"read_file","path":"README.md","start_line":1,"end_line":120}[[/HUB_TOOL]]',
            "- 若无需调用工具，请直接用正常文字/Markdown 回复，不要输出 `[[HUB_TOOL]]`。",
        ]
    )


def _parse_gemini_tool_calls(text: str) -> list[dict[str, Any]]:
    """Extract [[HUB_TOOL]]...[[/HUB_TOOL]] JSON tool invocations from Gemini Web output."""
    raw = str(text or "")
    if "HUB_TOOL" not in raw.upper():
        return []
    matches = re.findall(r"\[\[\s*HUB_TOOL\s*\]\]([\s\S]*?)\[\[\s*/\s*HUB_TOOL\s*\]\]", raw, flags=re.IGNORECASE)
    calls: list[dict[str, Any]] = []
    for block in matches:
        snippet = block.strip()
        # Strip accidental markdown code fences inside the tag
        snippet = re.sub(r"^```(?:json)?\s*", "", snippet, flags=re.IGNORECASE)
        snippet = re.sub(r"\s*```$", "", snippet).strip()
        if not snippet:
            continue
        parsed: Any = None
        try:
            parsed = json.loads(snippet)
        except Exception:
            # Tolerate unescaped Windows backslashes inside JSON strings (e.g. "scripts\a.gd")
            try:
                fixed = re.sub(r'(?<!\\)\\(?![\\/"bfnrtu])', r"\\\\", snippet)
                parsed = json.loads(fixed)
            except Exception:
                continue
        if isinstance(parsed, dict) and parsed.get("tool"):
            calls.append(parsed)
        elif isinstance(parsed, list):
            for item in parsed:
                if isinstance(item, dict) and item.get("tool"):
                    calls.append(item)
        if len(calls) >= MAX_GEMINI_TOOL_CALLS_PER_ROUND:
            break
    return calls[:MAX_GEMINI_TOOL_CALLS_PER_ROUND]


def _strip_hub_tool_blocks(text: str) -> str:
    return re.sub(r"\[\[\s*HUB_TOOL\s*\]\][\s\S]*?\[\[\s*/\s*HUB_TOOL\s*\]\]", "", str(text or ""), flags=re.IGNORECASE).strip()


class _GeminiWorkspaceTools:
    """Path-jailed local workspace file reader/writer and image locator for Gemini Web."""

    def __init__(self, workspace_root: Path, permission: str) -> None:
        self.root = workspace_root.resolve()
        self.permission = _normalize_workspace_permission(permission)

    def _is_within_root(self, target: Path) -> bool:
        try:
            target.resolve().relative_to(self.root)
            return True
        except Exception:
            return False

    def _find_by_basename(self, name: str, *, image_only: bool = False) -> list[Path]:
        """Fast bounded search inside workspace_root when Gemini only gives a filename like STOP_B.png."""
        target_lower = Path(name).name.lower()
        if not target_lower or target_lower in (".", ".."):
            return []
        found: list[Path] = []
        visited_dirs = 0
        for cur_dir, dirs, files in os.walk(self.root):
            cur_p = Path(cur_dir)
            try:
                depth = len(cur_p.relative_to(self.root).parts)
            except Exception:
                depth = 99
            dirs[:] = [d for d in dirs if d not in GEMINI_SKIP_DIRS and not d.startswith(".git")]
            if depth >= 6:
                dirs[:] = []
            visited_dirs += 1
            if visited_dirs > 4000:
                break
            for fn in files:
                if fn.lower() == target_lower:
                    fp = (cur_p / fn).resolve()
                    if image_only and fp.suffix.lower() not in GEMINI_IMAGE_EXTS:
                        continue
                    if self._is_within_root(fp):
                        found.append(fp)
                        if len(found) >= 8:
                            return found
        return found

    def _resolve_path(self, raw_path: str, *, for_write: bool = False, allow_basename_search: bool = False, image_only: bool = False) -> tuple[Path | None, str]:
        s = str(raw_path or "").strip().strip('"').strip("'")
        if not s:
            if for_write:
                return None, "路径不能为空"
            return self.root, ""
        # Strip file:/// prefix if present
        if s.lower().startswith("file:///"):
            s = urllib.parse.unquote(s[8:])
        p = Path(s)
        cand = p.resolve() if p.is_absolute() else (self.root / p).resolve()
        if not self._is_within_root(cand):
            return None, f"拒绝访问工作区之外的路径：{s}"
        rel = cand.relative_to(self.root)
        if for_write and any(part.lower() == ".git" for part in rel.parts):
            return None, "禁止修改 .git 内部目录文件"
        if not cand.exists() and allow_basename_search and ".." not in s and not p.is_absolute():
            matches = self._find_by_basename(s, image_only=image_only)
            if matches:
                # Prefer most recently modified match
                matches.sort(key=lambda x: x.stat().st_mtime if x.exists() else 0.0, reverse=True)
                return matches[0], ""
        return cand, ""

    def _rel(self, p: Path) -> str:
        try:
            return p.resolve().relative_to(self.root).as_posix() or "."
        except Exception:
            return p.name

    def execute(self, call: dict[str, Any]) -> dict[str, Any]:
        tool = str(call.get("tool") or "").strip().lower()
        if self.permission == "chat_only":
            return {"ok": False, "tool": tool, "error": "当前 Gemini 网页端权限为「纯聊天」，已禁止本地工具调用。"}

        if tool == "list_dir":
            raw_p = str(call.get("path") or "")
            max_depth = max(1, min(4, int(call.get("max_depth") or 2)))
            pattern = str(call.get("glob") or "*").strip() or "*"
            target, err = self._resolve_path(raw_p)
            if err or not target:
                return {"ok": False, "tool": tool, "error": err or "无效目录"}
            if not target.exists() or not target.is_dir():
                return {"ok": False, "tool": tool, "error": f"目录不存在：{raw_p or '.'}"}
            import fnmatch

            entries: list[str] = []
            truncated = False
            for cur_dir, dirs, files in os.walk(target):
                cur_p = Path(cur_dir)
                depth = len(cur_p.relative_to(target).parts)
                dirs[:] = sorted(d for d in dirs if d not in GEMINI_SKIP_DIRS)
                if depth >= max_depth:
                    dirs[:] = []
                if depth > 0:
                    entries.append(f"[dir]  {self._rel(cur_p)}/")
                for fn in sorted(files):
                    if pattern != "*" and not fnmatch.fnmatch(fn, pattern):
                        continue
                    fp = cur_p / fn
                    try:
                        sz = fp.stat().st_size
                    except Exception:
                        sz = 0
                    entries.append(f"[file] {self._rel(fp)} ({sz:,} B)")
                    if len(entries) >= 120:
                        truncated = True
                        break
                if truncated:
                    break
            return {
                "ok": True,
                "tool": tool,
                "audit": f"list_dir({raw_p or '.'})",
                "output": f"目录 `{self._rel(target)}`（{len(entries)} 项{'，已截断' if truncated else ''}）：\n" + ("\n".join(entries) if entries else "(空目录)"),
            }

        if tool == "search_files":
            query = str(call.get("query") or "").strip()
            if not query:
                return {"ok": False, "tool": tool, "error": "search_files 需要非空的 query 参数"}
            raw_p = str(call.get("path") or "")
            pattern = str(call.get("glob") or "*").strip() or "*"
            is_regex = bool(call.get("is_regex", False))
            target, err = self._resolve_path(raw_p)
            if err or not target or not target.exists():
                return {"ok": False, "tool": tool, "error": err or f"路径不存在：{raw_p}"}
            import fnmatch

            try:
                rx = re.compile(query if is_regex else re.escape(query), re.IGNORECASE)
            except re.error as exc:
                return {"ok": False, "tool": tool, "error": f"正则表达式无效：{exc}"}
            hits: list[str] = []
            scanned = 0
            search_files_list: list[Path] = []
            if target.is_file():
                search_files_list.append(target)
            else:
                for cur_dir, dirs, files in os.walk(target):
                    dirs[:] = [d for d in dirs if d not in GEMINI_SKIP_DIRS]
                    for fn in files:
                        if pattern != "*" and not fnmatch.fnmatch(fn, pattern):
                            continue
                        fp = Path(cur_dir) / fn
                        if fp.suffix.lower() in GEMINI_IMAGE_EXTS or fp.suffix.lower() in {".glb", ".sqlite3", ".db", ".exe", ".dll", ".zip", ".pdf", ".mp4", ".ogg", ".wav", ".ttf", ".otf"}:
                            continue
                        search_files_list.append(fp)
                        if len(search_files_list) >= 1500:
                            break
                    if len(search_files_list) >= 1500:
                        break
            for fp in search_files_list:
                try:
                    if fp.stat().st_size > 1_048_576:
                        continue
                    content = fp.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    continue
                scanned += 1
                rel = self._rel(fp)
                for idx, ln in enumerate(content.splitlines(), 1):
                    if rx.search(ln):
                        hits.append(f"{rel}:{idx}: {ln.strip()[:220]}")
                        if len(hits) >= 60:
                            break
                if len(hits) >= 60:
                    break
            return {
                "ok": True,
                "tool": tool,
                "audit": f"search_files({query[:32]})",
                "output": f"搜索 `{query}`（扫描 {scanned} 个文件，命中 {len(hits)} 条）：\n" + ("\n".join(hits) if hits else "(无匹配)"),
            }

        if tool == "read_file":
            raw_p = str(call.get("path") or "")
            target, err = self._resolve_path(raw_p, allow_basename_search=True)
            if err or not target:
                return {"ok": False, "tool": tool, "error": err or "路径无效"}
            if not target.exists() or not target.is_file():
                return {"ok": False, "tool": tool, "error": f"文件不存在：{raw_p}"}
            if target.suffix.lower() in GEMINI_IMAGE_EXTS:
                # Smart redirect: if Gemini called read_file on an image, treat as view_image!
                return self.execute({"tool": "view_image", "path": self._rel(target)})
            try:
                raw_bytes = target.read_bytes()
            except Exception as exc:
                return {"ok": False, "tool": tool, "error": f"读取失败：{exc}"}
            if b"\x00" in raw_bytes[:4096]:
                return {"ok": False, "tool": tool, "error": f"`{self._rel(target)}` 为二进制文件（{len(raw_bytes):,} B），无法按文本读取。"}
            all_lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
            total = len(all_lines)
            start_line = max(1, int(call.get("start_line") or 1))
            end_line = int(call.get("end_line") or (start_line + 259))
            end_line = max(start_line, min(total, end_line))
            slice_lines = all_lines[start_line - 1 : end_line]
            numbered = [f"L{start_line + i}: {ln}" for i, ln in enumerate(slice_lines)]
            body = "\n".join(numbered)
            truncated_note = ""
            if len(body) > 24_000:
                body = body[:24_000].rstrip() + "\n…(单次返回超过 24,000 字符已截断，请缩小 start_line/end_line 分段读取)"
                truncated_note = " · 已截断"
            rel = self._rel(target)
            return {
                "ok": True,
                "tool": tool,
                "audit": f"read_file({rel})",
                "output": f"文件 `{rel}`（第 {start_line}–{end_line} 行 / 共 {total} 行{truncated_note}）：\n{body}",
            }

        if tool == "view_image":
            raw_p = str(call.get("path") or "")
            target, err = self._resolve_path(raw_p, allow_basename_search=True, image_only=True)
            if err or not target:
                return {"ok": False, "tool": tool, "error": err or "图片路径无效"}
            if not target.exists() or not target.is_file():
                return {"ok": False, "tool": tool, "error": f"未在工作区找到图片：{raw_p}"}
            if target.suffix.lower() not in GEMINI_IMAGE_EXTS:
                return {"ok": False, "tool": tool, "error": f"不支持的图片格式：{target.suffix}"}
            try:
                sz = target.stat().st_size
            except Exception:
                sz = 0
            if sz <= 0 or sz > 20 * 1024 * 1024:
                return {"ok": False, "tool": tool, "error": f"图片大小超出限制（{sz:,} B，上限 20MB）"}
            rel = self._rel(target)
            return {
                "ok": True,
                "tool": tool,
                "audit": f"view_image({rel})",
                "imagePath": str(target),
                "output": f"已将图片 `{rel}`（{sz:,} B）作为本轮附件上传至你的输入框，请直接查看图片内容并结合分析。",
            }

        if tool in ("write_file", "edit_file"):
            if self.permission != "read_write":
                return {
                    "ok": False,
                    "tool": tool,
                    "error": f"当前 Gemini 网页端权限为「只读工作区」，已拒绝执行 `{tool}`。如需写入，请在「设置 → 云端与远程 → Gemini 网页端」切为「读写」。",
                }

        if tool == "write_file":
            raw_p = str(call.get("path") or "")
            content = str(call.get("content") if call.get("content") is not None else "")
            overwrite = bool(call.get("overwrite", True))
            target, err = self._resolve_path(raw_p, for_write=True)
            if err or not target:
                return {"ok": False, "tool": tool, "error": err or "路径无效"}
            encoded = content.encode("utf-8")
            if len(encoded) > 512 * 1024:
                return {"ok": False, "tool": tool, "error": f"写入内容超过 512KB 上限（当前 {len(encoded):,} B）"}
            if target.exists() and not overwrite:
                return {"ok": False, "tool": tool, "error": f"文件已存在且 overwrite=false：{self._rel(target)}"}
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(encoded)
            except Exception as exc:
                return {"ok": False, "tool": tool, "error": f"写入失败：{exc}"}
            rel = self._rel(target)
            line_cnt = len(content.splitlines())
            return {
                "ok": True,
                "tool": tool,
                "audit": f"write_file({rel})",
                "output": f"已写入 `{rel}`（{line_cnt} 行，{len(encoded):,} B）。",
            }

        if tool == "edit_file":
            raw_p = str(call.get("path") or "")
            old_str = str(call.get("target") if call.get("target") is not None else "")
            new_str = str(call.get("replacement") if call.get("replacement") is not None else "")
            replace_all = bool(call.get("replace_all", False))
            if not old_str:
                return {"ok": False, "tool": tool, "error": "edit_file 需要非空的 target 原文片段"}
            target, err = self._resolve_path(raw_p, for_write=True)
            if err or not target:
                return {"ok": False, "tool": tool, "error": err or "路径无效"}
            if not target.exists() or not target.is_file():
                return {"ok": False, "tool": tool, "error": f"文件不存在：{raw_p}"}
            try:
                src_text = target.read_text(encoding="utf-8")
            except Exception as exc:
                return {"ok": False, "tool": tool, "error": f"读取原文件失败：{exc}"}
            cnt = src_text.count(old_str)
            if cnt == 0:
                return {"ok": False, "tool": tool, "error": f"在 `{self._rel(target)}` 中未找到完全匹配的 target 文本（请先 read_file 核对精确缩进与换行）。"}
            if cnt > 1 and not replace_all:
                return {"ok": False, "tool": tool, "error": f"target 在 `{self._rel(target)}` 中匹配到 {cnt} 处；请补充更多上下文行使其唯一，或传 replace_all=true。"}
            updated = src_text.replace(old_str, new_str) if replace_all else src_text.replace(old_str, new_str, 1)
            encoded = updated.encode("utf-8")
            if len(encoded) > 512 * 1024:
                return {"ok": False, "tool": tool, "error": "修改后文件超过 512KB 上限"}
            try:
                target.write_bytes(encoded)
            except Exception as exc:
                return {"ok": False, "tool": tool, "error": f"保存修改失败：{exc}"}
            rel = self._rel(target)
            replaced_n = cnt if replace_all else 1
            return {
                "ok": True,
                "tool": tool,
                "audit": f"edit_file({rel})",
                "output": f"已完成 `{rel}` 的局部替换（共替换 {replaced_n} 处，现大小 {len(encoded):,} B）。",
            }

        return {"ok": False, "tool": tool, "error": f"未知工具名：`{tool}`"}


def _upload_files_via_cdp(ws: _CdpWebSocket, file_paths: list[str]) -> tuple[list[str], list[str]]:
    """Attach local images/files to Gemini Web composer via CDP DOM.setFileInputFiles (+ paste fallback for images)."""
    valid: list[Path] = []
    seen: set[str] = set()
    for fp in file_paths or []:
        p = Path(str(fp or "").strip())
        if not p.is_file():
            continue
        key = str(p.resolve()).lower()
        if key in seen:
            continue
        seen.add(key)
        valid.append(p.resolve())
    if not valid:
        return [], []

    img_files = [str(p) for p in valid if p.suffix.lower() in GEMINI_IMAGE_EXTS]
    doc_files = [str(p) for p in valid if p.suffix.lower() not in GEMINI_IMAGE_EXTS]
    uploaded: list[str] = []
    errors: list[str] = []

    def _count_previews() -> tuple[int, bool]:
        try:
            st = ws.eval_js(
                r"""(() => {
                    const prevs = document.querySelectorAll(
                        'uploader-file-preview, [class*="file-preview"], [class*="attachment-preview"], .file-preview-container img, .image-preview, button[aria-label*="移除"], button[aria-label*="Remove" i]'
                    );
                    const spinners = document.querySelectorAll(
                        'uploader-file-preview mat-progress-spinner, uploader-file-preview .mat-mdc-progress-spinner, .file-preview-container mat-progress-bar, [aria-label*="上传中"], [aria-label*="Uploading" i]'
                    );
                    return { count: prevs.length, uploading: spinners.length > 0 };
                })()""",
                await_promise=False,
                timeout=3.0,
            )
            if isinstance(st, dict):
                return int(st.get("count") or 0), bool(st.get("uploading"))
        except Exception:
            pass
        return 0, False

    def _wait_upload_settle(before_cnt: int, wait_sec: float = 8.0) -> bool:
        deadline = time.monotonic() + wait_sec
        saw_increase = False
        while time.monotonic() < deadline:
            time.sleep(0.35)
            cnt, busy = _count_previews()
            if cnt > before_cnt:
                saw_increase = True
            if saw_increase and not busy:
                time.sleep(0.25)
                return True
        return saw_increase

    def _set_input_files(files_batch: list[str], *, prefer_images: bool) -> bool:
        if not files_batch:
            return True
        before_cnt, _ = _count_previews()
        try:
            ws.call("DOM.enable", {}, timeout=5.0)
            doc = ws.call("DOM.getDocument", {"depth": -1, "pierce": True}, timeout=8.0)
            root_id = int((doc.get("root") or {}).get("nodeId") or 0)
            if not root_id:
                return False
            q = ws.call("DOM.querySelectorAll", {"nodeId": root_id, "selector": 'input[type="file"]'}, timeout=5.0)
            node_ids = [int(n) for n in (q.get("nodeIds") or []) if n]
            if not node_ids:
                return False
            chosen_id = 0
            fallback_id = node_ids[0]
            for nid in node_ids:
                try:
                    attrs_res = ws.call("DOM.getAttributes", {"nodeId": nid}, timeout=3.0)
                    attrs = attrs_res.get("attributes") or []
                    amap = {str(attrs[i]).lower(): str(attrs[i + 1]) for i in range(0, len(attrs) - 1, 2)}
                    acc = amap.get("accept", "").lower()
                    if prefer_images and "image" in acc:
                        chosen_id = nid
                        break
                    if not prefer_images and (".txt" in acc or ".pdf" in acc or ".md" in acc):
                        chosen_id = nid
                        break
                except Exception:
                    continue
            target_nid = chosen_id or fallback_id
            ws.call("DOM.setFileInputFiles", {"nodeId": target_nid, "files": files_batch}, timeout=10.0)
            return _wait_upload_settle(before_cnt, wait_sec=8.0)
        except Exception as exc:
            errors.append(f"CDP 上传失败: {exc}")
            return False

    def _paste_image_fallback(img_path: str) -> bool:
        p = Path(img_path)
        try:
            raw_b = p.read_bytes()
            if len(raw_b) > 10 * 1024 * 1024:
                return False
            ext = p.suffix.lower().lstrip(".")
            mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp", "gif": "image/gif", "bmp": "image/bmp"}.get(ext, "image/png")
            b64 = base64.b64encode(raw_b).decode("ascii")
            before_cnt, _ = _count_previews()
            js = f"""(async () => {{
                const ed = document.querySelector('rich-textarea div.ql-editor[contenteditable="true"], div.ql-editor[contenteditable="true"], [role="textbox"][contenteditable="true"]');
                if (!ed) return false;
                ed.focus();
                const bin = atob({json.dumps(b64)});
                const arr = new Uint8Array(bin.length);
                for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
                const file = new File([arr], {json.dumps(p.name)}, {{ type: {json.dumps(mime)} }});
                const dt = new DataTransfer();
                dt.items.add(file);
                const ev = new ClipboardEvent('paste', {{ clipboardData: dt, bubbles: true, cancelable: true }});
                ed.dispatchEvent(ev);
                return true;
            }})()"""
            ok = ws.eval_js(js, await_promise=True, timeout=10.0)
            if ok:
                return _wait_upload_settle(before_cnt, wait_sec=6.0)
        except Exception:
            pass
        return False

    if img_files:
        if _set_input_files(img_files, prefer_images=True):
            uploaded.extend(img_files)
        else:
            for ip in img_files:
                if _paste_image_fallback(ip):
                    uploaded.append(ip)
                else:
                    errors.append(f"图片未能附加：{Path(ip).name}")
    if doc_files:
        if _set_input_files(doc_files, prefer_images=False):
            uploaded.extend(doc_files)
        else:
            errors.extend(f"文件未能附加：{Path(dp).name}" for dp in doc_files)

    return uploaded, errors


# ── Gemini Web Bridge Manager ─────────────────────────────────────────────────


class GeminiWebBridgeManager:
    """Manages isolated Chrome/Edge CDP connection and async chat turns with Gemini Web."""

    def __init__(self, hub: Any) -> None:
        self.hub = hub
        self._lock = threading.RLock()
        self._health_cache_ts: float = 0.0
        self._health_cache: dict[str, Any] = {}
        self._health_refreshing: bool = False
        # task_id -> {roomId, taskId, startedAtMs, prompt, liveText, updatedAtMs, status}
        self._active: dict[str, dict[str, Any]] = {}
        self._send_lock = threading.Lock()
        self._models_cache: list[dict[str, Any]] = []
        self._thinking_cache: list[dict[str, Any]] = []
        self._models_cache_ts: float = 0.0
        self._active_model_label: str = ""
        self._active_thinking_label: str = ""
        # room_id -> last announced workspacePermission in the active Gemini Web chat
        self._room_tool_perm_announced: dict[str, str] = {}

    # ── Config ────────────────────────────────────────────────────────────────

    def get_effective_config(self) -> dict[str, Any]:
        stored = self.hub.get_gemini_config() if hasattr(self.hub, "get_gemini_config") else {}
        if not isinstance(stored, dict):
            stored = {}
        enabled = bool(stored.get("enabled", True))
        try:
            port = int(stored.get("cdpPort") or DEFAULT_GEMINI_CDP_PORT)
        except Exception:
            port = DEFAULT_GEMINI_CDP_PORT
        port = max(1024, min(65535, port))
        profile_dir = str(stored.get("profileDir") or "").strip() or str(DEFAULT_GEMINI_PROFILE_DIR)
        browser_path = _detect_browser_executable(str(stored.get("browserPath") or ""))
        app_url = str(stored.get("appUrl") or "").strip() or DEFAULT_GEMINI_URL
        headless_mode = bool(stored.get("headlessMode", False))
        preferred_model = str(stored.get("model") or "").strip()
        preferred_thinking = str(stored.get("thinkingLevel") or "").strip()
        workspace_permission = _normalize_workspace_permission(stored.get("workspacePermission"))
        return {
            "enabled": enabled,
            "cdpPort": port,
            "cdpHost": "127.0.0.1",
            "profileDir": profile_dir,
            "browserPath": browser_path,
            "browserAvailable": bool(browser_path),
            "appUrl": app_url,
            "headlessMode": headless_mode,
            "model": preferred_model,
            "thinkingLevel": preferred_thinking,
            "workspacePermission": workspace_permission,
        }

    def _mode_marker_path(self, profile_dir: str | Path) -> Path:
        return Path(profile_dir) / ".codex_hub_mode"

    def _read_running_headless(self, ver_info: Any, profile_dir: str | Path) -> bool:
        if isinstance(ver_info, dict):
            ua = str(ver_info.get("User-Agent") or "").lower()
            br = str(ver_info.get("Browser") or "").lower()
            if "headless" in ua or "headless" in br:
                return True
        try:
            marker = self._mode_marker_path(profile_dir)
            if marker.is_file():
                return marker.read_text(encoding="utf-8").strip().lower() == "headless"
        except Exception:
            pass
        return False

    def _write_mode_marker(self, profile_dir: str | Path, headless: bool) -> None:
        try:
            p = Path(profile_dir)
            p.mkdir(parents=True, exist_ok=True)
            self._mode_marker_path(p).write_text("headless" if headless else "visible", encoding="utf-8")
        except Exception:
            pass

    def update_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        if hasattr(self.hub, "set_gemini_config"):
            self.hub.set_gemini_config(updates)
        with self._lock:
            self._health_cache_ts = 0.0
        return self.get_health(force=True)

    # ── CDP HTTP Target Discovery ─────────────────────────────────────────────

    def _cdp_http_json(self, port: int, path: str, timeout: float = 1.5, method: str = "GET") -> Any:
        url = f"http://127.0.0.1:{port}{path}"
        req = urllib.request.Request(url, method=method)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}

    def _find_gemini_target(self, port: int) -> dict[str, Any] | None:
        targets = self._cdp_http_json(port, "/json/list", timeout=1.5)
        if not isinstance(targets, list):
            return None
        pages = [t for t in targets if isinstance(t, dict) and t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
        for t in pages:
            u = str(t.get("url") or "").lower()
            if "gemini.google.com" in u:
                return t
        for t in pages:
            u = str(t.get("url") or "").lower()
            if "accounts.google.com" in u:
                return t
        return pages[0] if pages else None

    # ── Health Check ──────────────────────────────────────────────────────────

    def _compute_health_base(self) -> dict[str, Any]:
        cfg = self.get_effective_config()
        base: dict[str, Any] = {
            **cfg,
            "configured": bool(cfg["enabled"] and cfg["browserAvailable"]),
            "browserRunning": False,
            "runningHeadless": False,
            "tabOpen": False,
            "loggedIn": False,
            "ready": False,
            "tabUrl": "",
            "tabTitle": "",
            "lastError": "",
            "activeModel": self._active_model_label or cfg.get("model") or "",
            "activeThinkingLevel": self._active_thinking_label or cfg.get("thinkingLevel") or "",
            "availableModels": list(self._models_cache) if self._models_cache else list(FALLBACK_GEMINI_MODELS),
            "availableThinkingLevels": list(self._thinking_cache) if self._thinking_cache else list(FALLBACK_GEMINI_THINKING_LEVELS),
        }
        if not cfg["enabled"]:
            base["lastError"] = "已在设置中关闭 Gemini 网页直连"
        else:
            try:
                ver_info = self._cdp_http_json(cfg["cdpPort"], "/json/version", timeout=1.0)
                base["browserRunning"] = True
                base["runningHeadless"] = self._read_running_headless(ver_info, cfg["profileDir"])
                target = self._find_gemini_target(cfg["cdpPort"])
                if target and target.get("webSocketDebuggerUrl"):
                    base["tabUrl"] = str(target.get("url") or "")
                    base["tabTitle"] = str(target.get("title") or "")
                    is_gem = "gemini.google.com" in base["tabUrl"].lower()
                    base["tabOpen"] = is_gem
                    if is_gem:
                        try:
                            with _CdpWebSocket(str(target["webSocketDebuggerUrl"]), timeout=2.5) as ws:
                                probe = ws.eval_js(_JS_PROBE_STATE, await_promise=False, timeout=2.5)
                            if isinstance(probe, dict):
                                base["loggedIn"] = bool(probe.get("loggedIn") or probe.get("loggedInOtherPage"))
                                base["tabTitle"] = str(probe.get("title") or base["tabTitle"])
                                probed_model = str(probe.get("currentModel") or "").strip()
                                if probed_model:
                                    self._active_model_label = probed_model
                                    base["activeModel"] = probed_model
                                if base["loggedIn"] and (not self._models_cache or (time.monotonic() - self._models_cache_ts) > 600.0):
                                    try:
                                        with _CdpWebSocket(str(target["webSocketDebuggerUrl"]), timeout=3.5) as ws_m:
                                            mres = ws_m.eval_js(_JS_LIST_MODELS, await_promise=True, timeout=3.5)
                                        if isinstance(mres, dict) and mres.get("ok"):
                                            ml = mres.get("models") if isinstance(mres.get("models"), list) else []
                                            tl = mres.get("thinkingLevels") if isinstance(mres.get("thinkingLevels"), list) else []
                                            if ml:
                                                self._models_cache = ml
                                                base["availableModels"] = list(ml)
                                            if tl:
                                                self._thinking_cache = tl
                                                base["availableThinkingLevels"] = list(tl)
                                            if mres.get("currentModel"):
                                                self._active_model_label = str(mres["currentModel"])
                                                base["activeModel"] = self._active_model_label
                                            if mres.get("currentThinkingLevel"):
                                                self._active_thinking_label = str(mres["currentThinkingLevel"])
                                                base["activeThinkingLevel"] = self._active_thinking_label
                                            self._models_cache_ts = time.monotonic()
                                    except Exception:
                                        pass
                                if not base["loggedIn"]:
                                    base["lastError"] = (
                                        "后台登录态已失效，请点「显示窗口」重新登录 Google"
                                        if base["runningHeadless"]
                                        else "专用窗口已打开，请完成 Google 登录"
                                    )
                        except Exception as exc:
                            base["lastError"] = f"CDP 探测失败: {str(exc)[:140]}"
                    else:
                        base["lastError"] = "专用窗口未停留在 gemini.google.com，点击「打开窗口」跳转"
                else:
                    base["lastError"] = "专用浏览器无可用标签页"
                base["ready"] = bool(base["browserRunning"] and base["tabOpen"] and base["loggedIn"])
            except Exception:
                base["lastError"] = (
                    "后台静默浏览器未启动（点「静默启动」或直接发消息时自动唤醒）"
                    if cfg["headlessMode"]
                    else "专用 Gemini 浏览器未启动（点击「打开窗口」）"
                )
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
            if age >= 20.0 and not refreshing:
                with self._lock:
                    if not self._health_refreshing:
                        self._health_refreshing = True
                        threading.Thread(
                            target=self._compute_health_base,
                            name="gemini-health-refresh",
                            daemon=True,
                        ).start()
            return self._attach_runtime_fields(cached, room_id)

        base = self._compute_health_base()
        return self._attach_runtime_fields(base, room_id)

    def _attach_runtime_fields(self, base: dict[str, Any], room_id: str | None) -> dict[str, Any]:
        out = dict(base)
        with self._lock:
            items = list(self._active.values())
            room_items = [x for x in items if x.get("roomId") == room_id] if room_id else items
            earliest = min((int(x.get("startedAtMs") or 0) for x in room_items if x.get("startedAtMs")), default=0)
            out["running"] = len(room_items) > 0
            out["activeTaskId"] = str(room_items[0].get("taskId") or "") if room_items else None
            out["activeStartedAtMs"] = earliest or None
            out["pendingCount"] = len(room_items)
        return out

    def get_live_state(self, room_id: str) -> dict[str, Any]:
        with self._lock:
            room_items = [dict(x) for x in self._active.values() if x.get("roomId") == room_id]
        if not room_items:
            return {"running": False, "liveItems": []}
        live_items: list[dict[str, Any]] = []
        for info in room_items:
            tid = str(info.get("taskId") or "gemini")
            live_txt = str(info.get("liveText") or "").strip() or "已发送至 Gemini 网页端，正在生成回复…"
            live_items.append(
                {
                    "id": f"gemini_live_{tid}",
                    "kind": "reasoning",
                    "sender": "gemini",
                    "senderName": "Gemini",
                    "title": "Gemini · 网页端生成中",
                    "meta": tid,
                    "text": live_txt,
                    "taskId": tid,
                    "tsMs": int(info.get("updatedAtMs") or info.get("startedAtMs") or _now_ms()),
                    "running": True,
                }
            )
        return {
            "running": True,
            "activeTaskId": str(room_items[0].get("taskId") or ""),
            "activeStartedAtMs": min(int(x.get("startedAtMs") or 0) for x in room_items) or None,
            "liveItems": live_items,
        }

    # ── Browser Lifecycle & Chat Control ──────────────────────────────────────

    def close_browser(self) -> dict[str, Any]:
        cfg = self.get_effective_config()
        was_running = False
        try:
            ver = self._cdp_http_json(cfg["cdpPort"], "/json/version", timeout=1.0)
            was_running = True
            ws_url = str((ver or {}).get("webSocketDebuggerUrl") or "") if isinstance(ver, dict) else ""
            if ws_url:
                with _CdpWebSocket(ws_url, timeout=4.0) as ws:
                    ws.call("Browser.close", {}, timeout=4.0)
        except Exception:
            pass

        if was_running:
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                time.sleep(0.25)
                try:
                    self._cdp_http_json(cfg["cdpPort"], "/json/version", timeout=0.5)
                except Exception:
                    break
            # Small flush grace period for Windows profile lock release
            time.sleep(0.35)

        with self._lock:
            self._health_cache_ts = 0.0
        return {"ok": True, "wasRunning": was_running, "health": self.get_health(force=True)}

    def set_headless_mode(self, enabled: bool) -> dict[str, Any]:
        want = bool(enabled)
        if hasattr(self.hub, "set_gemini_config"):
            self.hub.set_gemini_config({"headlessMode": want})
        with self._lock:
            self._health_cache_ts = 0.0
        if want:
            res = self.launch_browser(headless=True, restart_if_mode_mismatch=True)
            return {**res, "headlessMode": True}
        return {"ok": True, "headlessMode": False, "health": self.get_health(force=True)}

    def launch_browser(
        self,
        open_url: str | None = None,
        *,
        headless: bool | None = None,
        restart_if_mode_mismatch: bool = True,
    ) -> dict[str, Any]:
        cfg = self.get_effective_config()
        target_url = str(open_url or cfg["appUrl"] or DEFAULT_GEMINI_URL).strip()
        want_headless = cfg["headlessMode"] if headless is None else bool(headless)

        # If already running on CDP port, check mode match or switch cleanly
        try:
            ver_info = self._cdp_http_json(cfg["cdpPort"], "/json/version", timeout=0.8)
            cur_headless = self._read_running_headless(ver_info, cfg["profileDir"])
            if restart_if_mode_mismatch and cur_headless != want_headless:
                self.close_browser()
            else:
                existing = self._find_gemini_target(cfg["cdpPort"])
                if existing and existing.get("webSocketDebuggerUrl"):
                    with _CdpWebSocket(str(existing["webSocketDebuggerUrl"]), timeout=4.0) as ws:
                        if not cur_headless:
                            ws.call("Page.bringToFront", {})
                        cur_u = str(existing.get("url") or "").lower()
                        if "gemini.google.com/app" not in cur_u and "accounts.google.com" not in cur_u:
                            ws.call("Page.navigate", {"url": target_url})
                else:
                    q = urllib.parse.quote(target_url, safe=":/?=&")
                    self._cdp_http_json(cfg["cdpPort"], f"/json/new?{q}", timeout=2.0, method="PUT")
                with self._lock:
                    self._health_cache_ts = 0.0
                return {"ok": True, "alreadyRunning": True, "runningHeadless": cur_headless, "health": self.get_health(force=True)}
        except Exception:
            pass

        exe = cfg["browserPath"]
        if not exe:
            return {"ok": False, "error": "未在本机找到 Chrome 或 Edge 可执行文件，请在设置中指定浏览器路径。"}

        profile_dir = Path(cfg["profileDir"])
        profile_dir.mkdir(parents=True, exist_ok=True)
        self._write_mode_marker(profile_dir, want_headless)
        cmd = [
            exe,
            f"--remote-debugging-port={cfg['cdpPort']}",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-blink-features=AutomationControlled",
        ]
        if want_headless:
            cmd.extend(
                [
                    "--headless=new",
                    "--window-size=1280,900",
                    "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
                ]
            )
        cmd.append(target_url)

        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt" and want_headless:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0
            popen_kwargs["creationflags"] = 0x08000000
            popen_kwargs["startupinfo"] = si

        try:
            subprocess.Popen(cmd, **popen_kwargs)
        except Exception as exc:
            return {"ok": False, "error": f"启动专用浏览器失败: {exc}"}

        cdp_up = False
        for _ in range(18):
            time.sleep(0.35)
            try:
                self._cdp_http_json(cfg["cdpPort"], "/json/version", timeout=0.8)
                cdp_up = True
                break
            except Exception:
                continue

        if cdp_up and want_headless:
            # Give Gemini SPA a brief moment to hydrate the logged-in editor in headless mode
            for _ in range(10):
                time.sleep(0.5)
                h = self.get_health(force=True)
                if h.get("ready") or ("accounts.google.com" in str(h.get("tabUrl") or "").lower()):
                    break

        with self._lock:
            self._health_cache_ts = 0.0
        return {"ok": True, "alreadyRunning": False, "runningHeadless": want_headless, "health": self.get_health(force=True)}

    def list_models(self) -> dict[str, Any]:
        cfg = self.get_effective_config()
        try:
            target = self._find_gemini_target(cfg["cdpPort"])
            if not target or not target.get("webSocketDebuggerUrl"):
                return {
                    "ok": False,
                    "error": "专用 Gemini 浏览器未运行，显示默认预设模型列表",
                    "models": list(self._models_cache or FALLBACK_GEMINI_MODELS),
                    "thinkingLevels": list(self._thinking_cache or FALLBACK_GEMINI_THINKING_LEVELS),
                    "health": self.get_health(force=False),
                }
            with _CdpWebSocket(str(target["webSocketDebuggerUrl"]), timeout=6.0) as ws:
                res = ws.eval_js(_JS_LIST_MODELS, await_promise=True, timeout=6.0)
            if isinstance(res, dict) and res.get("ok"):
                ml = res.get("models") if isinstance(res.get("models"), list) else []
                tl = res.get("thinkingLevels") if isinstance(res.get("thinkingLevels"), list) else []
                with self._lock:
                    if ml:
                        self._models_cache = ml
                    if tl:
                        self._thinking_cache = tl
                    if res.get("currentModel"):
                        self._active_model_label = str(res["currentModel"])
                    if res.get("currentThinkingLevel"):
                        self._active_thinking_label = str(res["currentThinkingLevel"])
                    self._models_cache_ts = time.monotonic()
                    self._health_cache_ts = 0.0
                return {
                    "ok": True,
                    "currentModel": self._active_model_label,
                    "currentThinkingLevel": self._active_thinking_label,
                    "models": list(self._models_cache or FALLBACK_GEMINI_MODELS),
                    "thinkingLevels": list(self._thinking_cache or FALLBACK_GEMINI_THINKING_LEVELS),
                    "health": self.get_health(force=True),
                }
            return {
                "ok": False,
                "error": str((res or {}).get("error") or "未能读取 Gemini 网页端模型列表"),
                "health": self.get_health(force=True),
            }
        except Exception as exc:
            return {"ok": False, "error": f"读取 Gemini 模型列表失败: {exc}", "health": self.get_health(force=False)}

    def set_model(self, *, model: str = "", thinking_level: str = "") -> dict[str, Any]:
        want_model = str(model or "").strip()
        want_think = str(thinking_level or "").strip()
        updates: dict[str, Any] = {}
        if want_model:
            updates["model"] = want_model
        if want_think:
            updates["thinkingLevel"] = want_think
        if updates and hasattr(self.hub, "set_gemini_config"):
            self.hub.set_gemini_config(updates)

        cfg = self.get_effective_config()
        live_applied = False
        live_error = ""
        try:
            target = self._find_gemini_target(cfg["cdpPort"])
            if target and target.get("webSocketDebuggerUrl") and "gemini.google.com" in str(target.get("url") or "").lower():
                with self._send_lock:
                    with _CdpWebSocket(str(target["webSocketDebuggerUrl"]), timeout=8.0) as ws:
                        res = ws.eval_js(_build_js_set_model(want_model, want_think), await_promise=True, timeout=8.0)
                if isinstance(res, dict) and res.get("ok"):
                    live_applied = True
                    with self._lock:
                        if res.get("currentModel"):
                            self._active_model_label = str(res["currentModel"])
                        if res.get("currentThinkingLevel"):
                            self._active_thinking_label = str(res["currentThinkingLevel"])
                        self._models_cache_ts = 0.0
                else:
                    live_error = str((res or {}).get("error") or "页面切换模型失败")
        except Exception as exc:
            live_error = str(exc)

        with self._lock:
            self._health_cache_ts = 0.0
        health = self.get_health(force=True)
        return {
            "ok": live_applied or not live_error,
            "liveApplied": live_applied,
            "error": live_error if not live_applied else "",
            "model": self._active_model_label or cfg.get("model") or "",
            "thinkingLevel": self._active_thinking_label or cfg.get("thinkingLevel") or "",
            "health": health,
        }

    def new_chat(self, room_id: str = "") -> dict[str, Any]:
        cfg = self.get_effective_config()
        rid = str(room_id or "").strip()
        if rid:
            with self._lock:
                self._room_tool_perm_announced.pop(rid, None)
        if rid and hasattr(self.hub, "get_gemini_config") and hasattr(self.hub, "set_gemini_config"):
            try:
                stored = self.hub.get_gemini_config() or {}
                urls = dict(stored.get("roomChatUrls") or {}) if isinstance(stored.get("roomChatUrls"), dict) else {}
                seqs = dict(stored.get("roomLastContextSeq") or {}) if isinstance(stored.get("roomLastContextSeq"), dict) else {}
                changed = False
                if rid in urls:
                    urls.pop(rid, None)
                    changed = True
                if rid in seqs:
                    seqs.pop(rid, None)
                    changed = True
                if changed:
                    self.hub.set_gemini_config({"roomChatUrls": urls, "roomLastContextSeq": seqs})
            except Exception:
                pass
        try:
            target = self._find_gemini_target(cfg["cdpPort"])
            if not target or not target.get("webSocketDebuggerUrl"):
                return {"ok": False, "error": "专用 Gemini 浏览器未运行"}
            with _CdpWebSocket(str(target["webSocketDebuggerUrl"]), timeout=6.0) as ws:
                ws.call("Page.navigate", {"url": cfg["appUrl"]})
            with self._lock:
                self._health_cache_ts = 0.0
            return {"ok": True, "health": self.get_health(force=True)}
        except Exception as exc:
            return {"ok": False, "error": f"新建 Gemini 对话失败: {exc}"}

    # ── Room Context Sync & Multi-Channel Isolation ───────────────────────────

    def _get_room_chat_state(self) -> tuple[dict[str, str], dict[str, int]]:
        stored = self.hub.get_gemini_config() if hasattr(self.hub, "get_gemini_config") else {}
        if not isinstance(stored, dict):
            return {}, {}
        raw_urls = stored.get("roomChatUrls") if isinstance(stored.get("roomChatUrls"), dict) else {}
        raw_seqs = stored.get("roomLastContextSeq") if isinstance(stored.get("roomLastContextSeq"), dict) else {}
        urls = {str(k): str(v) for k, v in raw_urls.items() if str(k).strip() and str(v).strip()}
        seqs: dict[str, int] = {}
        for k, v in raw_seqs.items():
            try:
                seqs[str(k)] = int(v)
            except Exception:
                continue
        return urls, seqs

    def _save_room_chat_state(self, room_id: str, *, chat_url: str = "", last_seq: int | None = None) -> None:
        if not room_id or not hasattr(self.hub, "set_gemini_config"):
            return
        try:
            urls, seqs = self._get_room_chat_state()
            updates: dict[str, Any] = {}
            canon = _normalize_gemini_chat_url(chat_url)
            if canon and urls.get(room_id) != canon:
                urls[room_id] = canon
                updates["roomChatUrls"] = urls
            if last_seq is not None and last_seq > seqs.get(room_id, 0):
                seqs[room_id] = int(last_seq)
                updates["roomLastContextSeq"] = seqs
            if updates:
                self.hub.set_gemini_config(updates)
        except Exception:
            pass

    def _build_room_context_prompt(
        self,
        *,
        room_id: str,
        task_id: str,
        raw_prompt: str,
        is_fresh_session: bool,
        last_ctx_seq: int = 0,
        workspace_permission: str = DEFAULT_GEMINI_WORKSPACE_PERMISSION,
        attachments: list[str] | None = None,
    ) -> tuple[str, int, str]:
        """Build a channel-aware prompt for Gemini Web (full recent window on fresh chat, delta-only on resume)."""
        clean_prompt = str(raw_prompt or "").strip()
        if not room_id or not hasattr(self.hub, "read_messages"):
            return clean_prompt, last_ctx_seq, ""

        try:
            room = self.hub.get_room(room_id) if hasattr(self.hub, "get_room") else {}
        except Exception:
            room = {}
        room = room if isinstance(room, dict) else {}
        room_name = str(room.get("name") or room_id).strip()
        cwd = str(room.get("cwd") or "").strip()

        perm = _normalize_workspace_permission(workspace_permission)
        prev_announced = self._room_tool_perm_announced.get(room_id, "")
        need_tool_intro = bool(cwd and Path(cwd).is_dir() and perm != "chat_only" and (is_fresh_session or prev_announced != perm))
        tool_intro = _build_workspace_tool_instructions(cwd, perm) if need_tool_intro else ""
        if perm == "chat_only" and prev_announced and prev_announced != "chat_only":
            tool_intro = "【权限变更】当前已切回「纯聊天」模式，请勿再输出 `[[HUB_TOOL]]`，直接回答即可。"
            need_tool_intro = True

        try:
            msgs = self.hub.read_messages(room_id, after_seq=0, limit=60)
        except Exception:
            msgs = []
        if not isinstance(msgs, list):
            msgs = []

        max_seen_seq = max([int(last_ctx_seq or 0)] + [int(m.get("seq") or 0) for m in msgs if isinstance(m, dict)])
        raw_norm = " ".join(_strip_gemini_mention(clean_prompt).split())

        last_gemini_seq = 0
        if not is_fresh_session:
            for m in msgs:
                if str(m.get("sender") or "") == "gemini" and str(m.get("kind") or "") == "assistant":
                    last_gemini_seq = max(last_gemini_seq, int(m.get("seq") or 0))
            watermark = max(int(last_ctx_seq or 0), last_gemini_seq)
            rel_msgs = [m for m in msgs if int(m.get("seq") or 0) > watermark]
        else:
            rel_msgs = msgs

        dialogue: list[tuple[str, str]] = []
        for m in rel_msgs:
            if not isinstance(m, dict):
                continue
            kind = str(m.get("kind") or "")
            if kind not in ("user", "assistant", "plan"):
                continue
            if task_id and str(m.get("taskId") or "") == task_id and kind == "user":
                continue
            text = str(m.get("text") or "").strip()
            if not text:
                continue
            if kind == "user" and raw_norm and " ".join(_strip_gemini_mention(text).split()) == raw_norm:
                continue
            who = str(m.get("senderName") or m.get("sender") or kind)
            dialogue.append((who, text))

        if not is_fresh_session and not dialogue and not tool_intro:
            # Same Gemini Web chat already has full context and no new room messages or permission changes arrived
            return clean_prompt, max_seen_seq, cwd

        budget = 18_000 if is_fresh_session else 12_000
        used = 0
        lines: list[str] = []
        if is_fresh_session:
            lines.append("【多端协同台 · 当前频道背景】")
            lines.append(f"- 频道：「{room_name}」（room_id: `{room_id}`）")
            if cwd:
                lines.append(f"- 工作目录：`{cwd}`")
            lines.append("- 说明：下方是本频道近期其他成员（Antigravity / Claude / Codex / Dot / 用户）的对话记录。")
        if tool_intro:
            lines.append(tool_intro)
        if attachments:
            att_names = [Path(a).name for a in attachments if str(a).strip()]
            if att_names:
                lines.append(f"- 本轮已同步上传附件图片/文件：{', '.join(att_names)}")

        if dialogue:
            max_items = 10 if is_fresh_session else 6
            chosen = dialogue[-max_items:]
            n_chosen = len(chosen)
            formatted: list[str] = []
            for idx, (who, text) in enumerate(chosen):
                cap = 4000 if idx >= n_chosen - 3 else 1200
                formatted.append(f"  - [{who}] {_clip_ctx(text, cap)}")
            msg_cap = int(budget * 0.84)
            kept_rev: list[str] = []
            for ln in reversed(formatted):
                if kept_rev and used + len(ln) > msg_cap:
                    break
                kept_rev.append(ln)
                used += len(ln)
            block = list(reversed(kept_rev))
            if block:
                hdr = "- 本频道近期对话记录：" if is_fresh_session else "【本频道自你上次回复后的新增对话】"
                lines.append(hdr)
                lines.extend(block)

        if is_fresh_session and hasattr(self.hub, "list_recent_tasks") and used < int(budget * 0.90):
            try:
                tasks = self.hub.list_recent_tasks(room_id, limit=4)
            except Exception:
                tasks = []
            t_lines: list[str] = []
            for t in tasks:
                if not isinstance(t, dict):
                    continue
                tid = str(t.get("id") or "")
                if not tid or tid == task_id:
                    continue
                tgt = str(t.get("target") or "")
                st = str(t.get("status") or "")
                tp = _clip_ctx(str(t.get("prompt") or ""), 320)
                tr = _clip_ctx(str(t.get("resultText") or ""), 450)
                entry = f"  - [{tgt} · {st}] {tp}" + (f" | 结果：{tr}" if tr else "")
                if used + len(entry) > budget:
                    break
                t_lines.append(entry)
                used += len(entry)
                if len(t_lines) >= 2:
                    break
            if t_lines:
                lines.append("- 本频道近期任务动态：")
                lines.extend(t_lines)

        if not lines:
            return clean_prompt, max_seen_seq, cwd
        return "\n".join(lines) + "\n\n【本轮提问/指令】\n" + clean_prompt, max_seen_seq, cwd

    # ── Async Prompt Send & Stream Capture ────────────────────────────────────

    def send_prompt(
        self,
        *,
        room_id: str,
        prompt: str,
        task_id: str = "",
        sender: str = "panel",
        attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        cfg = self.get_effective_config()
        if not cfg["enabled"]:
            return {"ok": False, "error": "Gemini 网页直连已禁用，请在设置中开启。"}

        target = None
        try:
            target = self._find_gemini_target(cfg["cdpPort"])
        except Exception:
            target = None
        if (not target or not target.get("webSocketDebuggerUrl")) and cfg.get("headlessMode"):
            # Auto-wake silent headless background browser on demand
            self.launch_browser(headless=True, restart_if_mode_mismatch=False)
            try:
                target = self._find_gemini_target(cfg["cdpPort"])
            except Exception:
                target = None
        if not target or not target.get("webSocketDebuggerUrl"):
            err = "专用 Gemini 浏览器未运行，请先在「设置 → 云端与远程 → Gemini 网页端」点击「打开窗口」或开启「后台静默运行」。"
            if task_id and hasattr(self.hub, "fail_task"):
                try:
                    self.hub.fail_task(task_id, err)
                except Exception:
                    pass
            return {"ok": False, "error": err}

        tid = task_id or f"gem_{_now_ms()}"
        with self._lock:
            self._active[tid] = {
                "roomId": room_id,
                "taskId": tid,
                "startedAtMs": _now_ms(),
                "updatedAtMs": _now_ms(),
                "prompt": prompt[:200],
                "liveText": "正在将消息送入 Gemini 网页端…",
                "status": "running",
            }
            self._health_cache_ts = 0.0

        try:
            clean_attachments = [str(p) for p in (attachments or []) if str(p or "").strip()]
            worker = threading.Thread(
                target=self._run_turn_worker,
                kwargs={
                    "room_id": room_id,
                    "task_id": tid,
                    "prompt": prompt,
                    "ws_url": str(target["webSocketDebuggerUrl"]),
                    "sender": sender,
                    "attachments": clean_attachments,
                },
                name=f"gemini-web-{tid[:8]}",
                daemon=True,
            )
            worker.start()
        except Exception as exc:
            with self._lock:
                self._active.pop(tid, None)
                self._health_cache_ts = 0.0
            if task_id:
                self.hub.fail_task(task_id, str(exc))
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "taskId": tid, "sender": sender}

    def _run_turn_worker(
        self,
        *,
        room_id: str,
        task_id: str,
        prompt: str,
        ws_url: str,
        sender: str = "panel",
        attachments: list[str] | None = None,
    ) -> None:
        with self._send_lock:
            try:
                reply = self._execute_cdp_turn(
                    room_id=room_id,
                    ws_url=ws_url,
                    prompt=prompt,
                    task_id=task_id,
                    attachments=attachments or [],
                )
                if reply:
                    self.hub.add_message(
                        room_id,
                        "gemini",
                        "Gemini",
                        "assistant",
                        "Gemini · 网页",
                        reply,
                        meta="gemini_web",
                        task_id=task_id,
                    )
                    if hasattr(self.hub, "complete_task"):
                        try:
                            self.hub.complete_task(task_id, reply)
                        except Exception:
                            pass
                    if hasattr(self.hub, "enqueue_wake_event"):
                        try:
                            enqueued: set[str] = set()
                            room_obj = self.hub.get_room(room_id) if hasattr(self.hub, "get_room") else None
                            wake_cmd = "antigravity"
                            if isinstance(room_obj, dict):
                                from hub_store import room_roles as _room_roles
                                wake_cmd = _room_roles(room_obj)[0] or "antigravity"
                            if sender in ("antigravity", "antigravity_director", "claude", "codex"):
                                tgt_wake = wake_cmd
                                ev = self.hub.enqueue_wake_event(
                                    room_id,
                                    "gemini",
                                    tgt_wake,
                                    reason="task_completed",
                                    summary_text=f"Gemini 已完成你派发的任务（`{task_id}`）：\n\n{reply[:3600]}",
                                    task_id=task_id,
                                    dedup_key=f"gemini_done:{task_id}:{tgt_wake}",
                                    allow_cross_round=True,
                                )
                                if ev:
                                    enqueued.add(tgt_wake)
                            for tgt in extract_mentions(reply, exclude_sender="gemini"):
                                if tgt in enqueued:
                                    continue
                                ev = self.hub.enqueue_wake_event(
                                    room_id,
                                    "gemini",
                                    tgt,
                                    reason="explicit_mention",
                                    summary_text=f"Gemini 在回复（`{task_id}`）中 @ 了你：\n\n{reply[:3600]}",
                                    task_id=task_id,
                                    dedup_key=f"gemini_mention:{task_id}:{tgt}",
                                    allow_cross_round=True,
                                )
                                if ev:
                                    enqueued.add(tgt)
                        except Exception:
                            pass
                else:
                    err = "Gemini 网页端未返回有效正文，请检查专用浏览器是否仍处于登录状态。"
                    self.hub.add_message(
                        room_id,
                        "gemini",
                        "Gemini",
                        "error",
                        "Gemini 网页端异常",
                        err,
                        meta="gemini_web_error",
                        task_id=task_id,
                    )
                    if hasattr(self.hub, "fail_task"):
                        try:
                            self.hub.fail_task(task_id, err)
                        except Exception:
                            pass
            except Exception as exc:
                err = f"Gemini 网页端调用失败: {exc}"
                try:
                    self.hub.add_message(
                        room_id,
                        "gemini",
                        "Gemini",
                        "error",
                        "Gemini 网页端异常",
                        err,
                        meta="gemini_web_error",
                        task_id=task_id,
                    )
                except Exception:
                    pass
                if hasattr(self.hub, "fail_task"):
                    try:
                        self.hub.fail_task(task_id, err)
                    except Exception:
                        pass
            finally:
                with self._lock:
                    self._active.pop(task_id, None)
                    self._health_cache_ts = 0.0

    def _wait_for_editor(self, ws: _CdpWebSocket, timeout_sec: float = 12.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_sec
        last_probe: dict[str, Any] = {}
        while time.monotonic() < deadline:
            time.sleep(0.45)
            p = ws.eval_js(_JS_PROBE_STATE, await_promise=False, timeout=5.0)
            if isinstance(p, dict):
                last_probe = p
                if p.get("hasEditor"):
                    # Brief hydration settle so Quill/Angular finishes binding paste & Send listeners
                    time.sleep(0.6)
                    return p
        return last_probe

    def _submit_and_wait_cdp(
        self,
        ws: _CdpWebSocket,
        *,
        room_id: str,
        task_id: str,
        prompt_text: str,
        max_seen_seq: int,
        last_ctx_seq: int,
        attachments: list[str] | None = None,
        timeout_sec: float = 900.0,
        status_prefix: str = "",
    ) -> str:
        """Upload optional local files/images, inject prompt, submit, and poll until Gemini finishes responding."""
        if attachments:
            with self._lock:
                if task_id in self._active:
                    names = ", ".join(Path(a).name for a in attachments[:3])
                    self._active[task_id]["liveText"] = f"{status_prefix}正在通过 CDP 上传附件：{names}…"
                    self._active[task_id]["updatedAtMs"] = _now_ms()
            _uploaded, _up_errs = _upload_files_via_cdp(ws, attachments)
            if _up_errs and not _uploaded:
                prompt_text = prompt_text + "\n\n（注：本轮附件上传遇到异常：" + "; ".join(_up_errs) + "）"

        send_res = ws.eval_js(_build_js_send_prompt(prompt_text), await_promise=True, timeout=20.0)
        if not isinstance(send_res, dict) or not send_res.get("ok"):
            raise RuntimeError(str((send_res or {}).get("error") or "无法向 Gemini 页面注入消息"))
        if not send_res.get("submitted"):
            # Fallback to trusted CDP mouse click on the Send button center (or real CDP Enter key)
            center = send_res.get("sendBtnCenter")
            if isinstance(center, list) and len(center) == 2:
                cx, cy = float(center[0]), float(center[1])
                ws.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": cx, "y": cy, "button": "left", "clickCount": 1}, timeout=5.0)
                ws.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": cx, "y": cy, "button": "left", "clickCount": 1}, timeout=5.0)
            else:
                ws.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13}, timeout=5.0)
                ws.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13}, timeout=5.0)
            time.sleep(0.8)
            post_check = ws.eval_js(
                "(() => { const ed = document.querySelector('rich-textarea div.ql-editor, div.ql-editor, textarea'); const len = ed ? String(ed.innerText || ed.value || '').trim().length : 0; const q = document.querySelectorAll('user-query').length; const g = Boolean(document.querySelector('button[aria-label*=\"Stop\" i], button[aria-label*=\"停止\"]')); return { len, q, g }; })()",
                await_promise=False,
                timeout=5.0,
            )
            prev_q = int(send_res.get("prevQueries") or 0)
            if isinstance(post_check, dict) and post_check.get("len", 0) >= 20 and post_check.get("q", 0) <= prev_q and not post_check.get("g"):
                raise RuntimeError("消息已填入 Gemini 输入框，但未能触发发送按钮（请检查专用浏览器是否弹出提示框或失去焦点）")
        prev_count = int(send_res.get("prevCount") or 0)
        prev_last = str(send_res.get("prevLastText") or "")

        started_wait = time.monotonic()
        deadline = started_wait + max(180.0, float(timeout_sec or 900.0))
        last_text = ""
        last_thought = ""
        last_activity = started_wait
        stable_ticks = 0
        saw_new = False
        recorded_url = False
        was_generating = False

        def _capture_room_state() -> None:
            nonlocal recorded_url
            try:
                p_now = ws.eval_js("String(location.href || '')", await_promise=False, timeout=3.0)
                canon = _normalize_gemini_chat_url(str(p_now or ""))
                if canon:
                    self._save_room_chat_state(room_id, chat_url=canon, last_seq=max_seen_seq)
                    recorded_url = True
                elif max_seen_seq > last_ctx_seq:
                    self._save_room_chat_state(room_id, last_seq=max_seen_seq)
            except Exception:
                pass

        poll_iter = 0
        while time.monotonic() < deadline:
            time.sleep(0.8)
            poll_iter += 1
            if poll_iter % 5 == 0:
                try:
                    ws.eval_js(_JS_DISMISS_BENIGN_DIALOG, await_promise=False, timeout=2.5)
                except Exception:
                    pass
            snap = ws.eval_js(_JS_READ_LATEST_RESPONSE, await_promise=False, timeout=10.0)
            if not isinstance(snap, dict):
                continue
            cur_count = int(snap.get("count") or 0)
            cur_text = str(snap.get("text") or "").strip()
            cur_thought = str(snap.get("thoughtText") or "").strip()
            generating = bool(snap.get("generating"))
            if generating:
                was_generating = True

            if cur_count > prev_count or (cur_text and cur_text != prev_last) or generating:
                saw_new = True
                if not recorded_url:
                    _capture_room_state()

            if saw_new and cur_text:
                if cur_text != last_text:
                    last_text = cur_text
                    last_activity = time.monotonic()
                    stable_ticks = 0
                    with self._lock:
                        if task_id in self._active:
                            disp = cur_text[-1800:]
                            self._active[task_id]["liveText"] = f"{status_prefix}{disp}" if status_prefix else disp
                            self._active[task_id]["updatedAtMs"] = _now_ms()
                elif not generating:
                    stable_ticks += 1
                    if stable_ticks >= 2:
                        _capture_room_state()
                        return cur_text
            elif saw_new and generating and cur_thought:
                # Stream live deep-thinking status while Neon/Carbon High is still reasoning
                if cur_thought != last_thought:
                    last_thought = cur_thought
                    last_activity = time.monotonic()
                elapsed_s = int(time.monotonic() - started_wait)
                stalled_s = time.monotonic() - last_activity
                with self._lock:
                    if task_id in self._active:
                        self._active[task_id]["liveText"] = f"{status_prefix}深度思考中（{elapsed_s}s）：{cur_thought}"
                        self._active[task_id]["updatedAtMs"] = _now_ms()
                if stalled_s > 240.0:
                    try:
                        ws.eval_js(
                            "(() => { const b = document.querySelector('button[aria-label*=\"Stop\" i], button[aria-label*=\"停止\"]'); if (b) b.click(); })()",
                            await_promise=False,
                            timeout=3.0,
                        )
                    except Exception:
                        pass
                    raise TimeoutError(
                        f"Gemini 网页端在「{cur_thought}」阶段停滞超过 4 分钟且未输出正文，已自动终止本次等待。"
                        "建议在设置中将思考等级切为「中 / 低」或点「新对话」重试。"
                    )
            elif saw_new and not generating and last_text:
                stable_ticks += 1
                if stable_ticks >= 2:
                    _capture_room_state()
                    return last_text
            elif not generating and (time.monotonic() - last_activity) > 45.0:
                break
            elif generating and not cur_text and (time.monotonic() - last_activity) > 240.0:
                raise TimeoutError(
                    "Gemini 网页端超过 4 分钟未产生新思考进展或正文，可能已在后台卡死。建议将思考等级切为「中 / 低」或点「新对话」重试。"
                )

        if last_text:
            _capture_room_state()
            return last_text
        if was_generating:
            mins = int((time.monotonic() - started_wait) // 60)
            raise TimeoutError(
                f"Gemini 网页端深度思考已超过 {max(1, mins)} 分钟仍未输出正文"
                f"{f'（最后阶段：{last_thought}）' if last_thought else ''}。"
                "若当前为「高（超级详尽）」思考等级，可在设置中切为「中 / 低」或点「打开窗口」查看/点「立即回答」。"
            )
        return last_text

    def _execute_cdp_turn(
        self,
        *,
        room_id: str,
        ws_url: str,
        prompt: str,
        task_id: str,
        attachments: list[str] | None = None,
        timeout_sec: float = 900.0,
    ) -> str:
        cfg = self.get_effective_config()
        workspace_perm = _normalize_workspace_permission(cfg.get("workspacePermission"))
        room_urls, room_seqs = self._get_room_chat_state()
        saved_url = _normalize_gemini_chat_url(room_urls.get(room_id, ""))
        other_room_urls = {
            _normalize_gemini_chat_url(u)
            for rid, u in room_urls.items()
            if rid != room_id and _normalize_gemini_chat_url(u)
        }
        last_ctx_seq = int(room_seqs.get(room_id, 0) or 0)

        with _CdpWebSocket(ws_url, timeout=15.0) as ws:
            # 0) Dismiss benign Gemini "Take a break / 休息一下" modal if currently covering the chat
            try:
                ws.eval_js(_JS_DISMISS_BENIGN_DIALOG, await_promise=False, timeout=3.0)
            except Exception:
                pass

            # 1) Ensure tab is on THIS room's dedicated Gemini chat (never mixing channels!)
            probe = ws.eval_js(_JS_PROBE_STATE, await_promise=False, timeout=5.0)
            if not isinstance(probe, dict):
                probe = {}
            cur_conv_url = _normalize_gemini_chat_url(str(probe.get("url") or ""))
            cur_resp_count = int(probe.get("responseCount") or 0)

            if not probe.get("hasEditor") and not probe.get("onAccounts"):
                nav_url = saved_url or cfg["appUrl"]
                ws.call("Page.navigate", {"url": nav_url}, timeout=8.0)
                probe = self._wait_for_editor(ws, timeout_sec=12.0)
                cur_conv_url = _normalize_gemini_chat_url(str(probe.get("url") or ""))
                cur_resp_count = int(probe.get("responseCount") or 0)
            elif saved_url and cur_conv_url != saved_url:
                ws.call("Page.navigate", {"url": saved_url}, timeout=8.0)
                probe = self._wait_for_editor(ws, timeout_sec=12.0)
                cur_conv_url = _normalize_gemini_chat_url(str(probe.get("url") or ""))
                cur_resp_count = int(probe.get("responseCount") or 0)
            elif not saved_url and (cur_conv_url in other_room_urls or (cur_resp_count > 0 and last_ctx_seq == 0)):
                # Start a clean Gemini Web chat for this room so it never inherits another channel's thread
                ws.call("Page.navigate", {"url": cfg["appUrl"]}, timeout=8.0)
                probe = self._wait_for_editor(ws, timeout_sec=12.0)
                cur_conv_url = _normalize_gemini_chat_url(str(probe.get("url") or ""))
                cur_resp_count = int(probe.get("responseCount") or 0)

            # Recover automatically if the current/saved chat ended in an aborted empty response (0-char tail)
            if cur_resp_count > 0 and not probe.get("generating"):
                try:
                    tail_snap = ws.eval_js(_JS_READ_LATEST_RESPONSE, await_promise=False, timeout=4.0)
                    if isinstance(tail_snap, dict) and not str(tail_snap.get("text") or "").strip():
                        ws.call("Page.navigate", {"url": cfg["appUrl"]}, timeout=8.0)
                        probe = self._wait_for_editor(ws, timeout_sec=12.0)
                        cur_conv_url = _normalize_gemini_chat_url(str(probe.get("url") or ""))
                        cur_resp_count = int(probe.get("responseCount") or 0)
                        saved_url = ""
                except Exception:
                    pass

            try:
                ws.eval_js(_JS_DISMISS_BENIGN_DIALOG, await_promise=False, timeout=3.0)
            except Exception:
                pass

            is_fresh_session = (cur_resp_count == 0) or (not saved_url and last_ctx_seq == 0)
            if is_fresh_session:
                with self._lock:
                    self._room_tool_perm_announced.pop(room_id, None)

            # 2) Sync preferred model / thinking level on Gemini Web page if configured and drifted
            pref_model = str(cfg.get("model") or "").strip()
            pref_think = str(cfg.get("thinkingLevel") or "").strip()
            cur_btn = str((probe or {}).get("currentModel") or "").strip().lower()
            need_model = bool(pref_model and pref_model.lower() not in cur_btn and cur_btn not in pref_model.lower())
            need_think = bool(pref_think and pref_think != self._active_thinking_label)
            if need_model or need_think:
                try:
                    m_res = ws.eval_js(
                        _build_js_set_model(pref_model if need_model else "", pref_think if need_think else ""),
                        await_promise=True,
                        timeout=8.0,
                    )
                    if isinstance(m_res, dict) and m_res.get("ok"):
                        if m_res.get("currentModel"):
                            self._active_model_label = str(m_res["currentModel"])
                        if m_res.get("currentThinkingLevel"):
                            self._active_thinking_label = str(m_res["currentThinkingLevel"])
                except Exception:
                    pass

            # 3) Build channel-aware prompt (+ workspace tool protocol when enabled)
            full_prompt, max_seen_seq, room_cwd = self._build_room_context_prompt(
                room_id=room_id,
                task_id=task_id,
                raw_prompt=prompt,
                is_fresh_session=is_fresh_session,
                last_ctx_seq=last_ctx_seq,
                workspace_permission=workspace_perm,
                attachments=attachments or [],
            )
            if room_cwd and Path(room_cwd).is_dir():
                with self._lock:
                    self._room_tool_perm_announced[room_id] = workspace_perm

            reply = self._submit_and_wait_cdp(
                ws,
                room_id=room_id,
                task_id=task_id,
                prompt_text=full_prompt,
                max_seen_seq=max_seen_seq,
                last_ctx_seq=last_ctx_seq,
                attachments=attachments or [],
                timeout_sec=timeout_sec,
            )

            # 4) Agentic local workspace tool loop (read/search/view_image + write/edit when read_write)
            if workspace_perm == "chat_only" or not room_cwd or not Path(room_cwd).is_dir() or not reply:
                return reply

            runner = _GeminiWorkspaceTools(Path(room_cwd), workspace_perm)
            audit_items: list[str] = []
            round_idx = 0

            while round_idx < MAX_GEMINI_TOOL_ROUNDS:
                calls = _parse_gemini_tool_calls(reply)
                if not calls:
                    break
                round_idx += 1
                summary_preview = ", ".join(
                    f"{c.get('tool')}({str(c.get('path') or c.get('query') or '')[:32]})" for c in calls
                )
                with self._lock:
                    if task_id in self._active:
                        self._active[task_id]["liveText"] = f"🛠️ 正在执行本地工具（第 {round_idx}/{MAX_GEMINI_TOOL_ROUNDS} 轮）：{summary_preview}…"
                        self._active[task_id]["updatedAtMs"] = _now_ms()

                result_blocks: list[str] = []
                next_images: list[str] = []
                for idx_c, call in enumerate(calls, 1):
                    res = runner.execute(call)
                    if res.get("ok"):
                        audit_items.append(str(res.get("audit") or call.get("tool") or "tool"))
                        if res.get("imagePath"):
                            next_images.append(str(res["imagePath"]))
                        result_blocks.append(f"[{idx_c}] ✅ {res.get('output') or 'ok'}")
                    else:
                        err_msg = str(res.get("error") or "执行失败")
                        audit_items.append(f"{call.get('tool') or 'tool'}[拒绝/失败]")
                        result_blocks.append(f"[{idx_c}] ❌ `{call.get('tool')}` 失败：{err_msg}")

                followup_lines = [
                    f"【本地工作区工具返回 · 第 {round_idx}/{MAX_GEMINI_TOOL_ROUNDS} 轮】",
                    *result_blocks,
                ]
                if round_idx >= MAX_GEMINI_TOOL_ROUNDS:
                    followup_lines.append(
                        "\n（已达到本轮最大工具调用次数，请勿再输出 `[[HUB_TOOL]]`，请立即基于已获取的真实文件/图片内容给出最终中文答复。）"
                    )
                else:
                    followup_lines.append(
                        "\n请基于以上真实结果继续：如需继续查看或修改其他文件可再输出 `[[HUB_TOOL]]`，否则请直接输出最终答复。"
                    )
                followup_prompt = "\n\n".join(followup_lines)
                reply = self._submit_and_wait_cdp(
                    ws,
                    room_id=room_id,
                    task_id=task_id,
                    prompt_text=followup_prompt,
                    max_seen_seq=max_seen_seq,
                    last_ctx_seq=last_ctx_seq,
                    attachments=next_images,
                    timeout_sec=timeout_sec,
                    status_prefix=f"🛠️ 第 {round_idx} 轮工具已完成 · ",
                )
                if not reply:
                    break

            final_clean = _strip_hub_tool_blocks(reply) or reply
            if audit_items:
                shown = " · ".join(f"`{a}`" for a in audit_items[:10])
                more = f" 等共 {len(audit_items)} 次" if len(audit_items) > 10 else f"（共 {len(audit_items)} 次）"
                banner = f"> 🛠️ **本地工作区工具**{more}：{shown}\n\n"
                return banner + final_clean
            return final_clean
