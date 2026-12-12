#!/usr/bin/env python3
"""Unified Remote Hub MCP Server (OAuth 2.1 + PKCE + DCR + 6-digit Pairing + 4-Tier Permissions).

Inspired by huuufu/deskuse:
- Zero external dependencies (pure Python stdlib + SQLite WAL).
- RFC 9728 / RFC 8414 OAuth 2.1 discovery + RFC 7591 Dynamic Client Registration (DCR).
- PKCE S256 + 6-digit one-time pairing code (10 min TTL, 5-strike auto-rotation).
- 60-second Refresh Token idempotent grace window (concurrent refreshes never fail with invalid_grant).
- Streamable HTTP `/mcp` compatible with Gemini Web/App, Claude.ai, and ChatGPT.
- Real-time 4-tier permission enforcement (`collab_only` -> `collab_readonly` -> `collab_workspace`
  -> `full_computer_use`), high-risk approval card flow, 1-click emergency stop, and optional
  transparent stdio proxy to native Rust `deskuse.exe`.
"""

from __future__ import annotations

import argparse
import base64
from contextlib import closing
import ctypes
import hashlib
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid

from hub_store import DEFAULT_CWD, DEFAULT_DB_PATH, HubStore, swarm_capacity

DEFAULT_REMOTE_PORT = 8766
DEFAULT_PUBLIC_URL = ""
_REMOTE_DATA = Path(os.environ["COLLAB_DESKTOP_HOME"]) / "remote" if os.environ.get("COLLAB_DESKTOP_HOME") else Path.home() / ".dots-bridge"
DEFAULT_LOCAL_CONFIG_PATH = _REMOTE_DATA / "remote_hub_config.json"
DEFAULT_OAUTH_DB_PATH = _REMOTE_DATA / "data" / "remote_hub_oauth.sqlite3"
DEFAULT_TRACE_LOG_PATH = _REMOTE_DATA / "logs" / "remote_hub_mcp.log"
_TRACE_LOCK = threading.Lock()

PERMISSION_LEVELS = (
    "collab_only",
    "collab_readonly",
    "collab_workspace",
    "full_computer_use",
)
PERMISSION_RANK = {name: idx for idx, name in enumerate(PERMISSION_LEVELS)}

PAIRING_TTL_MS = 10 * 60 * 1000       # 10 minutes
PAIRING_MAX_FAILS = 5
PAIRING_LOCKOUT_MS = 30 * 1000        # 30s lockout on 5 bad attempts
AUTH_CODE_TTL_MS = 5 * 60 * 1000      # 5 minutes
ACCESS_TOKEN_TTL_SEC = 3600           # 1 hour
REFRESH_GRACE_MS = 60 * 1000          # 60s idempotent refresh grace window
APPROVAL_WAIT_TIMEOUT_SEC = 60.0

HIGH_RISK_SHELL_RE = re.compile(
    r"\b(rm|del|erase|rmdir|rd|remove-item|format|diskpart|shutdown|restart-computer|"
    r"reg\s+(add|delete)|sc\s+(delete|stop|config)|net\s+user|taskkill|stop-process|"
    r"git\s+(push|reset\s+--hard|clean\s+-f)|curl\b|invoke-webrequest|iwr\b|irm\b|"
    r"set-content|out-file|chmod|chown|icacls|mklink)\b|[>|&;]",
    re.IGNORECASE,
)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _sha256_hex(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _pkce_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _gen_pairing_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def _hidden_popen_kwargs() -> dict[str, Any]:
    if os.name != "nt":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    return {
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        "startupinfo": si,
    }


# ── Shared SQLite Store for OAuth, Pairing, Approvals & Audit ─────────────────


class RemoteOAuthStore:
    """Thread-safe, multi-process-safe SQLite WAL store for OAuth 2.1 & remote approvals."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_OAUTH_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_schema(self) -> None:
        with closing(self._connect()) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS oauth_clients (
                    client_id TEXT PRIMARY KEY,
                    client_secret_hash TEXT NOT NULL DEFAULT '',
                    client_name TEXT NOT NULL DEFAULT 'Remote MCP Client',
                    redirect_uris_json TEXT NOT NULL DEFAULT '[]',
                    created_at_ms INTEGER NOT NULL,
                    last_used_at_ms INTEGER NOT NULL DEFAULT 0,
                    revoked INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS oauth_codes (
                    code TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    redirect_uri TEXT NOT NULL,
                    code_challenge TEXT NOT NULL,
                    code_challenge_method TEXT NOT NULL DEFAULT 'S256',
                    scope TEXT NOT NULL DEFAULT 'hub:all',
                    resource TEXT NOT NULL DEFAULT '',
                    expires_at_ms INTEGER NOT NULL,
                    used INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS oauth_tokens (
                    token_id TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    access_token_hash TEXT NOT NULL,
                    refresh_token_hash TEXT NOT NULL,
                    prev_refresh_token_hash TEXT NOT NULL DEFAULT '',
                    prev_refresh_grace_until_ms INTEGER NOT NULL DEFAULT 0,
                    grace_access_token TEXT NOT NULL DEFAULT '',
                    grace_refresh_token TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT 'hub:all',
                    resource TEXT NOT NULL DEFAULT '',
                    expires_at_ms INTEGER NOT NULL,
                    created_at_ms INTEGER NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_oauth_tokens_access ON oauth_tokens(access_token_hash);
                CREATE INDEX IF NOT EXISTS idx_oauth_tokens_refresh ON oauth_tokens(refresh_token_hash);
                CREATE INDEX IF NOT EXISTS idx_oauth_tokens_prev_refresh ON oauth_tokens(prev_refresh_token_hash);

                CREATE TABLE IF NOT EXISTS pairing_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    code TEXT NOT NULL,
                    expires_at_ms INTEGER NOT NULL,
                    failed_attempts INTEGER NOT NULL DEFAULT 0,
                    locked_until_ms INTEGER NOT NULL DEFAULT 0,
                    rotated_at_ms INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS remote_approvals (
                    approval_id TEXT PRIMARY KEY,
                    room_id TEXT NOT NULL DEFAULT 'default',
                    client_id TEXT NOT NULL DEFAULT '',
                    client_name TEXT NOT NULL DEFAULT 'Remote Client',
                    tool_name TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    args_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at_ms INTEGER NOT NULL,
                    resolved_at_ms INTEGER NOT NULL DEFAULT 0,
                    decision_note TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_remote_approvals_status ON remote_approvals(status, created_at_ms);

                CREATE TABLE IF NOT EXISTS remote_audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts_ms INTEGER NOT NULL,
                    client_id TEXT NOT NULL DEFAULT '',
                    client_name TEXT NOT NULL DEFAULT '',
                    tool_name TEXT NOT NULL,
                    permission_level TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT ''
                );
                """
            )
            conn.commit()
        self.get_pairing_state()

    # ── 6-Digit Pairing Code ──────────────────────────────────────────────────

    def get_pairing_state(self, *, force_rotate: bool = False) -> dict[str, Any]:
        now = _now_ms()
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM pairing_state WHERE id = 1").fetchone()
            need_new = (
                force_rotate
                or row is None
                or not str(row["code"] or "").strip()
                or int(row["expires_at_ms"] or 0) <= now
            )
            if need_new:
                code = _gen_pairing_code()
                exp = now + PAIRING_TTL_MS
                conn.execute(
                    """
                    INSERT INTO pairing_state (id, code, expires_at_ms, failed_attempts, locked_until_ms, rotated_at_ms)
                    VALUES (1, ?, ?, 0, 0, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        code = excluded.code,
                        expires_at_ms = excluded.expires_at_ms,
                        failed_attempts = 0,
                        locked_until_ms = 0,
                        rotated_at_ms = excluded.rotated_at_ms
                    """,
                    (code, exp, now),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM pairing_state WHERE id = 1").fetchone()
            exp_ms = int(row["expires_at_ms"] or 0)
            locked_until = int(row["locked_until_ms"] or 0)
            return {
                "code": str(row["code"]),
                "expiresAtMs": exp_ms,
                "expiresInSec": max(0, int((exp_ms - now) / 1000)),
                "failedAttempts": int(row["failed_attempts"] or 0),
                "lockedUntilMs": locked_until,
                "lockedSec": max(0, int((locked_until - now) / 1000)) if locked_until > now else 0,
                "rotatedAtMs": int(row["rotated_at_ms"] or 0),
            }

    def verify_pairing_code(self, submitted_code: str) -> tuple[bool, str]:
        now = _now_ms()
        cleaned = re.sub(r"\s+", "", str(submitted_code or ""))
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM pairing_state WHERE id = 1").fetchone()
            if row is None or int(row["expires_at_ms"] or 0) <= now:
                code = _gen_pairing_code()
                conn.execute(
                    """
                    INSERT INTO pairing_state (id, code, expires_at_ms, failed_attempts, locked_until_ms, rotated_at_ms)
                    VALUES (1, ?, ?, 0, 0, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        code = excluded.code,
                        expires_at_ms = excluded.expires_at_ms,
                        failed_attempts = 0,
                        locked_until_ms = 0,
                        rotated_at_ms = excluded.rotated_at_ms
                    """,
                    (code, now + PAIRING_TTL_MS, now),
                )
                conn.commit()
                return False, "配对码已过期并已自动刷新，请在协同台查看新配对码。"

            locked_until = int(row["locked_until_ms"] or 0)
            if locked_until > now:
                rem = max(1, int((locked_until - now) / 1000))
                return False, f"错误次数过多，请等待 {rem} 秒后使用新配对码重试。"

            expected = str(row["code"] or "")
            if cleaned and secrets.compare_digest(cleaned, expected):
                # Rotate immediately after successful single-use authorization
                next_code = _gen_pairing_code()
                conn.execute(
                    """
                    UPDATE pairing_state
                    SET code = ?, expires_at_ms = ?, failed_attempts = 0, locked_until_ms = 0, rotated_at_ms = ?
                    WHERE id = 1
                    """,
                    (next_code, now + PAIRING_TTL_MS, now),
                )
                conn.commit()
                return True, ""

            fails = int(row["failed_attempts"] or 0) + 1
            if fails >= PAIRING_MAX_FAILS:
                next_code = _gen_pairing_code()
                conn.execute(
                    """
                    UPDATE pairing_state
                    SET code = ?, expires_at_ms = ?, failed_attempts = 0, locked_until_ms = ?, rotated_at_ms = ?
                    WHERE id = 1
                    """,
                    (next_code, now + PAIRING_TTL_MS, now + PAIRING_LOCKOUT_MS, now),
                )
                conn.commit()
                return False, "连续 5 次配对码错误，已自动轮换新配对码并冷却 30 秒。"

            conn.execute("UPDATE pairing_state SET failed_attempts = ? WHERE id = 1", (fails,))
            conn.commit()
            return False, f"配对码错误（剩余 {PAIRING_MAX_FAILS - fails} 次机会）。"

    # ── OAuth 2.1 Clients (RFC 7591 DCR) ──────────────────────────────────────

    def register_client(
        self,
        *,
        client_name: str,
        redirect_uris: list[str],
        token_endpoint_auth_method: str = "none",
    ) -> dict[str, Any]:
        now = _now_ms()
        client_id = f"hubc_{secrets.token_urlsafe(18)}"
        client_secret = ""
        secret_hash = ""
        if token_endpoint_auth_method in ("client_secret_post", "client_secret_basic"):
            client_secret = f"hubs_{secrets.token_urlsafe(28)}"
            secret_hash = _sha256_hex(client_secret)
        clean_uris = [str(u).strip() for u in redirect_uris if isinstance(u, str) and str(u).strip()]
        name = (str(client_name or "").strip() or "Remote MCP Client")[:120]
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO oauth_clients (client_id, client_secret_hash, client_name, redirect_uris_json, created_at_ms, last_used_at_ms, revoked)
                VALUES (?, ?, ?, ?, ?, 0, 0)
                """,
                (client_id, secret_hash, name, json.dumps(clean_uris, ensure_ascii=False), now),
            )
            conn.commit()
        res: dict[str, Any] = {
            "client_id": client_id,
            "client_name": name,
            "redirect_uris": clean_uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": token_endpoint_auth_method if client_secret else "none",
            "client_id_issued_at": int(now / 1000),
        }
        if client_secret:
            res["client_secret"] = client_secret
            res["client_secret_expires_at"] = 0
        return res

    def get_client(self, client_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM oauth_clients WHERE client_id = ?",
                (str(client_id or "").strip(),),
            ).fetchone()
            if not row or int(row["revoked"] or 0):
                return None
            try:
                uris = json.loads(str(row["redirect_uris_json"] or "[]"))
                if not isinstance(uris, list):
                    uris = []
            except Exception:
                uris = []
            return {
                "clientId": str(row["client_id"]),
                "clientSecretHash": str(row["client_secret_hash"] or ""),
                "clientName": str(row["client_name"] or "Remote MCP Client"),
                "redirectUris": [str(u) for u in uris],
                "createdAtMs": int(row["created_at_ms"] or 0),
                "lastUsedAtMs": int(row["last_used_at_ms"] or 0),
            }

    def list_clients(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT c.client_id, c.client_name, c.created_at_ms, c.last_used_at_ms,
                       COUNT(CASE WHEN t.revoked = 0 THEN 1 END) AS active_tokens
                FROM oauth_clients c
                LEFT JOIN oauth_tokens t ON t.client_id = c.client_id
                WHERE c.revoked = 0
                GROUP BY c.client_id
                ORDER BY COALESCE(NULLIF(c.last_used_at_ms, 0), c.created_at_ms) DESC
                """
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                if int(r["active_tokens"] or 0) <= 0 and int(r["last_used_at_ms"] or 0) == 0:
                    # Hide unpaired DCR probes unless they hold an active token or have been used
                    continue
                out.append(
                    {
                        "clientId": str(r["client_id"]),
                        "clientName": str(r["client_name"] or "Remote MCP Client"),
                        "createdAtMs": int(r["created_at_ms"] or 0),
                        "lastUsedAtMs": int(r["last_used_at_ms"] or 0),
                        "activeTokens": int(r["active_tokens"] or 0),
                    }
                )
            return out

    def revoke_client(self, client_id: str) -> bool:
        cid = str(client_id or "").strip()
        if not cid:
            return False
        with closing(self._connect()) as conn:
            conn.execute("UPDATE oauth_clients SET revoked = 1 WHERE client_id = ?", (cid,))
            conn.execute("UPDATE oauth_tokens SET revoked = 1 WHERE client_id = ?", (cid,))
            conn.commit()
        return True

    # ── Authorization Codes & Tokens (with 60s Refresh Idempotency) ───────────

    def create_auth_code(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        code_challenge_method: str = "S256",
        scope: str = "hub:all",
        resource: str = "",
    ) -> str:
        code = f"hubcode_{secrets.token_urlsafe(32)}"
        exp = _now_ms() + AUTH_CODE_TTL_MS
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO oauth_codes (code, client_id, redirect_uri, code_challenge, code_challenge_method, scope, resource, expires_at_ms, used)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (code, client_id, redirect_uri, code_challenge, code_challenge_method, scope, resource, exp),
            )
            conn.commit()
        return code

    def exchange_auth_code(
        self,
        *,
        code: str,
        client_id: str,
        redirect_uri: str,
        code_verifier: str,
        client_secret: str = "",
    ) -> tuple[dict[str, Any] | None, str]:
        now = _now_ms()
        client = self.get_client(client_id)
        if not client:
            return None, "invalid_client"
        if client["clientSecretHash"]:
            if not client_secret or not secrets.compare_digest(_sha256_hex(client_secret), client["clientSecretHash"]):
                return None, "invalid_client"

        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM oauth_codes WHERE code = ?", (code,)).fetchone()
            if not row or int(row["used"] or 0) or int(row["expires_at_ms"] or 0) <= now:
                return None, "invalid_grant"
            if str(row["client_id"]) != client_id:
                return None, "invalid_grant"
            if redirect_uri and str(row["redirect_uri"]) != redirect_uri:
                return None, "invalid_grant"
            method = str(row["code_challenge_method"] or "S256").upper()
            challenge = str(row["code_challenge"] or "")
            if challenge:
                if not code_verifier:
                    return None, "invalid_grant"
                if method == "S256":
                    if not secrets.compare_digest(_pkce_s256(code_verifier), challenge):
                        return None, "invalid_grant"
                else:
                    return None, "invalid_request"

            conn.execute("UPDATE oauth_codes SET used = 1 WHERE code = ?", (code,))
            token_id = f"tok_{uuid.uuid4().hex}"
            access_token = f"huba_{secrets.token_urlsafe(36)}"
            refresh_token = f"hubr_{secrets.token_urlsafe(40)}"
            exp_ms = now + ACCESS_TOKEN_TTL_SEC * 1000
            scope = str(row["scope"] or "hub:all")
            resource = str(row["resource"] or "")
            conn.execute(
                """
                INSERT INTO oauth_tokens (
                    token_id, client_id, access_token_hash, refresh_token_hash,
                    scope, resource, expires_at_ms, created_at_ms, revoked
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    token_id,
                    client_id,
                    _sha256_hex(access_token),
                    _sha256_hex(refresh_token),
                    scope,
                    resource,
                    exp_ms,
                    now,
                ),
            )
            conn.execute("UPDATE oauth_clients SET last_used_at_ms = ? WHERE client_id = ?", (now, client_id))
            conn.commit()

        return {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": ACCESS_TOKEN_TTL_SEC,
            "refresh_token": refresh_token,
            "scope": scope,
        }, ""

    def refresh_access_token(
        self,
        *,
        refresh_token: str,
        client_id: str = "",
        client_secret: str = "",
    ) -> tuple[dict[str, Any] | None, str]:
        now = _now_ms()
        rt_hash = _sha256_hex(refresh_token)
        with closing(self._connect()) as conn:
            # 1) Check active refresh_token_hash
            row = conn.execute(
                "SELECT * FROM oauth_tokens WHERE refresh_token_hash = ? AND revoked = 0",
                (rt_hash,),
            ).fetchone()

            if row is None:
                # 2) Check 60s idempotent grace window (prev_refresh_token_hash)
                grace_row = conn.execute(
                    """
                    SELECT * FROM oauth_tokens
                    WHERE prev_refresh_token_hash = ? AND revoked = 0 AND prev_refresh_grace_until_ms >= ?
                    """,
                    (rt_hash, now),
                ).fetchone()
                if grace_row is not None and str(grace_row["grace_access_token"] or ""):
                    cid = str(grace_row["client_id"])
                    if client_id and cid != client_id:
                        return None, "invalid_grant"
                    client = self.get_client(cid)
                    if not client:
                        return None, "invalid_client"
                    if client["clientSecretHash"]:
                        if not client_secret or not secrets.compare_digest(_sha256_hex(client_secret), client["clientSecretHash"]):
                            return None, "invalid_client"
                    rem_sec = max(60, int((int(grace_row["expires_at_ms"] or 0) - now) / 1000))
                    return {
                        "access_token": str(grace_row["grace_access_token"]),
                        "token_type": "Bearer",
                        "expires_in": rem_sec,
                        "refresh_token": str(grace_row["grace_refresh_token"]),
                        "scope": str(grace_row["scope"] or "hub:all"),
                    }, ""
                return None, "invalid_grant"

            cid = str(row["client_id"])
            if client_id and cid != client_id:
                return None, "invalid_grant"
            client = self.get_client(cid)
            if not client:
                return None, "invalid_client"
            if client["clientSecretHash"]:
                if not client_secret or not secrets.compare_digest(_sha256_hex(client_secret), client["clientSecretHash"]):
                    return None, "invalid_client"

            new_access = f"huba_{secrets.token_urlsafe(36)}"
            new_refresh = f"hubr_{secrets.token_urlsafe(40)}"
            exp_ms = now + ACCESS_TOKEN_TTL_SEC * 1000
            grace_until = now + REFRESH_GRACE_MS
            conn.execute(
                """
                UPDATE oauth_tokens
                SET access_token_hash = ?,
                    prev_refresh_token_hash = refresh_token_hash,
                    refresh_token_hash = ?,
                    prev_refresh_grace_until_ms = ?,
                    grace_access_token = ?,
                    grace_refresh_token = ?,
                    expires_at_ms = ?
                WHERE token_id = ?
                """,
                (
                    _sha256_hex(new_access),
                    _sha256_hex(new_refresh),
                    grace_until,
                    new_access,
                    new_refresh,
                    exp_ms,
                    str(row["token_id"]),
                ),
            )
            conn.execute("UPDATE oauth_clients SET last_used_at_ms = ? WHERE client_id = ?", (now, cid))
            conn.commit()
            scope = str(row["scope"] or "hub:all")

        return {
            "access_token": new_access,
            "token_type": "Bearer",
            "expires_in": ACCESS_TOKEN_TTL_SEC,
            "refresh_token": new_refresh,
            "scope": scope,
        }, ""

    def validate_access_token(self, token: str) -> dict[str, Any] | None:
        tok = str(token or "").strip()
        if not tok:
            return None
        now = _now_ms()
        tok_hash = _sha256_hex(tok)
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT t.token_id, t.client_id, t.scope, t.expires_at_ms, c.client_name, c.revoked AS c_revoked
                FROM oauth_tokens t
                JOIN oauth_clients c ON c.client_id = t.client_id
                WHERE t.access_token_hash = ? AND t.revoked = 0
                """,
                (tok_hash,),
            ).fetchone()
            if not row or int(row["c_revoked"] or 0) or int(row["expires_at_ms"] or 0) <= now:
                return None
            conn.execute("UPDATE oauth_clients SET last_used_at_ms = ? WHERE client_id = ?", (now, str(row["client_id"])))
            # Scrub expired grace plaintext tokens opportunistically
            conn.execute(
                "UPDATE oauth_tokens SET grace_access_token = '', grace_refresh_token = '' WHERE prev_refresh_grace_until_ms > 0 AND prev_refresh_grace_until_ms < ?",
                (now,),
            )
            conn.commit()
            return {
                "tokenId": str(row["token_id"]),
                "clientId": str(row["client_id"]),
                "clientName": str(row["client_name"] or "Remote MCP Client"),
                "scope": str(row["scope"] or "hub:all"),
            }

    def revoke_token(self, token: str) -> None:
        h = _sha256_hex(str(token or "").strip())
        with closing(self._connect()) as conn:
            conn.execute(
                "UPDATE oauth_tokens SET revoked = 1, grace_access_token = '', grace_refresh_token = '' WHERE access_token_hash = ? OR refresh_token_hash = ?",
                (h, h),
            )
            conn.commit()

    # ── High-Risk Remote Approvals ────────────────────────────────────────────

    def create_approval(
        self,
        *,
        room_id: str,
        client_id: str,
        client_name: str,
        tool_name: str,
        summary: str,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        aid = f"rmap_{uuid.uuid4().hex[:12]}"
        now = _now_ms()
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO remote_approvals (
                    approval_id, room_id, client_id, client_name, tool_name, summary, args_json, status, created_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (aid, room_id, client_id, client_name, tool_name, summary[:300], json.dumps(args, ensure_ascii=False)[:2000], now),
            )
            conn.commit()
        return {
            "approvalId": aid,
            "roomId": room_id,
            "clientId": client_id,
            "clientName": client_name,
            "toolName": tool_name,
            "summary": summary[:300],
            "status": "pending",
            "createdAtMs": now,
        }

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM remote_approvals WHERE approval_id = ?", (approval_id,)).fetchone()
            if not row:
                return None
            return {
                "approvalId": str(row["approval_id"]),
                "roomId": str(row["room_id"]),
                "clientId": str(row["client_id"]),
                "clientName": str(row["client_name"]),
                "toolName": str(row["tool_name"]),
                "summary": str(row["summary"]),
                "argsJson": str(row["args_json"] or "{}"),
                "status": str(row["status"]),
                "createdAtMs": int(row["created_at_ms"] or 0),
                "resolvedAtMs": int(row["resolved_at_ms"] or 0),
                "decisionNote": str(row["decision_note"] or ""),
            }

    def list_pending_approvals(self) -> list[dict[str, Any]]:
        now = _now_ms()
        cutoff = now - int((APPROVAL_WAIT_TIMEOUT_SEC + 15.0) * 1000)
        with closing(self._connect()) as conn:
            conn.execute(
                "UPDATE remote_approvals SET status = 'expired', resolved_at_ms = ? WHERE status = 'pending' AND created_at_ms < ?",
                (now, cutoff),
            )
            conn.commit()
            rows = conn.execute(
                "SELECT * FROM remote_approvals WHERE status = 'pending' ORDER BY created_at_ms ASC LIMIT 20"
            ).fetchall()
            return [
                {
                    "approvalId": str(r["approval_id"]),
                    "roomId": str(r["room_id"]),
                    "clientId": str(r["client_id"]),
                    "clientName": str(r["client_name"]),
                    "toolName": str(r["tool_name"]),
                    "summary": str(r["summary"]),
                    "status": str(r["status"]),
                    "createdAtMs": int(r["created_at_ms"] or 0),
                }
                for r in rows
            ]

    def resolve_approval(self, approval_id: str, *, allow: bool, note: str = "") -> dict[str, Any] | None:
        now = _now_ms()
        status = "approved" if allow else "denied"
        with closing(self._connect()) as conn:
            conn.execute(
                """
                UPDATE remote_approvals
                SET status = ?, resolved_at_ms = ?, decision_note = ?
                WHERE approval_id = ? AND status = 'pending'
                """,
                (status, now, note[:200], approval_id),
            )
            conn.commit()
        return self.get_approval(approval_id)

    def wait_for_approval(self, approval_id: str, timeout_sec: float = APPROVAL_WAIT_TIMEOUT_SEC) -> str:
        deadline = time.monotonic() + max(1.0, timeout_sec)
        while time.monotonic() < deadline:
            rec = self.get_approval(approval_id)
            if not rec:
                return "denied"
            if rec["status"] != "pending":
                return rec["status"]
            time.sleep(0.35)
        with closing(self._connect()) as conn:
            conn.execute(
                "UPDATE remote_approvals SET status = 'expired', resolved_at_ms = ? WHERE approval_id = ? AND status = 'pending'",
                (_now_ms(), approval_id),
            )
            conn.commit()
        return "expired"

    def log_audit(
        self,
        *,
        client_id: str,
        client_name: str,
        tool_name: str,
        permission_level: str,
        decision: str,
        summary: str = "",
    ) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO remote_audit_log (ts_ms, client_id, client_name, tool_name, permission_level, decision, summary)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (_now_ms(), client_id, client_name, tool_name, permission_level, decision, summary[:240]),
            )
            conn.execute(
                "DELETE FROM remote_audit_log WHERE id NOT IN (SELECT id FROM remote_audit_log ORDER BY id DESC LIMIT 200)"
            )
            conn.commit()

    def list_audit(self, limit: int = 20) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM remote_audit_log ORDER BY id DESC LIMIT ?",
                (max(1, min(100, int(limit))),),
            ).fetchall()
            return [
                {
                    "id": int(r["id"]),
                    "tsMs": int(r["ts_ms"] or 0),
                    "clientId": str(r["client_id"] or ""),
                    "clientName": str(r["client_name"] or ""),
                    "toolName": str(r["tool_name"] or ""),
                    "permissionLevel": str(r["permission_level"] or ""),
                    "decision": str(r["decision"] or ""),
                    "summary": str(r["summary"] or ""),
                }
                for r in rows
            ]


# ── Optional Transparent Stdio Proxy to Native Rust deskuse.exe ───────────────


class DeskuseStdioProxy:
    """Lazy stdio MCP client proxying to an external native Rust deskuse.exe binary."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._exe_path: str = ""
        self._proc: subprocess.Popen[str] | None = None
        self._next_id = 1
        self._tools_cache: list[dict[str, Any]] = []

    def _ensure_started(self, exe_path: str) -> bool:
        p = str(exe_path or "").strip()
        if not p or not Path(p).is_file():
            return False
        with self._lock:
            if self._proc and self._proc.poll() is None and self._exe_path == p:
                return True
            self.close()
            try:
                self._proc = subprocess.Popen(
                    [p],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    **_hidden_popen_kwargs(),
                )
                self._exe_path = p
                init_resp = self._rpc_locked(
                    "initialize",
                    {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "codex-app-bridge-remote", "version": "3.9.0"},
                    },
                )
                if not init_resp or "error" in init_resp:
                    self.close()
                    return False
                self._notify_locked("notifications/initialized", {})
                tools_resp = self._rpc_locked("tools/list", {})
                raw_tools = (tools_resp or {}).get("result", {}).get("tools", [])
                self._tools_cache = [t for t in raw_tools if isinstance(t, dict) and t.get("name")]
                return True
            except Exception:
                self.close()
                return False

    def _notify_locked(self, method: str, params: dict[str, Any]) -> None:
        if not self._proc or not self._proc.stdin:
            return
        msg = json.dumps({"jsonrpc": "2.0", "method": method, "params": params}, ensure_ascii=False)
        self._proc.stdin.write(msg + "\n")
        self._proc.stdin.flush()

    def _rpc_locked(self, method: str, params: dict[str, Any], timeout: float = 12.0) -> dict[str, Any] | None:
        if not self._proc or not self._proc.stdin or not self._proc.stdout:
            return None
        req_id = self._next_id
        self._next_id += 1
        payload = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}, ensure_ascii=False)
        self._proc.stdin.write(payload + "\n")
        self._proc.stdin.flush()

        result_box: list[dict[str, Any] | None] = [None]

        def _reader() -> None:
            if not self._proc or not self._proc.stdout:
                return
            for line in self._proc.stdout:
                s = line.strip()
                if not s:
                    continue
                try:
                    parsed = json.loads(s)
                except Exception:
                    continue
                if isinstance(parsed, dict) and parsed.get("id") == req_id:
                    result_box[0] = parsed
                    return

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        t.join(timeout=timeout)
        return result_box[0]

    def list_tools(self, exe_path: str) -> list[dict[str, Any]]:
        if not self._ensure_started(exe_path):
            return []
        with self._lock:
            out: list[dict[str, Any]] = []
            for tool in self._tools_cache:
                name = str(tool.get("name") or "")
                out.append(
                    {
                        "name": f"deskuse_{name}",
                        "description": f"[DeskUse] {tool.get('description') or name}",
                        "inputSchema": tool.get("inputSchema") or {"type": "object", "properties": {}},
                    }
                )
            return out

    def call_tool(self, exe_path: str, raw_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self._ensure_started(exe_path):
            return {"content": [{"type": "text", "text": "deskuse.exe 未就绪或路径不存在。"}], "isError": True}
        with self._lock:
            resp = self._rpc_locked("tools/call", {"name": raw_name, "arguments": arguments}, timeout=30.0)
            if not resp:
                return {"content": [{"type": "text", "text": "deskuse.exe 调用超时。"}], "isError": True}
            if "error" in resp:
                return {
                    "content": [{"type": "text", "text": f"deskuse.exe 错误: {resp['error']}"}],
                    "isError": True,
                }
            res = resp.get("result")
            return res if isinstance(res, dict) else {"content": [{"type": "text", "text": str(res)}]}

    def close(self) -> None:
        with self._lock:
            if self._proc:
                try:
                    self._proc.terminate()
                except Exception:
                    pass
                self._proc = None
            self._tools_cache = []
            self._exe_path = ""


# ── Unified MCP Tool Executor (4-Tier Permissions + Approvals + Emergency Stop) ─


class RemoteHubToolEngine:
    """Executes remote MCP tools under live 4-tier permission rules."""

    def __init__(self, hub: HubStore, oauth_store: RemoteOAuthStore) -> None:
        self.hub = hub
        self.oauth = oauth_store
        self.deskuse = DeskuseStdioProxy()

    def get_config(self) -> dict[str, Any]:
        raw = self.hub.get_remote_mcp_config() if hasattr(self.hub, "get_remote_mcp_config") else {}
        if not isinstance(raw, dict):
            raw = {}
        perm = str(raw.get("permissionLevel") or "collab_only").strip()
        if perm not in PERMISSION_RANK:
            perm = "collab_only"
        local_public_url = os.environ.get("CODEX_HUB_REMOTE_PUBLIC_URL", "").strip()
        if not local_public_url and DEFAULT_LOCAL_CONFIG_PATH.is_file():
            try:
                lcfg = json.loads(DEFAULT_LOCAL_CONFIG_PATH.read_text(encoding="utf-8", errors="replace"))
                if isinstance(lcfg, dict):
                    local_public_url = str(lcfg.get("publicUrl") or "").strip()
            except Exception:
                pass
        port = int(raw.get("port") or DEFAULT_REMOTE_PORT)
        public_url = str(raw.get("publicUrl") or local_public_url or DEFAULT_PUBLIC_URL).strip().rstrip("/")
        deskuse_path = str(raw.get("deskuseExePath") or "").strip()
        workspace_root = str(raw.get("workspaceRoot") or "").strip()
        return {
            "enabled": bool(raw.get("enabled", True)),
            "publicUrl": public_url,
            "mcpEndpoint": f"{public_url}/mcp" if public_url else "",
            "port": port,
            "localUrl": f"http://127.0.0.1:{port}",
            "permissionLevel": perm,
            "strictApprovals": bool(raw.get("strictApprovals", True)),
            "emergencyStop": bool(raw.get("emergencyStop", False)),
            "workspaceRoot": workspace_root,
            "deskuseExePath": deskuse_path,
            "deskuseAvailable": bool(deskuse_path and Path(deskuse_path).is_file()),
        }

    def _resolve_workspace_root(self, cfg: dict[str, Any]) -> Path:
        root_str = str(cfg.get("workspaceRoot") or "").strip()
        if root_str and Path(root_str).exists():
            return Path(root_str).resolve()
        try:
            rooms = self.hub.list_rooms()
            if rooms:
                cwd = str(rooms[0].get("cwd") or "").strip()
                if cwd and Path(cwd).exists():
                    return Path(cwd).resolve()
        except Exception:
            pass
        return Path(DEFAULT_CWD).resolve()

    def _resolve_safe_path(self, raw_path: str, cfg: dict[str, Any]) -> tuple[Path | None, str]:
        base = self._resolve_workspace_root(cfg)
        p_in = Path(str(raw_path or ".").strip() or ".")
        target = p_in.resolve() if p_in.is_absolute() else (base / p_in).resolve()
        if cfg["permissionLevel"] != "full_computer_use":
            try:
                target.relative_to(base)
            except ValueError:
                return None, f"当前权限档位 ({cfg['permissionLevel']}) 仅允许访问工作区内路径: {base}"
        return target, ""

    def _tier_allows(self, cfg: dict[str, Any], required_tier: str) -> bool:
        return PERMISSION_RANK.get(cfg["permissionLevel"], 0) >= PERMISSION_RANK.get(required_tier, 99)

    def list_tools(self) -> list[dict[str, Any]]:
        cfg = self.get_config()
        tools: list[dict[str, Any]] = [
            {
                "name": "hub_get_status",
                "description": "Get current collaboration hub room status, recent tasks, and active Swarm progress. 获取多端协同台当前频道、三端/五端协作状态、蜂群进展与最新任务概况。",
                "inputSchema": {
                    "type": "object",
                    "properties": {"roomId": {"type": "string", "description": "Optional room ID (可选，频道 ID)"}},
                },
            },
            {
                "name": "hub_list_rooms",
                "description": "List all collaboration rooms in the hub. 列出多端协同台中的所有协作频道。",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "hub_read_messages",
                "description": "Read the latest dialogue messages from a collaboration room (compact, excludes verbose tool logs by default). 读取指定协作频道最新的对话消息。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "roomId": {"type": "string", "description": "Room ID; omit for latest active room (频道 ID，留空则使用最近活跃频道)"},
                        "limit": {"type": "integer", "description": "Number of latest messages (1-30, default 12)"},
                        "includeTools": {"type": "boolean", "description": "Include raw tool logs (default false)"},
                    },
                },
            },
            {
                "name": "hub_post_room_message",
                "description": "Post a message into a collaboration hub room visible to all local AI agents. 向多端协同台频道发送一条消息。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "roomId": {"type": "string", "description": "Room ID (频道 ID，留空使用默认频道)"},
                        "text": {"type": "string", "description": "Message text (消息正文)"},
                        "senderName": {"type": "string", "description": "Optional display name (默认 Remote AI)"},
                    },
                    "required": ["text"],
                },
            },
            {
                "name": "hub_dispatch_agent",
                "description": "Dispatch a task to a local AI member (antigravity / claude / codex / dot / gemini) in the hub. 向多端协同台的指定 AI 成员派发任务。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "roomId": {"type": "string", "description": "Room ID (频道 ID)"},
                        "target": {
                            "type": "string",
                            "enum": ["antigravity", "claude", "codex", "dot", "gemini"],
                            "description": "Target AI member (目标成员)",
                        },
                        "prompt": {"type": "string", "description": "Task instruction (派发内容)"},
                        "kind": {"type": "string", "enum": ["plan", "implement", "review"], "description": "Task kind (任务类型)"},
                    },
                    "required": ["target", "prompt"],
                },
            },
        ]

        if self._tier_allows(cfg, "collab_readonly"):
            tools.extend(
                [
                    {
                        "name": "pc_list_dir",
                        "description": "只读列出本机工作区目录内容。",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"path": {"type": "string", "description": "相对或绝对目录路径，默认工作区根目录"}},
                        },
                    },
                    {
                        "name": "pc_read_file",
                        "description": "只读查看本机工作区文本文件内容（最多 32KB）。",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string", "description": "文件路径"},
                                "startLine": {"type": "integer", "description": "起始行号（1-based）"},
                                "endLine": {"type": "integer", "description": "结束行号（inclusive）"},
                            },
                            "required": ["path"],
                        },
                    },
                    {
                        "name": "pc_list_windows",
                        "description": "只读列出当前 Windows 桌面可见窗口标题列表。",
                        "inputSchema": {"type": "object", "properties": {}},
                    },
                    {
                        "name": "pc_screenshot",
                        "description": "只读截取当前主屏幕画面供观察（缩放至合适分辨率）。",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"maxWidth": {"type": "integer", "description": "最大宽度像素（默认 1280）"}},
                        },
                    },
                ]
            )

        if self._tier_allows(cfg, "collab_workspace"):
            tools.extend(
                [
                    {
                        "name": "pc_write_file",
                        "description": "写入或更新工作区内文本文件（开启高风险审批时覆盖已有文件需本机确认）。",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string", "description": "目标文件路径"},
                                "content": {"type": "string", "description": "写入的完整 UTF-8 文本内容"},
                            },
                            "required": ["path", "content"],
                        },
                    },
                    {
                        "name": "pc_run_shell",
                        "description": "在工作区执行受控 PowerShell 命令（高风险命令需本机审批确认）。",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "command": {"type": "string", "description": "PowerShell 命令"},
                                "timeoutSec": {"type": "integer", "description": "超时秒数（默认 25，最大 60）"},
                            },
                            "required": ["command"],
                        },
                    },
                ]
            )

        if self._tier_allows(cfg, "full_computer_use"):
            tools.extend(
                [
                    {
                        "name": "pc_clipboard_get",
                        "description": "读取 Windows 剪贴板文本。",
                        "inputSchema": {"type": "object", "properties": {}},
                    },
                    {
                        "name": "pc_clipboard_set",
                        "description": "写入 Windows 剪贴板文本（需审批确认）。",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"text": {"type": "string", "description": "写入文本"}},
                            "required": ["text"],
                        },
                    },
                    {
                        "name": "pc_focus_window",
                        "description": "按标题关键字将本机窗口置于前台（需审批确认）。",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"titleContains": {"type": "string", "description": "窗口标题关键字"}},
                            "required": ["titleContains"],
                        },
                    },
                ]
            )
            if cfg["deskuseAvailable"]:
                tools.extend(self.deskuse.list_tools(cfg["deskuseExePath"]))

        return tools

    def _require_approval(
        self,
        *,
        cfg: dict[str, Any],
        token_info: dict[str, Any],
        room_id: str,
        tool_name: str,
        summary: str,
        arguments: dict[str, Any],
    ) -> tuple[bool, str]:
        if not cfg["strictApprovals"]:
            return True, ""
        rec = self.oauth.create_approval(
            room_id=room_id,
            client_id=token_info["clientId"],
            client_name=token_info["clientName"],
            tool_name=tool_name,
            summary=summary,
            args=arguments,
        )
        decision = self.oauth.wait_for_approval(rec["approvalId"], timeout_sec=APPROVAL_WAIT_TIMEOUT_SEC)
        if decision == "approved":
            return True, ""
        if decision == "expired":
            return False, "本机 60 秒内未批准该高风险远程操作，已自动超时拒绝。"
        return False, "用户已在多端协同台拒绝该高风险远程操作。"

    def _resolve_room_id(self, requested: str | None) -> str:
        rid = str(requested or "").strip()
        if rid:
            return rid
        if hasattr(self.hub, "get_last_active_room_id"):
            last_rid = str(self.hub.get_last_active_room_id() or "").strip()
            if last_rid:
                return last_rid
        rooms = self.hub.list_rooms()
        if rooms:
            return str(rooms[0].get("id") or rooms[0].get("roomId") or "default")
        return "default"

    def call_tool(
        self,
        *,
        name: str,
        arguments: dict[str, Any],
        token_info: dict[str, Any],
    ) -> dict[str, Any]:
        cfg = self.get_config()
        perm = cfg["permissionLevel"]
        args = arguments if isinstance(arguments, dict) else {}

        if not cfg["enabled"]:
            self.oauth.log_audit(
                client_id=token_info["clientId"],
                client_name=token_info["clientName"],
                tool_name=name,
                permission_level=perm,
                decision="blocked_disabled",
                summary="remote_mcp disabled",
            )
            return {"content": [{"type": "text", "text": "远程聚合 MCP 已在设置中关闭。"}], "isError": True}

        if cfg["emergencyStop"]:
            self.oauth.log_audit(
                client_id=token_info["clientId"],
                client_name=token_info["clientName"],
                tool_name=name,
                permission_level=perm,
                decision="blocked_emergency_stop",
                summary="emergency stop active",
            )
            return {
                "content": [
                    {
                        "type": "text",
                        "text": "远程聚合 MCP 已开启「一键急停」，本次调用已被本机拦截。请在多端协同台关闭急停后再试。",
                    }
                ],
                "isError": True,
            }

        required_map = {
            "hub_get_status": "collab_only",
            "hub_list_rooms": "collab_only",
            "hub_read_messages": "collab_only",
            "hub_post_room_message": "collab_only",
            "hub_dispatch_agent": "collab_only",
            "pc_list_dir": "collab_readonly",
            "pc_read_file": "collab_readonly",
            "pc_list_windows": "collab_readonly",
            "pc_screenshot": "collab_readonly",
            "pc_write_file": "collab_workspace",
            "pc_run_shell": "collab_workspace",
            "pc_clipboard_get": "full_computer_use",
            "pc_clipboard_set": "full_computer_use",
            "pc_focus_window": "full_computer_use",
        }
        req_tier = "full_computer_use" if name.startswith("deskuse_") else required_map.get(name, "")
        if not req_tier:
            return {"content": [{"type": "text", "text": f"未知工具: {name}"}], "isError": True}

        if not self._tier_allows(cfg, req_tier):
            self.oauth.log_audit(
                client_id=token_info["clientId"],
                client_name=token_info["clientName"],
                tool_name=name,
                permission_level=perm,
                decision="blocked_permission",
                summary=f"needs {req_tier}",
            )
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"权限不足：工具 {name} 需要「{req_tier}」权限档位，当前设置为「{perm}」。请在多端协同台设置页实时调高权限后重试。",
                    }
                ],
                "isError": True,
            }

        room_id = self._resolve_room_id(args.get("roomId"))
        try:
            res = self._execute_tool(name=name, args=args, cfg=cfg, token_info=token_info, room_id=room_id)
            self.oauth.log_audit(
                client_id=token_info["clientId"],
                client_name=token_info["clientName"],
                tool_name=name,
                permission_level=perm,
                decision="error" if res.get("isError") else "ok",
                summary=str(args)[:180],
            )
            return res
        except Exception as exc:
            self.oauth.log_audit(
                client_id=token_info["clientId"],
                client_name=token_info["clientName"],
                tool_name=name,
                permission_level=perm,
                decision="exception",
                summary=str(exc)[:180],
            )
            return {"content": [{"type": "text", "text": f"执行失败: {exc}"}], "isError": True}

    def _execute_tool(
        self,
        *,
        name: str,
        args: dict[str, Any],
        cfg: dict[str, Any],
        token_info: dict[str, Any],
        room_id: str,
    ) -> dict[str, Any]:
        # ── Tier 1: Collab tools ──────────────────────────────────────────────
        if name == "hub_list_rooms":
            rooms = self.hub.list_rooms()
            slim = [
                {
                    "roomId": r.get("id") or r.get("roomId"),
                    "name": r.get("name"),
                    "cwd": r.get("cwd"),
                    "pipelineMode": r.get("pipelineMode"),
                    "defaultTarget": r.get("defaultTarget"),
                    "swarmEnabled": bool(r.get("swarmEnabled")),
                }
                for r in rooms
            ]
            return {"content": [{"type": "text", "text": json.dumps({"rooms": slim}, ensure_ascii=False, indent=2)}]}

        if name == "hub_get_status":
            room = self.hub.get_or_create_room(room_id)
            tasks = self.hub.list_recent_tasks(room_id, limit=6)
            swarm_info: dict[str, Any] = {"enabled": bool(room.get("swarmEnabled")), "done": bool(room.get("swarmDone"))}
            try:
                if hasattr(self.hub, "list_swarm_members"):
                    mems = self.hub.list_swarm_members(room_id, include_killed=False, ensure=False)
                    swarm_info.update(swarm_capacity(room, mems))
                    swarm_info["activeMembers"] = [
                        {"name": m["name"], "vendor": m["vendor"], "role": m["role"], "state": m["state"]}
                        for m in mems
                    ]
                if hasattr(self.hub, "read_swarm_board"):
                    board = self.hub.read_swarm_board(room_id, since=0, channel="*", limit=200)
                    posts = board.get("posts") if isinstance(board, dict) else []
                    swarm_info["boardHead"] = int(board.get("head") or 0) if isinstance(board, dict) else 0
                    swarm_info["latestPosts"] = [
                        {
                            "seq": p.get("seq"),
                            "author": p.get("author"),
                            "isDone": bool(p.get("isDone")),
                            "summary": str(p.get("text") or "").strip().replace("\n", " ")[:220],
                        }
                        for p in (posts[-3:] if isinstance(posts, list) else [])
                    ]
            except Exception:
                pass
            payload = {
                "room": {
                    "roomId": room.get("id") or room.get("roomId") or room_id,
                    "name": room.get("name"),
                    "cwd": room.get("cwd"),
                    "pipelineMode": room.get("pipelineMode"),
                    "defaultTarget": room.get("defaultTarget"),
                },
                "remotePermissionLevel": cfg["permissionLevel"],
                "swarm": swarm_info,
                "recentTasks": [
                    {
                        "taskId": t.get("id"),
                        "target": t.get("target"),
                        "status": t.get("status"),
                        "kind": t.get("kind"),
                        "summary": str(t.get("resultText") or t.get("prompt") or "").strip().replace("\n", " ")[:180],
                    }
                    for t in tasks[:6]
                ],
            }
            return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}]}

        if name == "hub_read_messages":
            limit = max(1, min(30, int(args.get("limit") or 12)))
            include_tools = bool(args.get("includeTools", False))
            msgs = self.hub.read_messages(room_id, after_seq=0, limit=max(limit * 2, 40))
            if not include_tools:
                filtered = [m for m in msgs if str(m.get("kind") or "") not in ("tool", "reasoning")]
                if filtered:
                    msgs = filtered
            latest = msgs[-limit:]
            n_latest = len(latest)
            slim: list[dict[str, Any]] = []
            for idx, m in enumerate(latest):
                per_cap = 1500 if idx >= n_latest - 3 else 600
                slim.append(
                    {
                        "seq": m.get("seq"),
                        "sender": m.get("sender"),
                        "senderName": m.get("senderName"),
                        "kind": m.get("kind"),
                        "text": str(m.get("text") or "")[:per_cap],
                        "tsMs": m.get("tsMs") or m.get("createdAtMs"),
                    }
                )
            # Enforce strict <= 10KB response budget so Gemini Web MCP never stalls on oversized payloads
            while len(slim) > 1 and len(json.dumps({"roomId": room_id, "messages": slim}, ensure_ascii=False)) > 10_000:
                slim.pop(0)
            return {"content": [{"type": "text", "text": json.dumps({"roomId": room_id, "count": len(slim), "messages": slim}, ensure_ascii=False, indent=2)}]}

        if name == "hub_post_room_message":
            text = str(args.get("text") or "").strip()
            if not text:
                return {"content": [{"type": "text", "text": "text 不能为空"}], "isError": True}
            sender_name = str(args.get("senderName") or token_info["clientName"] or "Remote AI").strip()[:48]
            msg = self.hub.add_message(
                room_id,
                "gemini" if "gemini" in sender_name.lower() else "user",
                sender_name,
                "assistant" if "gemini" in sender_name.lower() else "user",
                f"{sender_name} (远程 MCP)",
                text,
                meta="remote_mcp",
            )
            return {"content": [{"type": "text", "text": json.dumps({"ok": True, "roomId": room_id, "messageId": msg.get("id"), "seq": msg.get("seq")}, ensure_ascii=False)}]}

        if name == "hub_dispatch_agent":
            target = str(args.get("target") or "").strip().lower()
            prompt = str(args.get("prompt") or "").strip()
            if target not in ("antigravity", "claude", "codex", "dot", "gemini"):
                return {"content": [{"type": "text", "text": f"不支持的目标成员: {target}"}], "isError": True}
            if not prompt:
                return {"content": [{"type": "text", "text": "prompt 不能为空"}], "isError": True}
            kind = str(args.get("kind") or "plan").strip().lower()
            if kind not in ("plan", "implement", "review", "custom"):
                kind = "plan"
            sender_name = f"{token_info['clientName']} (远程 MCP)"
            task = self.hub.create_task(
                room_id=room_id,
                target=target,
                kind=kind,
                sender="panel",
                prompt=prompt,
                status="pending",
            )
            self.hub.add_message(
                room_id,
                "panel",
                sender_name,
                "user",
                f"远程派单 → {target}",
                f"@{target.capitalize()} {prompt}",
                meta=task.get("id") or "remote_mcp",
                task_id=task.get("id"),
            )
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "ok": True,
                                "roomId": room_id,
                                "target": target,
                                "taskId": task.get("id"),
                                "note": "任务已写入多端协同台队列，可通过 hub_read_messages 查看执行回复。",
                            },
                            ensure_ascii=False,
                        ),
                    }
                ]
            }

        # ── Tier 2: Readonly PC tools ─────────────────────────────────────────
        if name == "pc_list_dir":
            target, err = self._resolve_safe_path(str(args.get("path") or "."), cfg)
            if err or target is None:
                return {"content": [{"type": "text", "text": err}], "isError": True}
            if not target.is_dir():
                return {"content": [{"type": "text", "text": f"目录不存在: {target}"}], "isError": True}
            entries: list[dict[str, Any]] = []
            for item in sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))[:200]:
                entries.append(
                    {
                        "name": item.name,
                        "type": "dir" if item.is_dir() else "file",
                        "size": item.stat().st_size if item.is_file() else 0,
                    }
                )
            return {"content": [{"type": "text", "text": json.dumps({"path": str(target), "entries": entries}, ensure_ascii=False, indent=2)}]}

        if name == "pc_read_file":
            target, err = self._resolve_safe_path(str(args.get("path") or ""), cfg)
            if err or target is None:
                return {"content": [{"type": "text", "text": err}], "isError": True}
            if not target.is_file():
                return {"content": [{"type": "text", "text": f"文件不存在: {target}"}], "isError": True}
            raw_text = target.read_text(encoding="utf-8", errors="replace")
            lines = raw_text.splitlines()
            start = max(1, int(args.get("startLine") or 1))
            end = int(args.get("endLine") or len(lines))
            if end < start:
                end = start
            sliced = "\n".join(lines[start - 1 : end])
            if len(sliced) > 32768:
                sliced = sliced[:32768] + "\n... [已截断，超过 32KB]"
            return {"content": [{"type": "text", "text": sliced}]}

        if name == "pc_list_windows":
            wins = self._enum_windows()
            return {"content": [{"type": "text", "text": json.dumps({"windows": wins[:80]}, ensure_ascii=False, indent=2)}]}

        if name == "pc_screenshot":
            max_w = max(480, min(1920, int(args.get("maxWidth") or 1280)))
            img_b64, mime, err = self._capture_screenshot(max_w)
            if err or not img_b64:
                return {"content": [{"type": "text", "text": err or "截屏失败"}], "isError": True}
            return {
                "content": [
                    {"type": "image", "data": img_b64, "mimeType": mime},
                    {"type": "text", "text": f"已截取主屏幕（最大宽 {max_w}px）。"},
                ]
            }

        # ── Tier 3: Workspace write / shell tools ─────────────────────────────
        if name == "pc_write_file":
            target, err = self._resolve_safe_path(str(args.get("path") or ""), cfg)
            if err or target is None:
                return {"content": [{"type": "text", "text": err}], "isError": True}
            content = str(args.get("content") or "")
            if target.exists():
                ok, deny_msg = self._require_approval(
                    cfg=cfg,
                    token_info=token_info,
                    room_id=room_id,
                    tool_name=name,
                    summary=f"覆盖写入已有文件: {target.name} ({len(content)} 字符)",
                    arguments={"path": str(target), "bytes": len(content.encode("utf-8"))},
                )
                if not ok:
                    return {"content": [{"type": "text", "text": deny_msg}], "isError": True}
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return {"content": [{"type": "text", "text": json.dumps({"ok": True, "path": str(target), "chars": len(content)}, ensure_ascii=False)}]}

        if name == "pc_run_shell":
            cmd_str = str(args.get("command") or "").strip()
            if not cmd_str:
                return {"content": [{"type": "text", "text": "command 不能为空"}], "isError": True}
            timeout_sec = max(3, min(60, int(args.get("timeoutSec") or 25)))
            if cfg["strictApprovals"] and (HIGH_RISK_SHELL_RE.search(cmd_str) or len(cmd_str) > 120):
                ok, deny_msg = self._require_approval(
                    cfg=cfg,
                    token_info=token_info,
                    room_id=room_id,
                    tool_name=name,
                    summary=f"执行 Shell 命令: {cmd_str[:140]}",
                    arguments={"command": cmd_str},
                )
                if not ok:
                    return {"content": [{"type": "text", "text": deny_msg}], "isError": True}
            cwd = str(self._resolve_workspace_root(cfg))
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd_str],
                cwd=cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
                **_hidden_popen_kwargs(),
            )
            out_txt = (proc.stdout or "")[-16000:]
            err_txt = (proc.stderr or "")[-8000:]
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {"exitCode": proc.returncode, "stdout": out_txt, "stderr": err_txt},
                            ensure_ascii=False,
                        ),
                    }
                ],
                "isError": proc.returncode != 0,
            }

        # ── Tier 4: Full Computer Use (built-in fallback + DeskUse proxy) ─────
        if name == "pc_clipboard_get":
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command", "Get-Clipboard -Raw"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                **_hidden_popen_kwargs(),
            )
            return {"content": [{"type": "text", "text": (proc.stdout or "")[:16000]}]}

        if name == "pc_clipboard_set":
            txt = str(args.get("text") or "")
            ok, deny_msg = self._require_approval(
                cfg=cfg,
                token_info=token_info,
                room_id=room_id,
                tool_name=name,
                summary=f"修改剪贴板内容（{len(txt)} 字符）",
                arguments={"preview": txt[:120]},
            )
            if not ok:
                return {"content": [{"type": "text", "text": deny_msg}], "isError": True}
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command", "Set-Clipboard -Value ([Console]::In.ReadToEnd())"],
                input=txt,
                text=True,
                encoding="utf-8",
                timeout=5,
                **_hidden_popen_kwargs(),
            )
            return {"content": [{"type": "text", "text": "已写入 Windows 剪贴板。"}]}

        if name == "pc_focus_window":
            kw = str(args.get("titleContains") or "").strip()
            if not kw:
                return {"content": [{"type": "text", "text": "titleContains 不能为空"}], "isError": True}
            ok, deny_msg = self._require_approval(
                cfg=cfg,
                token_info=token_info,
                room_id=room_id,
                tool_name=name,
                summary=f"切换前台窗口: {kw}",
                arguments={"titleContains": kw},
            )
            if not ok:
                return {"content": [{"type": "text", "text": deny_msg}], "isError": True}
            matched = self._focus_window(kw)
            if not matched:
                return {"content": [{"type": "text", "text": f"未找到包含「{kw}」的可见窗口。"}], "isError": True}
            return {"content": [{"type": "text", "text": f"已前置窗口: {matched}"}]}

        if name.startswith("deskuse_"):
            raw_tool = name[len("deskuse_") :]
            is_readonly_deskuse = any(k in raw_tool.lower() for k in ("screenshot", "snapshot", "list", "get", "read", "inspect", "ocr", "find"))
            if not is_readonly_deskuse:
                ok, deny_msg = self._require_approval(
                    cfg=cfg,
                    token_info=token_info,
                    room_id=room_id,
                    tool_name=name,
                    summary=f"DeskUse 桌面操控: {raw_tool}",
                    arguments=args,
                )
                if not ok:
                    return {"content": [{"type": "text", "text": deny_msg}], "isError": True}
            return self.deskuse.call_tool(cfg["deskuseExePath"], raw_tool, args)

        return {"content": [{"type": "text", "text": f"未实现工具: {name}"}], "isError": True}

    def _enum_windows(self) -> list[dict[str, Any]]:
        if os.name != "nt":
            return []
        user32 = ctypes.windll.user32
        results: list[dict[str, Any]] = []
        EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _cb(hwnd: int, _lparam: int) -> bool:
            if user32.IsWindowVisible(hwnd):
                length = user32.GetWindowTextLengthW(hwnd)
                if length > 0:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, buf, length + 1)
                    title = buf.value.strip()
                    if title:
                        results.append({"hwnd": int(hwnd), "title": title})
            return True

        user32.EnumWindows(EnumWindowsProc(_cb), 0)
        return results

    def _focus_window(self, keyword: str) -> str:
        if os.name != "nt":
            return ""
        user32 = ctypes.windll.user32
        low = keyword.lower()
        for win in self._enum_windows():
            if low in win["title"].lower():
                hwnd = win["hwnd"]
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                user32.SetForegroundWindow(hwnd)
                return win["title"]
        return ""

    def _capture_screenshot(self, max_width: int) -> tuple[str, str, str]:
        try:
            from PIL import ImageGrab  # type: ignore
            import io

            img = ImageGrab.grab()
            if img.width > max_width:
                ratio = max_width / float(img.width)
                img = img.resize((max_width, max(1, int(img.height * ratio))))
            buf = io.BytesIO()
            img.convert("RGB").save(buf, format="JPEG", quality=82)
            return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg", ""
        except Exception:
            if os.name != "nt":
                return "", "", "当前环境不支持截屏"
            ps = (
                "Add-Type -AssemblyName System.Windows.Forms,System.Drawing; "
                "$b = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds; "
                "$bmp = New-Object System.Drawing.Bitmap $b.Width, $b.Height; "
                "$g = [System.Drawing.Graphics]::FromImage($bmp); "
                "$g.CopyFromScreen($b.Location, [System.Drawing.Point]::Empty, $b.Size); "
                "$ms = New-Object System.IO.MemoryStream; "
                "$bmp.Save($ms, [System.Drawing.Imaging.ImageFormat]::Png); "
                "[Convert]::ToBase64String($ms.ToArray())"
            )
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command", ps],
                capture_output=True,
                text=True,
                timeout=10,
                **_hidden_popen_kwargs(),
            )
            b64 = (proc.stdout or "").strip()
            if proc.returncode == 0 and b64:
                return b64, "image/png", ""
            return "", "", (proc.stderr or "PowerShell 截屏失败")[:200]


# ── HTTP / OAuth 2.1 / Streamable HTTP MCP Server ────────────────────────────


def _render_authorize_html(
    *,
    client_name: str,
    redirect_uri: str,
    permission_level: str,
    params: dict[str, str],
    error_msg: str = "",
) -> bytes:
    tier_labels = {
        "collab_only": "1 档 · 仅协同读写（安全推荐）",
        "collab_readonly": "2 档 · 协同 + 本机只读/看屏",
        "collab_workspace": "3 档 · 协同 + 工作区编辑/命令",
        "full_computer_use": "4 档 · 完整电脑接管",
    }
    hidden_inputs = "".join(
        f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
        for k, v in params.items()
    )
    err_html = (
        f'<div class="err">{html.escape(error_msg)}</div>' if error_msg else ""
    )
    page = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>授权接入 · 多端协同台 Remote MCP</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: #0f1320; color: #eef2ff; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; padding: 16px; box-sizing: border-box; }}
  .card {{ width: 100%; max-width: 420px; background: rgba(25, 31, 50, 0.94); border: 1px solid rgba(140, 165, 255, 0.25); border-radius: 16px; padding: 24px; box-shadow: 0 20px 50px rgba(0,0,0,0.45); }}
  h1 {{ font-size: 18px; margin: 0 0 8px; }}
  .sub {{ font-size: 13px; color: #a7b4d4; margin: 0 0 18px; line-height: 1.5; }}
  .meta {{ background: rgba(255,255,255,0.04); border: 1px solid rgba(255,255,255,0.08); border-radius: 10px; padding: 12px; font-size: 12px; margin-bottom: 16px; line-height: 1.6; word-break: break-all; }}
  .meta b {{ color: #c7d6ff; }}
  label {{ display: block; font-size: 13px; margin-bottom: 6px; color: #dbe5ff; }}
  input[type="text"] {{ width: 100%; box-sizing: border-box; padding: 12px; font-size: 22px; letter-spacing: 6px; text-align: center; font-weight: 700; border-radius: 10px; border: 1px solid rgba(140,165,255,0.35); background: #0b0e18; color: #fff; margin-bottom: 14px; }}
  button {{ width: 100%; padding: 12px; font-size: 14px; font-weight: 600; border: none; border-radius: 10px; background: linear-gradient(135deg, #6366f1, #8b5cf6); color: #fff; cursor: pointer; }}
  button:hover {{ filter: brightness(1.08); }}
  .err {{ background: rgba(239,68,68,0.16); border: 1px solid rgba(248,113,113,0.45); color: #fecaca; border-radius: 10px; padding: 10px 12px; font-size: 12px; margin-bottom: 14px; }}
  .tip {{ font-size: 11px; color: #8c9bbd; margin-top: 12px; line-height: 1.5; }}
</style>
</head>
<body>
  <div class="card">
    <h1>多端协同台 · 远程 MCP 授权</h1>
    <p class="sub">外部客户端正在申请接入你的本机多端协同台，请输入协同台「设置 → 远程聚合 MCP」中显示的 6 位一次性配对码。</p>
    <div class="meta">
      <div><b>申请客户端：</b>{html.escape(client_name)}</div>
      <div><b>当前权限档位：</b>{html.escape(tier_labels.get(permission_level, permission_level))}</div>
      <div><b>回调地址：</b>{html.escape(redirect_uri)}</div>
    </div>
    {err_html}
    <form method="POST" action="/authorize">
      {hidden_inputs}
      <label for="pairing_code">6 位一次性配对码</label>
      <input id="pairing_code" name="pairing_code" type="text" inputmode="numeric" pattern="[0-9 ]*" maxlength="10" placeholder="000000" autocomplete="one-time-code" required autofocus>
      <button type="submit">确认配对并授权</button>
    </form>
    <div class="tip">配对后权限档位可随时在多端协同台设置中动态升降或一键急停，无需重新授权。</div>
  </div>
</body>
</html>"""
    return page.encode("utf-8")


class RemoteHubMcpHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows, SO_REUSEADDR lets a second process bind the same port without error,
    # silently shadowing traffic/logs. Disable reuse on Windows so single-instance is enforced.
    allow_reuse_address = os.name != "nt"

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        hub: HubStore,
        oauth_store: RemoteOAuthStore,
        engine: RemoteHubToolEngine,
        trace_log_path: Path | str | None = DEFAULT_TRACE_LOG_PATH,
    ) -> None:
        self.hub = hub
        self.oauth = oauth_store
        self.engine = engine
        self.trace_log_path = Path(trace_log_path) if trace_log_path else None
        super().__init__(server_address, RemoteHubMcpHandler)


class RemoteHubMcpHandler(BaseHTTPRequestHandler):
    server: RemoteHubMcpHTTPServer
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        super().setup()
        try:
            self.connection.settimeout(30.0)
        except Exception:
            pass

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _trace(self, detail: str) -> None:
        try:
            parsed = urllib.parse.urlsplit(self.path)
            qkeys = ",".join(sorted(urllib.parse.parse_qs(parsed.query, keep_blank_values=True).keys()))
            path_safe = f"{parsed.path}?[{qkeys}]" if qkeys else parsed.path
            ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
            line = f"[{ts}] [remote-hub-mcp] {self.command} {path_safe} {detail}"
            print(line, flush=True)
            log_path = getattr(self.server, "trace_log_path", None)
            if log_path is not None:
                with _TRACE_LOCK:
                    log_path.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        if log_path.exists() and log_path.stat().st_size > 2 * 1024 * 1024:
                            bak = log_path.with_suffix(".log.old")
                            if bak.exists():
                                bak.unlink()
                            log_path.rename(bak)
                    except Exception:
                        pass
                    with open(log_path, "a", encoding="utf-8") as fh:
                        fh.write(line + "\n")
        except Exception:
            pass

    def _public_base(self) -> str:
        cfg = self.server.engine.get_config()
        if cfg.get("publicUrl"):
            return str(cfg["publicUrl"]).rstrip("/")
        host = self.headers.get("Host") or f"127.0.0.1:{self.server.server_port}"
        proto = self.headers.get("X-Forwarded-Proto") or "http"
        return f"{proto}://{host}".rstrip("/")

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Authorization, Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version",
        )
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id, WWW-Authenticate")

    def _send_empty(self, code: int, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(code)
        self._send_cors_headers()
        self.send_header("Content-Length", "0")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()

    def _send_json(self, code: int, payload: Any, extra_headers: dict[str, str] | None = None) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _send_sse_json(self, payload: Any, extra_headers: dict[str, str] | None = None) -> None:
        raw = (f"event: message\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n").encode("utf-8")
        self.send_response(200)
        self._send_cors_headers()
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(raw)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, code: int, body: bytes) -> None:
        self.send_response(code)
        self._send_cors_headers()
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> bytes:
        max_bytes = 4 * 1024 * 1024
        te = str(self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            out = bytearray()
            while True:
                line = self.rfile.readline(65536)
                if not line:
                    break
                size_str = line.strip().split(b";", 1)[0]
                if not size_str:
                    continue
                try:
                    chunk_size = int(size_str, 16)
                except ValueError:
                    break
                if chunk_size <= 0:
                    # Consume trailing headers / empty line
                    while True:
                        trailer = self.rfile.readline(65536)
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    break
                if len(out) + chunk_size > max_bytes:
                    break
                chunk = self.rfile.read(chunk_size)
                out.extend(chunk)
                # Consume trailing CRLF after chunk data
                self.rfile.readline(4)
            return bytes(out)
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return b""
        try:
            length = int(raw_len)
        except ValueError:
            return b""
        if length <= 0 or length > max_bytes:
            return b""
        return self.rfile.read(length)

    def _extract_bearer(self) -> str:
        auth = str(self.headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return ""

    def do_OPTIONS(self) -> None:
        self._send_empty(204)

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/mcp":
            self._trace("status=204")
            self._send_empty(204)
            return
        self._send_json(404, {"error": "not_found"})

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        base = self._public_base()

        if path == "/health":
            cfg = self.server.engine.get_config()
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": "codex-app-bridge-remote-mcp",
                    "version": "3.9.7",
                    "permissionLevel": cfg["permissionLevel"],
                    "emergencyStop": cfg["emergencyStop"],
                    "clientsCount": len(self.server.oauth.list_clients()),
                },
            )
            return

        if path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
            self._trace("status=200 prm")
            self._send_json(
                200,
                {
                    "resource": f"{base}/mcp",
                    "authorization_servers": [base],
                    "bearer_methods_supported": ["header"],
                    "scopes_supported": ["hub:all"],
                },
            )
            return

        if path in (
            "/.well-known/oauth-authorization-server",
            "/.well-known/oauth-authorization-server/mcp",
            "/.well-known/openid-configuration",
        ):
            self._trace("status=200 asm")
            self._send_json(
                200,
                {
                    "issuer": base,
                    "authorization_endpoint": f"{base}/authorize",
                    "token_endpoint": f"{base}/token",
                    "registration_endpoint": f"{base}/register",
                    "revocation_endpoint": f"{base}/revoke",
                    "response_types_supported": ["code"],
                    "grant_types_supported": ["authorization_code", "refresh_token"],
                    "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
                    "code_challenge_methods_supported": ["S256"],
                    "scopes_supported": ["hub:all"],
                },
            )
            return

        if path == "/authorize":
            qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items() if v}
            cid = qs.get("client_id", "")
            redirect_uri = qs.get("redirect_uri", "")
            client = self.server.oauth.get_client(cid)
            if not client:
                self._trace(f"status=400 invalid_client client={cid[:16]}")
                self._send_json(400, {"error": "invalid_client", "error_description": "Unknown client_id"})
                return
            if client["redirectUris"] and redirect_uri not in client["redirectUris"]:
                self._trace(f"status=400 redirect_mismatch client={cid[:16]}")
                self._send_json(400, {"error": "invalid_request", "error_description": "redirect_uri mismatch"})
                return
            cfg = self.server.engine.get_config()
            self._trace(
                f"status=200 client={cid[:16]} has_state={bool(qs.get('state'))} "
                f"pkce={qs.get('code_challenge_method', '') or ('S256' if qs.get('code_challenge') else 'none')}"
            )
            body = _render_authorize_html(
                client_name=client["clientName"],
                redirect_uri=redirect_uri,
                permission_level=cfg["permissionLevel"],
                params={
                    "client_id": cid,
                    "redirect_uri": redirect_uri,
                    "response_type": qs.get("response_type", "code"),
                    "state": qs.get("state", ""),
                    "scope": qs.get("scope", "hub:all"),
                    "code_challenge": qs.get("code_challenge", ""),
                    "code_challenge_method": qs.get("code_challenge_method", "S256"),
                    "resource": qs.get("resource", f"{base}/mcp"),
                },
            )
            self._send_html(200, body)
            return

        if path == "/mcp":
            tok = self._extract_bearer()
            if not self.server.oauth.validate_access_token(tok):
                self._trace("status=401 get_mcp")
                self._send_json(
                    401,
                    {"error": "unauthorized"},
                    {"WWW-Authenticate": f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource"'},
                )
                return
            self._trace("status=405 get_mcp_authed")
            self._send_json(405, {"error": "method_not_allowed", "detail": "Use POST /mcp for Streamable HTTP"}, {"Allow": "POST, DELETE, OPTIONS"})
            return

        self._trace("status=404")
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        base = self._public_base()
        raw = self._read_body()
        te_hdr = str(self.headers.get("Transfer-Encoding") or "")

        if path == "/register":
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                self._trace(f"status=400 invalid_json bytes={len(raw)} te={te_hdr!r}")
                self._send_json(400, {"error": "invalid_client_metadata"})
                return
            uris = body.get("redirect_uris")
            if not isinstance(uris, list) or not uris:
                self._trace(f"status=400 missing_redirect_uris bytes={len(raw)}")
                self._send_json(400, {"error": "invalid_redirect_uri", "error_description": "redirect_uris required"})
                return
            auth_method = str(body.get("token_endpoint_auth_method") or "none")
            res = self.server.oauth.register_client(
                client_name=str(body.get("client_name") or "Remote MCP Client"),
                redirect_uris=uris,
                token_endpoint_auth_method=auth_method,
            )
            self._trace(
                f"status=201 client={res['client_id'][:16]} name={res['client_name']!r} "
                f"auth={res['token_endpoint_auth_method']} uris={len(uris)} bytes={len(raw)} te={te_hdr!r}"
            )
            self._send_json(201, res)
            return

        if path == "/authorize":
            form_raw = raw.decode("utf-8", errors="replace")
            form = {k: v[0] for k, v in urllib.parse.parse_qs(form_raw).items() if v}
            cid = form.get("client_id", "")
            redirect_uri = form.get("redirect_uri", "")
            client = self.server.oauth.get_client(cid)
            if not client or (client["redirectUris"] and redirect_uri not in client["redirectUris"]):
                self._trace(f"status=400 invalid_request client={cid[:16]} bytes={len(raw)}")
                self._send_json(400, {"error": "invalid_request"})
                return
            ok, err_msg = self.server.oauth.verify_pairing_code(form.get("pairing_code", ""))
            if not ok:
                self._trace(f"status=400 pairing_failed client={cid[:16]}")
                cfg = self.server.engine.get_config()
                params = {k: v for k, v in form.items() if k != "pairing_code"}
                self._send_html(
                    400,
                    _render_authorize_html(
                        client_name=client["clientName"],
                        redirect_uri=redirect_uri,
                        permission_level=cfg["permissionLevel"],
                        params=params,
                        error_msg=err_msg,
                    ),
                )
                return
            auth_code = self.server.oauth.create_auth_code(
                client_id=cid,
                redirect_uri=redirect_uri,
                code_challenge=form.get("code_challenge", ""),
                code_challenge_method=form.get("code_challenge_method", "S256"),
                scope=form.get("scope", "hub:all"),
                resource=form.get("resource", f"{base}/mcp"),
            )
            sep = "&" if "?" in redirect_uri else "?"
            q_parts = {"code": auth_code}
            if form.get("state"):
                q_parts["state"] = form["state"]
            location = f"{redirect_uri}{sep}{urllib.parse.urlencode(q_parts)}"
            self._trace(f"status=302 authorize_ok client={cid[:16]} has_state={bool(form.get('state'))}")
            self._send_empty(302, {"Location": location})
            return

        if path == "/token":
            ctype = str(self.headers.get("Content-Type") or "").lower()
            if "application/json" in ctype:
                try:
                    form = json.loads(raw.decode("utf-8")) if raw else {}
                except Exception:
                    form = {}
            else:
                form = {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode("utf-8", errors="replace")).items() if v}

            cid = str(form.get("client_id") or "").strip()
            csec = str(form.get("client_secret") or "").strip()
            auth_hdr = str(self.headers.get("Authorization") or "").strip()
            auth_kind = "none"
            if auth_hdr.lower().startswith("basic "):
                auth_kind = "basic"
                try:
                    decoded = base64.b64decode(auth_hdr[6:].strip()).decode("utf-8")
                    if ":" in decoded:
                        b_cid, b_csec = decoded.split(":", 1)
                        cid = cid or urllib.parse.unquote_plus(b_cid)
                        csec = csec or urllib.parse.unquote_plus(b_csec)
                except Exception:
                    auth_kind = "basic_bad"
            elif csec:
                auth_kind = "post"

            grant_type = str(form.get("grant_type") or "").strip()
            if grant_type == "authorization_code":
                tok_res, err = self.server.oauth.exchange_auth_code(
                    code=str(form.get("code") or ""),
                    client_id=cid,
                    redirect_uri=str(form.get("redirect_uri") or ""),
                    code_verifier=str(form.get("code_verifier") or ""),
                    client_secret=csec,
                )
            elif grant_type == "refresh_token":
                tok_res, err = self.server.oauth.refresh_access_token(
                    refresh_token=str(form.get("refresh_token") or ""),
                    client_id=cid,
                    client_secret=csec,
                )
            else:
                self._trace(f"status=400 unsupported_grant={grant_type!r} auth={auth_kind} bytes={len(raw)} te={te_hdr!r}")
                self._send_json(400, {"error": "unsupported_grant_type"})
                return

            if err or not tok_res:
                self._trace(
                    f"status=400 grant={grant_type} err={err!r} client={cid[:16]} auth={auth_kind} "
                    f"has_verifier={bool(form.get('code_verifier'))} bytes={len(raw)} te={te_hdr!r}"
                )
                self._send_json(400, {"error": err or "invalid_grant"})
                return
            self._trace(f"status=200 grant={grant_type} client={cid[:16]} auth={auth_kind} bytes={len(raw)} te={te_hdr!r}")
            self._send_json(200, tok_res, {"Cache-Control": "no-store", "Pragma": "no-cache"})
            return

        if path == "/revoke":
            form = {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode("utf-8", errors="replace")).items() if v}
            if form.get("token"):
                self.server.oauth.revoke_token(form["token"])
            self._send_json(200, {"ok": True})
            return

        if path == "/mcp":
            tok = self._extract_bearer()
            token_info = self.server.oauth.validate_access_token(tok)
            if not token_info:
                self._trace("status=401")
                self._send_json(
                    401,
                    {"error": "unauthorized"},
                    {"WWW-Authenticate": f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource"'},
                )
                return

            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                self._trace(f"status=400 parse_error bytes={len(raw)}")
                self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                return

            session_id = str(self.headers.get("Mcp-Session-Id") or f"hubs_{uuid.uuid4().hex[:16]}")
            accept_hdr = str(self.headers.get("Accept") or "").lower()
            prefer_sse = ("text/event-stream" in accept_hdr) and ("application/json" not in accept_hdr) and ("*/*" not in accept_hdr)
            te_hdr = str(self.headers.get("Transfer-Encoding") or "")
            if isinstance(payload, list):
                methods = [str(x.get("method") or "") for x in payload if isinstance(x, dict)]
                replies = [r for r in (self._handle_jsonrpc(item, token_info) for item in payload) if r is not None]
                self._trace(f"batch={methods} bytes={len(raw)} te={te_hdr!r} replies={len(replies)}")
                if not replies:
                    self._send_empty(202, {"Mcp-Session-Id": session_id})
                    return
                if prefer_sse:
                    self._send_sse_json(replies, {"Mcp-Session-Id": session_id})
                else:
                    self._send_json(200, replies, {"Mcp-Session-Id": session_id})
                return

            m_name = str(payload.get("method") or "") if isinstance(payload, dict) else ""
            reply = self._handle_jsonrpc(payload, token_info)
            r_bytes = 0 if reply is None else len(json.dumps(reply, ensure_ascii=False).encode("utf-8"))
            self._trace(f"method={m_name!r} bytes={len(raw)} te={te_hdr!r} reply={'none(202)' if reply is None else f'200({r_bytes}B)'}")
            if reply is None:
                self._send_empty(202, {"Mcp-Session-Id": session_id})
                return
            if prefer_sse:
                self._send_sse_json(reply, {"Mcp-Session-Id": session_id})
            else:
                self._send_json(200, reply, {"Mcp-Session-Id": session_id})
            return

        self._send_json(404, {"error": "not_found"})

    def _handle_jsonrpc(self, req: Any, token_info: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(req, dict):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
        req_id = req.get("id")
        method = str(req.get("method") or "")
        params = req.get("params") if isinstance(req.get("params"), dict) else {}

        if method == "notifications/initialized" or (req_id is None and method.startswith("notifications/")):
            return None

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "initialize":
            proto = str(params.get("protocolVersion") or "2025-03-26")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {"listChanged": True}, "resources": {}, "prompts": {}},
                    "serverInfo": {"name": "codex-app-bridge-remote-hub", "version": "3.9.7"},
                    "instructions": "Remote MCP bridge to the user's local Multi-Agent Collaboration Hub (多端协同台) and Windows PC. Use hub_get_status / hub_read_messages to check workspace progress, hub_dispatch_agent to delegate tasks, and pc_* tools when higher permission tiers are enabled.",
                },
            }

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": self.server.engine.list_tools()},
            }

        if method == "resources/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}}

        if method == "resources/templates/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"resourceTemplates": []}}

        if method == "prompts/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}}

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            result = self.server.engine.call_tool(name=tool_name, arguments=tool_args, token_info=token_info)
            return {"jsonrpc": "2.0", "id": req_id, "result": result}

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


# ── Manager Class Used Inside server.py (UI Status / Pairing / Config Control) ─


class RemoteMcpManager:
    """In-process manager used by server.py to expose Remote MCP controls to the UI."""

    def __init__(
        self,
        hub: HubStore,
        *,
        oauth_db_path: Path | str | None = None,
    ) -> None:
        self.hub = hub
        self.oauth = RemoteOAuthStore(oauth_db_path)
        self.engine = RemoteHubToolEngine(hub, self.oauth)
        self._lock = threading.RLock()
        self._health_ts = 0.0
        self._health_cache: dict[str, Any] = {}
        self._health_refreshing = False
        self._public_ts = 0.0
        self._public_ok = False
        self._public_err = ""

    def _probe_url(self, url: str, timeout: float = 1.6, *, bypass_proxy: bool = True) -> tuple[bool, str]:
        req = urllib.request.Request(
            url,
            headers={"Accept": "application/json", "User-Agent": "codex-app-bridge/3.9"},
            method="GET",
        )
        opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if bypass_proxy
            else urllib.request.build_opener()
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                status = int(getattr(resp, "status", 200))
                if 200 <= status < 300:
                    return True, ""
                return False, f"HTTP {status}"
        except urllib.error.HTTPError as exc:
            return False, f"HTTP {exc.code}"
        except Exception as exc:
            return False, str(exc)[:180]

    def _probe_net_health(self, cfg: dict[str, Any], *, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        local_ok, local_err = self._probe_url(f"{cfg['localUrl']}/health", timeout=1.0, bypass_proxy=True)
        pub_ok = False
        pub_err = ""
        if cfg["publicUrl"]:
            with self._lock:
                pub_fresh = (not force) and self._public_ts > 0 and (now - self._public_ts) < 45.0
                if pub_fresh:
                    pub_ok, pub_err = self._public_ok, self._public_err
            if not pub_fresh:
                pub_ok, pub_err = self._probe_url(f"{cfg['publicUrl']}/health", timeout=2.2, bypass_proxy=True)
                if not pub_ok:
                    pub_ok2, pub_err2 = self._probe_url(f"{cfg['publicUrl']}/health", timeout=2.0, bypass_proxy=False)
                    if pub_ok2:
                        pub_ok, pub_err = pub_ok2, pub_err2
                with self._lock:
                    self._public_ts = time.monotonic()
                    self._public_ok = pub_ok
                    self._public_err = pub_err
        cached_net = {
            "localOnline": local_ok,
            "localError": local_err,
            "publicOnline": pub_ok,
            "publicError": pub_err,
        }
        with self._lock:
            self._health_cache = dict(cached_net)
            self._health_ts = time.monotonic()
            self._health_refreshing = False
        return cached_net

    def get_status(self, *, force: bool = False) -> dict[str, Any]:
        cfg = self.engine.get_config()
        pairing = self.oauth.get_pairing_state(force_rotate=False)
        clients = self.oauth.list_clients()
        pending_approvals = self.oauth.list_pending_approvals()
        recent_audit = self.oauth.list_audit(limit=8)

        now = time.monotonic()
        with self._lock:
            has_cache = bool(self._health_cache)
            age = now - self._health_ts
            refreshing = self._health_refreshing
            cached_net = dict(self._health_cache) if has_cache and not force else None

        if cached_net is not None:
            if age >= 15.0 and not refreshing:
                with self._lock:
                    if not self._health_refreshing:
                        self._health_refreshing = True
                        threading.Thread(
                            target=self._probe_net_health,
                            args=(dict(cfg),),
                            kwargs={"force": False},
                            name="remote-mcp-health-refresh",
                            daemon=True,
                        ).start()
        else:
            cached_net = self._probe_net_health(cfg, force=force)

        return {
            **cfg,
            **cached_net,
            "ready": bool(cfg["enabled"] and cached_net["localOnline"] and not cfg["emergencyStop"]),
            "pairing": pairing,
            "clients": clients,
            "clientsCount": len(clients),
            "pendingApprovals": pending_approvals,
            "recentAudit": recent_audit,
        }

    def update_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        if hasattr(self.hub, "set_remote_mcp_config"):
            self.hub.set_remote_mcp_config(updates)
        with self._lock:
            self._health_ts = 0.0
            self._public_ts = 0.0
        return self.get_status(force=True)

    def rotate_pairing_code(self) -> dict[str, Any]:
        self.oauth.get_pairing_state(force_rotate=True)
        return self.get_status(force=False)

    def revoke_client(self, client_id: str) -> dict[str, Any]:
        self.oauth.revoke_client(client_id)
        return self.get_status(force=False)

    def toggle_emergency_stop(self, active: bool) -> dict[str, Any]:
        return self.update_config({"emergencyStop": bool(active)})

    def resolve_approval(self, approval_id: str, *, allow: bool, note: str = "") -> dict[str, Any]:
        rec = self.oauth.resolve_approval(approval_id, allow=allow, note=note)
        return {"ok": rec is not None, "approval": rec, "status": self.get_status(force=False)}

    def list_pending_approvals(self) -> list[dict[str, Any]]:
        return self.oauth.list_pending_approvals()


def run_server(
    *,
    host: str = "127.0.0.1",
    port: int = DEFAULT_REMOTE_PORT,
    hub_db: Path | str | None = None,
    oauth_db: Path | str | None = None,
) -> None:
    hub = HubStore(Path(hub_db) if hub_db else DEFAULT_DB_PATH)
    oauth = RemoteOAuthStore(oauth_db)
    engine = RemoteHubToolEngine(hub, oauth)
    srv = RemoteHubMcpHTTPServer((host, int(port)), hub=hub, oauth_store=oauth, engine=engine)
    print(f"[remote-hub-mcp] listening on http://{host}:{port}/mcp (db={hub.db_path})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        engine.deskuse.close()
        srv.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Codex App Bridge Unified Remote Hub MCP Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=DEFAULT_REMOTE_PORT)
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH))
    parser.add_argument("--oauth-db", default=str(DEFAULT_OAUTH_DB_PATH))
    args = parser.parse_args()
    run_server(host=args.host, port=args.port, hub_db=args.db, oauth_db=args.oauth_db)


if __name__ == "__main__":
    main()
