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
    ) -> tuple[str, int]:
        """Build a channel-aware prompt for Gemini Web (full recent window on fresh chat, delta-only on resume)."""
        clean_prompt = str(raw_prompt or "").strip()
        if not room_id or not hasattr(self.hub, "read_messages"):
            return clean_prompt, last_ctx_seq

        try:
            room = self.hub.get_room(room_id) if hasattr(self.hub, "get_room") else {}
        except Exception:
            room = {}
        room = room if isinstance(room, dict) else {}
        room_name = str(room.get("name") or room_id).strip()
        cwd = str(room.get("cwd") or "").strip()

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

        if not is_fresh_session and not dialogue:
            # Same Gemini Web chat already has full context and no new room messages arrived since last turn
            return clean_prompt, max_seen_seq

        budget = 18_000 if is_fresh_session else 12_000
        used = 0
        lines: list[str] = []
        if is_fresh_session:
            lines.append("【多端协同台 · 当前频道背景】")
            lines.append(f"- 频道：「{room_name}」（room_id: `{room_id}`）")
            if cwd:
                lines.append(f"- 工作目录：`{cwd}`")
            lines.append("- 说明：下方是本频道近期其他成员（Antigravity / Claude / Codex / Dot / 用户）的对话记录；若已关联 Codex App Bridge Remote Hub MCP，也可按需直接查询更早记录或工作区文件。")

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
            return clean_prompt, max_seen_seq
        return "\n".join(lines) + "\n\n【本轮提问/指令】\n" + clean_prompt, max_seen_seq

    # ── Async Prompt Send & Stream Capture ────────────────────────────────────

    def send_prompt(
        self,
        *,
        room_id: str,
        prompt: str,
        task_id: str = "",
        sender: str = "panel",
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

        worker = threading.Thread(
            target=self._run_turn_worker,
            kwargs={
                "room_id": room_id,
                "task_id": tid,
                "prompt": prompt,
                "ws_url": str(target["webSocketDebuggerUrl"]),
                "sender": sender,
            },
            name=f"gemini-web-{tid[:8]}",
            daemon=True,
        )
        worker.start()
        return {"ok": True, "taskId": tid, "sender": sender}

    def _run_turn_worker(self, *, room_id: str, task_id: str, prompt: str, ws_url: str, sender: str = "panel") -> None:
        with self._send_lock:
            try:
                reply = self._execute_cdp_turn(room_id=room_id, ws_url=ws_url, prompt=prompt, task_id=task_id)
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
                            if sender in ("antigravity", "antigravity_director"):
                                ev = self.hub.enqueue_wake_event(
                                    room_id,
                                    "gemini",
                                    "antigravity",
                                    reason="task_completed",
                                    summary_text=f"Gemini 已完成你派发的任务（`{task_id}`）：\n\n{reply[:3600]}",
                                    task_id=task_id,
                                    dedup_key=f"gemini_done:{task_id}:antigravity",
                                )
                                if ev:
                                    enqueued.add("antigravity")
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

    def _execute_cdp_turn(self, *, room_id: str, ws_url: str, prompt: str, task_id: str, timeout_sec: float = 900.0) -> str:
        cfg = self.get_effective_config()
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

            # 3) Build channel-aware prompt (full recent history on fresh chat, delta-only on resume)
            full_prompt, max_seen_seq = self._build_room_context_prompt(
                room_id=room_id,
                task_id=task_id,
                raw_prompt=prompt,
                is_fresh_session=is_fresh_session,
                last_ctx_seq=last_ctx_seq,
            )

            send_res = ws.eval_js(_build_js_send_prompt(full_prompt), await_promise=True, timeout=20.0)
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
                                self._active[task_id]["liveText"] = cur_text[-1800:]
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
                            self._active[task_id]["liveText"] = f"深度思考中（{elapsed_s}s）：{cur_thought}"
                            self._active[task_id]["updatedAtMs"] = _now_ms()
                    if stalled_s > 240.0:
                        # Thought header completely frozen for >4 min with zero output -> abort cleanly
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
                    # Stopped generating for >45s with zero text -> fail fast instead of hanging 15m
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
