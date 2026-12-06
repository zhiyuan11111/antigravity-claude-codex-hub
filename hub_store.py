#!/usr/bin/env python3
"""Shared SQLite WAL store for Antigravity + Claude Desktop + Codex collaboration."""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any
import uuid


DEFAULT_DB_PATH = (
    Path.home()
    / ".gemini"
    / "antigravity"
    / "plugin_data"
    / "codex-app-bridge"
    / "hub.sqlite3"
)
DEFAULT_ROOM_ID = "default"
DEFAULT_CWD = os.environ.get("CODEX_HUB_DEFAULT_CWD", "").strip() or os.getcwd()
DEFAULT_AG_MODEL = "gemini-4-neon-high"
VALID_PIPELINE_MODES = {"free", "plan_then_exec", "auto_relay", "plan_then_ag", "auto_relay_ag"}
VALID_TARGETS = {"antigravity", "claude", "codex"}
VALID_AG_ORCH_MODES = {"auto_orchestrate", "confirm_before_dispatch"}
VALID_AG_PERM_MODES = {"readonly_commander", "full_access"}
VALID_AG_ENGINES = {"ide_chat", "agy_cli"}
VALID_AG_EXECUTORS = {"codex", "claude", "auto"}
VALID_CLAUDE_ENGINES = {"desktop", "cli"}
VALID_CLAUDE_PERM_MODES = {"readonly_plan", "full_access"}
VALID_WAKE_MODES = {"auto", "manual"}
VALID_VIEW_MODES = {"collab", "bridge", "claude", "rollout"}
VALID_EFFORTS = {"", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}


def ide_wake_marker(wake_id: str) -> str:
    return f"[hub-wake:{wake_id}]"


def now_ms() -> int:
    return int(time.time() * 1000)


def estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    rest = len(text) - cjk
    return max(1, int(round(cjk * 0.72 + rest / 3.6)))


_FENCE_RE = re.compile(r"```[\s\S]*?```", re.MULTILINE)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_MENTION_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])@(antigravity|ag|总指挥|claude|codex)(?![A-Za-z0-9_.-])",
    re.IGNORECASE,
)


def extract_mentions(text: str, *, exclude_sender: str = "") -> list[str]:
    """Extract canonical agent targets ('antigravity'|'claude'|'codex') mentioned via @tag outside code blocks."""
    if not text:
        return []
    cleaned = _FENCE_RE.sub(" ", text)
    cleaned = _INLINE_CODE_RE.sub(" ", cleaned)
    ex = (exclude_sender or "").strip().lower()
    if ex in ("ag", "antigravity_director"):
        ex = "antigravity"
    seen: set[str] = set()
    out: list[str] = []
    for m in _MENTION_RE.finditer(cleaned):
        raw = m.group(1).lower()
        if raw in ("ag", "antigravity", "总指挥"):
            canon = "antigravity"
        elif raw == "claude":
            canon = "claude"
        elif raw == "codex":
            canon = "codex"
        else:
            continue
        if canon == ex or canon in seen:
            continue
        seen.add(canon)
        out.append(canon)
    return out


class HubStore:
    """Process-safe SQLite WAL backend shared by Antigravity and Claude Desktop MCPs."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        env_path = os.environ.get("COLLAB_HUB_DB")
        self.db_path = Path(db_path or env_path or DEFAULT_DB_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_db(self) -> None:
        with closing(self._connect()) as conn, conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS rooms (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    cwd TEXT NOT NULL DEFAULT '',
                    codex_thread_id TEXT NOT NULL DEFAULT '',
                    pipeline_mode TEXT NOT NULL DEFAULT 'plan_then_exec',
                    wake_mode TEXT NOT NULL DEFAULT 'auto',
                    claude_standby_until_ms INTEGER NOT NULL DEFAULT 0,
                    created_at_ms INTEGER NOT NULL,
                    updated_at_ms INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    room_id TEXT NOT NULL,
                    target TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    context_files_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL,
                    result_text TEXT NOT NULL DEFAULT '',
                    handoff_prompt TEXT NOT NULL DEFAULT '',
                    handoff_status TEXT NOT NULL DEFAULT 'none',
                    claim_token TEXT NOT NULL DEFAULT '',
                    created_at_ms INTEGER NOT NULL,
                    updated_at_ms INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    sender_name TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    meta TEXT NOT NULL DEFAULT '',
                    text TEXT NOT NULL,
                    task_id TEXT,
                    ts_ms INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS codex_turn_owners (
                    thread_id TEXT NOT NULL,
                    turn_id TEXT NOT NULL,
                    room_id TEXT NOT NULL,
                    PRIMARY KEY(thread_id, turn_id)
                );

                CREATE INDEX IF NOT EXISTS idx_tasks_room_status
                    ON tasks(room_id, target, status, created_at_ms);
                CREATE INDEX IF NOT EXISTS idx_tasks_handoff
                    ON tasks(handoff_status, updated_at_ms);
                CREATE INDEX IF NOT EXISTS idx_messages_room_seq
                    ON messages(room_id, seq);

                CREATE TABLE IF NOT EXISTS runtime_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    claude_alive_until_ms INTEGER NOT NULL DEFAULT 0,
                    claude_pid INTEGER NOT NULL DEFAULT 0,
                    claude_window_state TEXT NOT NULL DEFAULT 'offline',
                    claude_window_title TEXT NOT NULL DEFAULT '',
                    updated_at_ms INTEGER NOT NULL DEFAULT 0
                );
                INSERT OR IGNORE INTO runtime_state
                    (id, claude_alive_until_ms, claude_pid, claude_window_state, claude_window_title, updated_at_ms)
                VALUES (1, 0, 0, 'offline', '', 0);

                CREATE TABLE IF NOT EXISTS token_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL,
                    task_id TEXT NOT NULL DEFAULT '',
                    provider TEXT NOT NULL DEFAULT 'claude',
                    model TEXT NOT NULL DEFAULT 'Claude Sonnet 5.5',
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    cached_input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    tok_per_sec REAL NOT NULL DEFAULT 0.0,
                    ts_ms INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_token_ledger_ts ON token_ledger(ts_ms);
                CREATE INDEX IF NOT EXISTS idx_token_ledger_room ON token_ledger(room_id, ts_ms);

                CREATE TABLE IF NOT EXISTS ag_sessions (
                    conversation_id TEXT PRIMARY KEY,
                    room_id TEXT NOT NULL DEFAULT 'default',
                    title TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT 'gemini-4-neon-high',
                    cwd TEXT NOT NULL DEFAULT '',
                    created_at_ms INTEGER NOT NULL,
                    updated_at_ms INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_ag_sessions_updated ON ag_sessions(updated_at_ms DESC);

                CREATE TABLE IF NOT EXISTS wake_events (
                    id TEXT PRIMARY KEY,
                    room_id TEXT NOT NULL,
                    source_agent TEXT NOT NULL,
                    target_agent TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT 'task_completed',
                    dedup_key TEXT NOT NULL DEFAULT '',
                    task_id TEXT NOT NULL DEFAULT '',
                    msg_seq INTEGER NOT NULL DEFAULT 0,
                    summary_text TEXT NOT NULL DEFAULT '',
                    target_ide_conversation_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'queued',
                    created_at_ms INTEGER NOT NULL,
                    updated_at_ms INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_wake_events_status ON wake_events(status, created_at_ms);
                CREATE INDEX IF NOT EXISTS idx_wake_events_room ON wake_events(room_id, status);
                """
            )
            conn.execute("BEGIN IMMEDIATE")
            for table, column in (("tasks", "claim_token"), ("wake_events", "target_ide_conversation_id")):
                if column not in {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            existing_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(rooms)").fetchall()
            }
            migrations = [
                ("default_target", "TEXT NOT NULL DEFAULT 'antigravity'"),
                ("codex_model", "TEXT NOT NULL DEFAULT ''"),
                ("codex_effort", "TEXT NOT NULL DEFAULT ''"),
                ("view_mode", "TEXT NOT NULL DEFAULT 'collab'"),
                ("claude_model", "TEXT NOT NULL DEFAULT ''"),
                ("claude_effort", "TEXT NOT NULL DEFAULT ''"),
                ("time_zone_mode", "TEXT NOT NULL DEFAULT 'utc8'"),
                ("codex_approval_policy", "TEXT NOT NULL DEFAULT ''"),
                ("codex_sandbox", "TEXT NOT NULL DEFAULT ''"),
                ("ag_conversation_id", "TEXT NOT NULL DEFAULT ''"),
                ("ag_model", "TEXT NOT NULL DEFAULT 'gemini-4-neon-high'"),
                ("ag_effort", "TEXT NOT NULL DEFAULT ''"),
                ("ag_orchestrate_mode", "TEXT NOT NULL DEFAULT 'auto_orchestrate'"),
                ("ag_perm_mode", "TEXT NOT NULL DEFAULT 'readonly_commander'"),
                ("ag_context_tokens", "INTEGER NOT NULL DEFAULT 0"),
                ("ag_v2_migrated", "INTEGER NOT NULL DEFAULT 0"),
                ("ag_engine", "TEXT NOT NULL DEFAULT 'ide_chat'"),
                ("ag_ide_conversation_id", "TEXT NOT NULL DEFAULT ''"),
                ("ag_executor", "TEXT NOT NULL DEFAULT 'codex'"),
                ("claude_engine", "TEXT NOT NULL DEFAULT 'desktop'"),
                ("claude_perm_mode", "TEXT NOT NULL DEFAULT 'readonly_plan'"),
                ("claude_cli_session_id", "TEXT NOT NULL DEFAULT ''"),
                ("tab_open", "INTEGER NOT NULL DEFAULT 1"),
                ("auto_mention_ag_on_codex_done", "INTEGER NOT NULL DEFAULT 0"),
                ("max_relay_hops", "INTEGER NOT NULL DEFAULT 8"),
                ("relay_hop_count", "INTEGER NOT NULL DEFAULT 0"),
            ]
            for col_name, col_def in migrations:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE rooms ADD COLUMN {col_name} {col_def}")

            rt_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(runtime_state)").fetchall()
            }
            for col_name, col_def in (
                ("claude_active_model", "TEXT NOT NULL DEFAULT ''"),
                ("claude_active_effort", "TEXT NOT NULL DEFAULT ''"),
                ("claude_quota_json", "TEXT NOT NULL DEFAULT ''"),
                ("ui_bridge_alive_until_ms", "INTEGER NOT NULL DEFAULT 0"),
                ("ui_bridge_pid", "INTEGER NOT NULL DEFAULT 0"),
                ("last_active_room_id", "TEXT NOT NULL DEFAULT ''"),
                ("persona_style", "TEXT NOT NULL DEFAULT 'anime'"),
                ("persona_watermark", "INTEGER NOT NULL DEFAULT 1"),
            ):
                if col_name not in rt_cols:
                    conn.execute(f"ALTER TABLE runtime_state ADD COLUMN {col_name} {col_def}")
            ts = now_ms()
            conn.execute(
                """
                INSERT OR IGNORE INTO rooms
                    (id, name, cwd, codex_thread_id, pipeline_mode, wake_mode,
                     default_target, ag_model, ag_orchestrate_mode, ag_perm_mode, ag_v2_migrated,
                     claude_standby_until_ms, created_at_ms, updated_at_ms)
                VALUES (?, ?, ?, '', 'plan_then_exec', 'auto', 'antigravity', ?, 'auto_orchestrate', 'readonly_commander', 1, 0, ?, ?)
                """,
                (DEFAULT_ROOM_ID, "默认协同频道", DEFAULT_CWD, DEFAULT_AG_MODEL, ts, ts),
            )
            conn.execute(
                """
                UPDATE rooms
                SET default_target = 'antigravity',
                    ag_model = CASE WHEN ag_model = '' THEN ? ELSE ag_model END,
                    ag_orchestrate_mode = CASE WHEN ag_orchestrate_mode = '' THEN 'auto_orchestrate' ELSE ag_orchestrate_mode END,
                    ag_perm_mode = CASE WHEN ag_perm_mode = '' THEN 'readonly_commander' ELSE ag_perm_mode END,
                    ag_v2_migrated = 1
                WHERE ag_v2_migrated = 0
                """,
                (DEFAULT_AG_MODEL,),
            )

    @staticmethod
    def _row_to_room(row: sqlite3.Row) -> dict[str, Any]:
        keys = set(row.keys())
        return {
            "id": row["id"],
            "name": row["name"],
            "cwd": row["cwd"],
            "codexThreadId": row["codex_thread_id"],
            "pipelineMode": row["pipeline_mode"],
            "wakeMode": row["wake_mode"],
            "defaultTarget": row["default_target"] if "default_target" in keys and row["default_target"] else "antigravity",
            "codexModel": row["codex_model"] if "codex_model" in keys else "",
            "codexEffort": row["codex_effort"] if "codex_effort" in keys else "",
            "claudeModel": row["claude_model"] if "claude_model" in keys else "",
            "claudeEffort": row["claude_effort"] if "claude_effort" in keys else "",
            "agConversationId": row["ag_conversation_id"] if "ag_conversation_id" in keys else "",
            "agModel": (row["ag_model"] if "ag_model" in keys and row["ag_model"] else DEFAULT_AG_MODEL),
            "agEffort": row["ag_effort"] if "ag_effort" in keys else "",
            "agOrchestrateMode": (
                row["ag_orchestrate_mode"]
                if "ag_orchestrate_mode" in keys and row["ag_orchestrate_mode"]
                else "auto_orchestrate"
            ),
            "agPermMode": (
                row["ag_perm_mode"]
                if "ag_perm_mode" in keys and row["ag_perm_mode"]
                else "readonly_commander"
            ),
            "agContextTokens": int(row["ag_context_tokens"]) if "ag_context_tokens" in keys else 0,
            "agEngine": (
                row["ag_engine"]
                if "ag_engine" in keys and row["ag_engine"] in VALID_AG_ENGINES
                else "ide_chat"
            ),
            "agIdeConversationId": row["ag_ide_conversation_id"] if "ag_ide_conversation_id" in keys else "",
            "agExecutor": (
                row["ag_executor"]
                if "ag_executor" in keys and row["ag_executor"] in VALID_AG_EXECUTORS
                else "codex"
            ),
            "claudeEngine": (
                row["claude_engine"]
                if "claude_engine" in keys and row["claude_engine"] in VALID_CLAUDE_ENGINES
                else "desktop"
            ),
            "claudePermMode": (
                row["claude_perm_mode"]
                if "claude_perm_mode" in keys and row["claude_perm_mode"] in VALID_CLAUDE_PERM_MODES
                else "readonly_plan"
            ),
            "claudeCliSessionId": row["claude_cli_session_id"] if "claude_cli_session_id" in keys else "",
            "tabOpen": bool(row["tab_open"]) if "tab_open" in keys else True,
            "autoMentionAgOnCodexDone": bool(row["auto_mention_ag_on_codex_done"]) if "auto_mention_ag_on_codex_done" in keys else False,
            "maxRelayHops": int(row["max_relay_hops"]) if "max_relay_hops" in keys else 8,
            "relayHopCount": int(row["relay_hop_count"]) if "relay_hop_count" in keys else 0,
            "viewMode": row["view_mode"] if "view_mode" in keys else "collab",
            "timeZoneMode": row["time_zone_mode"] if "time_zone_mode" in keys and row["time_zone_mode"] else "utc8",
            "codexApprovalPolicy": row["codex_approval_policy"] if "codex_approval_policy" in keys else "",
            "codexSandbox": row["codex_sandbox"] if "codex_sandbox" in keys else "",
            "claudeStandbyUntilMs": row["claude_standby_until_ms"],
            "createdAtMs": row["created_at_ms"],
            "updatedAtMs": row["updated_at_ms"],
        }

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> dict[str, Any]:
        try:
            ctx_files = json.loads(row["context_files_json"] or "[]")
        except json.JSONDecodeError:
            ctx_files = []
        return {
            "id": row["id"],
            "roomId": row["room_id"],
            "target": row["target"],
            "kind": row["kind"],
            "sender": row["sender"],
            "prompt": row["prompt"],
            "contextFiles": ctx_files if isinstance(ctx_files, list) else [],
            "status": row["status"],
            "resultText": row["result_text"],
            "handoffPrompt": row["handoff_prompt"],
            "handoffStatus": row["handoff_status"],
            "createdAtMs": row["created_at_ms"],
            "updatedAtMs": row["updated_at_ms"],
        }

    @staticmethod
    def _row_to_message(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "seq": row["seq"],
            "roomId": row["room_id"],
            "sender": row["sender"],
            "senderName": row["sender_name"],
            "kind": row["kind"],
            "title": row["title"],
            "meta": row["meta"],
            "text": row["text"],
            "taskId": row["task_id"],
            "tsMs": row["ts_ms"],
        }

    def get_or_create_room(self, room_id: str = DEFAULT_ROOM_ID, cwd: str | None = None) -> dict[str, Any]:
        rid = (room_id or DEFAULT_ROOM_ID).strip() or DEFAULT_ROOM_ID
        ts = now_ms()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM rooms WHERE id = ?", (rid,)).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO rooms
                        (id, name, cwd, codex_thread_id, pipeline_mode, wake_mode,
                         default_target, ag_model, ag_orchestrate_mode, ag_perm_mode, ag_v2_migrated,
                         claude_standby_until_ms, created_at_ms, updated_at_ms)
                    VALUES (?, ?, ?, '', 'plan_then_exec', 'auto', 'antigravity', ?, 'auto_orchestrate', 'readonly_commander', 1, 0, ?, ?)
                    """,
                    (rid, f"频道 {rid}", cwd or DEFAULT_CWD, DEFAULT_AG_MODEL, ts, ts),
                )
                row = conn.execute("SELECT * FROM rooms WHERE id = ?", (rid,)).fetchone()
            elif cwd and not row["cwd"]:
                conn.execute("UPDATE rooms SET cwd = ?, updated_at_ms = ? WHERE id = ?", (cwd, ts, rid))
                row = conn.execute("SELECT * FROM rooms WHERE id = ?", (rid,)).fetchone()
            return self._row_to_room(row)

    def get_room(self, room_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
            return self._row_to_room(row) if row else None

    def find_room_by_codex_thread(self, thread_id: str) -> dict[str, Any] | None:
        if not thread_id:
            return None
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM rooms WHERE codex_thread_id = ? ORDER BY updated_at_ms DESC LIMIT 1",
                (thread_id,),
            ).fetchone()
            return self._row_to_room(row) if row else None

    def record_codex_turn_room(self, thread_id: str, turn_id: str, room_id: str) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO codex_turn_owners (thread_id, turn_id, room_id) VALUES (?, ?, ?)",
                (thread_id, turn_id, room_id),
            )

    def get_codex_turn_room(self, thread_id: str, turn_id: str) -> str | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT room_id FROM codex_turn_owners WHERE thread_id = ? AND turn_id = ?", (thread_id, turn_id),
            ).fetchone()
            return str(row["room_id"]) if row else None

    def find_room_by_ide_conversation(self, conv_id: str) -> dict[str, Any] | None:
        if not conv_id:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM rooms WHERE ag_ide_conversation_id = ? ORDER BY updated_at_ms DESC LIMIT 1",
                (conv_id,),
            ).fetchone()
            return self._row_to_room(row) if row else None

    def update_room(self, room_id: str = DEFAULT_ROOM_ID, **fields: Any) -> dict[str, Any]:
        self.get_or_create_room(room_id)
        col_map = {
            "name": "name",
            "cwd": "cwd",
            "codex_thread_id": "codex_thread_id",
            "codexThreadId": "codex_thread_id",
            "pipeline_mode": "pipeline_mode",
            "pipelineMode": "pipeline_mode",
            "wake_mode": "wake_mode",
            "wakeMode": "wake_mode",
            "default_target": "default_target",
            "defaultTarget": "default_target",
            "codex_model": "codex_model",
            "codexModel": "codex_model",
            "codex_effort": "codex_effort",
            "codexEffort": "codex_effort",
            "claude_model": "claude_model",
            "claudeModel": "claude_model",
            "claude_effort": "claude_effort",
            "claudeEffort": "claude_effort",
            "ag_conversation_id": "ag_conversation_id",
            "agConversationId": "ag_conversation_id",
            "ag_model": "ag_model",
            "agModel": "ag_model",
            "ag_effort": "ag_effort",
            "agEffort": "ag_effort",
            "ag_orchestrate_mode": "ag_orchestrate_mode",
            "agOrchestrateMode": "ag_orchestrate_mode",
            "ag_perm_mode": "ag_perm_mode",
            "agPermMode": "ag_perm_mode",
            "ag_context_tokens": "ag_context_tokens",
            "agContextTokens": "ag_context_tokens",
            "ag_engine": "ag_engine",
            "agEngine": "ag_engine",
            "ag_ide_conversation_id": "ag_ide_conversation_id",
            "agIdeConversationId": "ag_ide_conversation_id",
            "ag_executor": "ag_executor",
            "agExecutor": "ag_executor",
            "claude_engine": "claude_engine",
            "claudeEngine": "claude_engine",
            "claude_perm_mode": "claude_perm_mode",
            "claudePermMode": "claude_perm_mode",
            "claude_cli_session_id": "claude_cli_session_id",
            "claudeCliSessionId": "claude_cli_session_id",
            "tab_open": "tab_open",
            "tabOpen": "tab_open",
            "auto_mention_ag_on_codex_done": "auto_mention_ag_on_codex_done",
            "autoMentionAgOnCodexDone": "auto_mention_ag_on_codex_done",
            "max_relay_hops": "max_relay_hops",
            "maxRelayHops": "max_relay_hops",
            "relay_hop_count": "relay_hop_count",
            "relayHopCount": "relay_hop_count",
            "view_mode": "view_mode",
            "viewMode": "view_mode",
            "time_zone_mode": "time_zone_mode",
            "timeZoneMode": "time_zone_mode",
            "codex_approval_policy": "codex_approval_policy",
            "codexApprovalPolicy": "codex_approval_policy",
            "codex_sandbox": "codex_sandbox",
            "codexSandbox": "codex_sandbox",
        }
        updates: list[str] = []
        values: list[Any] = []
        for key, val in fields.items():
            if val is None or key not in col_map:
                continue
            col = col_map[key]
            if col == "pipeline_mode" and val not in VALID_PIPELINE_MODES:
                raise ValueError(f"Invalid pipelineMode: {val!r}")
            if col == "default_target" and val not in VALID_TARGETS:
                raise ValueError(f"Invalid defaultTarget: {val!r}")
            if col == "ag_orchestrate_mode" and val not in VALID_AG_ORCH_MODES:
                raise ValueError(f"Invalid agOrchestrateMode: {val!r}")
            if col == "ag_perm_mode" and val not in VALID_AG_PERM_MODES:
                raise ValueError(f"Invalid agPermMode: {val!r}")
            if col == "ag_engine" and val not in VALID_AG_ENGINES:
                raise ValueError(f"Invalid agEngine: {val!r}")
            if col == "ag_executor" and val not in VALID_AG_EXECUTORS:
                raise ValueError(f"Invalid agExecutor: {val!r}")
            if col == "claude_engine" and val not in VALID_CLAUDE_ENGINES:
                raise ValueError(f"Invalid claudeEngine: {val!r}")
            if col == "claude_perm_mode" and val not in VALID_CLAUDE_PERM_MODES:
                raise ValueError(f"Invalid claudePermMode: {val!r}")
            if col == "wake_mode" and val not in VALID_WAKE_MODES:
                raise ValueError(f"Invalid wakeMode: {val!r}")
            if col == "view_mode" and val not in VALID_VIEW_MODES:
                raise ValueError(f"Invalid viewMode: {val!r}")
            if col == "time_zone_mode":
                val = str(val).strip().lower()
                if val not in ("utc8", "local"):
                    raise ValueError(f"Invalid timeZoneMode: {val!r}")
            if col in ("codex_effort", "ag_effort"):
                val = str(val).strip().lower()
                if val not in VALID_EFFORTS:
                    raise ValueError(f"Invalid {col}: {val!r}")
            if col == "ag_model":
                val = str(val).strip() or DEFAULT_AG_MODEL
            if col == "ag_context_tokens":
                val = max(0, int(val))
            if col in ("tab_open", "auto_mention_ag_on_codex_done"):
                val = 1 if bool(val) else 0
            if col in ("max_relay_hops", "relay_hop_count"):
                val = max(0, int(val))
            if col in (
                "codex_model",
                "claude_model",
                "claude_effort",
                "codex_approval_policy",
                "codex_sandbox",
                "ag_conversation_id",
                "ag_ide_conversation_id",
                "claude_cli_session_id",
            ):
                val = str(val).strip()
            updates.append(f"{col} = ?")
            values.append(val)
        ts = now_ms()
        tracks_ide_binding = "ag_ide_conversation_id = ?" in updates or "ag_engine = ?" in updates
        with closing(self._connect()) as conn, conn:
            previous = None
            if tracks_ide_binding:
                conn.execute("BEGIN IMMEDIATE")
                previous = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
            if updates:
                updates.append("updated_at_ms = ?")
                conn.execute(f"UPDATE rooms SET {', '.join(updates)} WHERE id = ?", (*values, ts, room_id))
            row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
            if previous and (
                previous["ag_ide_conversation_id"] != row["ag_ide_conversation_id"]
                or previous["ag_engine"] != row["ag_engine"]
            ):
                conn.execute(
                    """
                    UPDATE wake_events SET status = 'superseded', updated_at_ms = ?
                    WHERE room_id = ? AND target_agent = 'antigravity'
                      AND status IN ('queued', 'paused_hop_limit', 'dispatching_ide', 'awaiting_ide_host')
                      AND (target_ide_conversation_id != '' OR ? = 'ide_chat'
                           OR status IN ('dispatching_ide', 'awaiting_ide_host'))
                    """,
                    (ts, room_id, previous["ag_engine"]),
                )
            return self._row_to_room(row)

    def set_codex_room_permissions(
        self, room_id: str, thread_id: str, approval: str, sandbox: str,
    ) -> dict[str, Any]:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            changed = conn.execute(
                """
                UPDATE rooms SET codex_approval_policy = ?, codex_sandbox = ?, updated_at_ms = ?
                WHERE id = ? AND codex_thread_id = ?
                """,
                (approval, sandbox, now_ms(), room_id, thread_id),
            ).rowcount
            if not changed:
                raise ValueError("Room Codex binding changed while applying permissions")
            row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
            return self._row_to_room(row)

    def list_rooms(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM rooms ORDER BY created_at_ms ASC, id ASC").fetchall()
            return [self._row_to_room(r) for r in rows]

    def set_room_tab_open(self, room_id: str, tab_open: bool) -> list[dict[str, Any]]:
        self.get_or_create_room(room_id)
        ts = now_ms()
        with self._connect() as conn:
            if not tab_open:
                open_cnt = int(
                    conn.execute("SELECT COUNT(*) FROM rooms WHERE tab_open = 1 AND id != ?", (room_id,)).fetchone()[0]
                )
                if open_cnt < 1:
                    # Keep at least one visible tab at all times
                    return self.list_rooms()
            conn.execute(
                "UPDATE rooms SET tab_open = ?, updated_at_ms = ? WHERE id = ?",
                (1 if tab_open else 0, ts, room_id),
            )
        return self.list_rooms()

    def get_rooms_summary_meta(self) -> dict[str, dict[str, Any]]:
        """Fast single-connection aggregate of latest msg seq & active/approval task flags per room."""
        out: dict[str, dict[str, Any]] = {}
        with self._connect() as conn:
            for r in conn.execute("SELECT id FROM rooms").fetchall():
                out[r["id"]] = {
                    "latestSeq": 0,
                    "hasActiveClaude": False,
                    "activeClaudeStartedAtMs": 0,
                    "hasPendingApproval": False,
                }
            for r in conn.execute("SELECT room_id, MAX(seq) AS max_seq FROM messages GROUP BY room_id").fetchall():
                rid = r["room_id"]
                if rid in out:
                    out[rid]["latestSeq"] = int(r["max_seq"] or 0)
            for r in conn.execute(
                """
                SELECT room_id, target, status, handoff_status, created_at_ms
                FROM tasks
                WHERE status IN ('pending', 'in_progress', 'awaiting_approval')
                   OR handoff_status IN ('awaiting_approval', 'awaiting_dispatch_approval')
                """
            ).fetchall():
                rid = r["room_id"]
                if rid not in out:
                    continue
                if r["target"] == "claude" and r["status"] in ("pending", "in_progress"):
                    out[rid]["hasActiveClaude"] = True
                    c_ms = int(r["created_at_ms"] or 0)
                    prev_ms = int(out[rid]["activeClaudeStartedAtMs"] or 0)
                    if c_ms > 0 and (prev_ms == 0 or c_ms < prev_ms):
                        out[rid]["activeClaudeStartedAtMs"] = c_ms
                if r["status"] == "awaiting_approval" or r["handoff_status"] in (
                    "awaiting_approval",
                    "awaiting_dispatch_approval",
                ):
                    out[rid]["hasPendingApproval"] = True
        return out

    def create_room(
        self,
        name: str = "",
        cwd: str | None = None,
        base_room_id: str = DEFAULT_ROOM_ID,
        codex_thread_id: str = "",
        ag_conversation_id: str = "",
        ag_engine: str | None = None,
        ag_ide_conversation_id: str = "",
    ) -> dict[str, Any]:
        base = self.get_or_create_room(base_room_id)
        new_id = f"room_{uuid.uuid4().hex[:8]}"
        room_name = name.strip() or f"协同频道 {time.strftime('%m-%d %H:%M')}"
        room_cwd = (cwd or "").strip() or base.get("cwd") or DEFAULT_CWD
        eff_engine = ag_engine if ag_engine in VALID_AG_ENGINES else (base.get("agEngine") or "ide_chat")
        ts = now_ms()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO rooms
                    (id, name, cwd, codex_thread_id, pipeline_mode, wake_mode,
                     default_target, codex_model, codex_effort, claude_model, claude_effort,
                     ag_conversation_id, ag_model, ag_effort, ag_orchestrate_mode, ag_perm_mode,
                     ag_context_tokens, ag_v2_migrated, ag_engine, ag_ide_conversation_id,
                     ag_executor, claude_engine, claude_perm_mode, claude_cli_session_id,
                     view_mode, time_zone_mode, codex_approval_policy, codex_sandbox,
                     claude_standby_until_ms, created_at_ms, updated_at_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 1, ?, ?, ?, ?, ?, '', 'collab', ?, ?, ?, 0, ?, ?)
                """,
                (
                    new_id,
                    room_name,
                    room_cwd,
                    codex_thread_id.strip(),
                    base.get("pipelineMode") or "plan_then_exec",
                    base.get("wakeMode") or "auto",
                    base.get("defaultTarget") or "antigravity",
                    base.get("codexModel") or "",
                    base.get("codexEffort") or "",
                    base.get("claudeModel") or "",
                    base.get("claudeEffort") or "",
                    ag_conversation_id.strip(),
                    base.get("agModel") or DEFAULT_AG_MODEL,
                    base.get("agEffort") or "",
                    base.get("agOrchestrateMode") or "auto_orchestrate",
                    base.get("agPermMode") or "readonly_commander",
                    eff_engine,
                    ag_ide_conversation_id.strip(),
                    base.get("agExecutor") or "codex",
                    base.get("claudeEngine") or "desktop",
                    base.get("claudePermMode") or "readonly_plan",
                    base.get("timeZoneMode") or "utc8",
                    base.get("codexApprovalPolicy") or "",
                    base.get("codexSandbox") or "",
                    ts,
                    ts,
                ),
            )
            row = conn.execute("SELECT * FROM rooms WHERE id = ?", (new_id,)).fetchone()
            return self._row_to_room(row)

    def rename_room(self, room_id: str, new_name: str) -> dict[str, Any]:
        clean = (new_name or "").strip()
        if not clean:
            raise ValueError("Room name cannot be empty")
        self.get_or_create_room(room_id)
        ts = now_ms()
        with self._connect() as conn:
            conn.execute(
                "UPDATE rooms SET name = ?, updated_at_ms = ? WHERE id = ?",
                (clean[:80], ts, room_id),
            )
            row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
            return self._row_to_room(row)

    def clear_room_messages(self, room_id: str) -> int:
        self.get_or_create_room(room_id)
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM messages WHERE room_id = ?", (room_id,))
            conn.execute("UPDATE rooms SET updated_at_ms = ? WHERE id = ?", (now_ms(), room_id))
            return int(cur.rowcount or 0)

    def delete_room(self, room_id: str) -> str:
        rid = (room_id or "").strip()
        if not rid or rid == DEFAULT_ROOM_ID:
            with self._connect() as conn:
                conn.execute("DELETE FROM messages WHERE room_id = ?", (DEFAULT_ROOM_ID,))
                conn.execute("DELETE FROM tasks WHERE room_id = ?", (DEFAULT_ROOM_ID,))
                conn.execute(
                    "UPDATE rooms SET name = ?, updated_at_ms = ? WHERE id = ?",
                    ("默认协同频道", now_ms(), DEFAULT_ROOM_ID),
                )
            return DEFAULT_ROOM_ID
        with self._connect() as conn:
            conn.execute("DELETE FROM messages WHERE room_id = ?", (rid,))
            conn.execute("DELETE FROM tasks WHERE room_id = ?", (rid,))
            conn.execute("DELETE FROM rooms WHERE id = ?", (rid,))
        return DEFAULT_ROOM_ID

    def delete_room_for_test(self, room_id: str) -> None:
        if not room_id or room_id == DEFAULT_ROOM_ID:
            return
        with self._connect() as conn:
            conn.execute("DELETE FROM token_ledger WHERE room_id = ?", (room_id,))
            conn.execute("DELETE FROM ag_sessions WHERE room_id = ?", (room_id,))
            conn.execute("DELETE FROM messages WHERE room_id = ?", (room_id,))
            conn.execute("DELETE FROM tasks WHERE room_id = ?", (room_id,))
            conn.execute("DELETE FROM rooms WHERE id = ?", (room_id,))

    def upsert_ag_session(
        self,
        conversation_id: str,
        room_id: str = DEFAULT_ROOM_ID,
        title: str = "",
        model: str = DEFAULT_AG_MODEL,
        cwd: str = "",
    ) -> dict[str, Any]:
        cid = (conversation_id or "").strip()
        if not cid:
            raise ValueError("conversation_id cannot be empty")
        ts = now_ms()
        clean_title = " ".join((title or "").split())[:64]
        clean_model = (model or "").strip() or DEFAULT_AG_MODEL
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO ag_sessions
                    (conversation_id, room_id, title, model, cwd, created_at_ms, updated_at_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(conversation_id) DO UPDATE SET
                    room_id = excluded.room_id,
                    title = CASE WHEN ag_sessions.title != '' THEN ag_sessions.title ELSE excluded.title END,
                    model = excluded.model,
                    cwd = CASE WHEN excluded.cwd != '' THEN excluded.cwd ELSE ag_sessions.cwd END,
                    updated_at_ms = excluded.updated_at_ms
                """,
                (cid, room_id or DEFAULT_ROOM_ID, clean_title, clean_model, cwd or "", ts, ts),
            )
            row = conn.execute("SELECT * FROM ag_sessions WHERE conversation_id = ?", (cid,)).fetchone()
            return {
                "conversationId": row["conversation_id"],
                "roomId": row["room_id"],
                "title": row["title"],
                "model": row["model"],
                "cwd": row["cwd"],
                "createdAtMs": int(row["created_at_ms"]),
                "updatedAtMs": int(row["updated_at_ms"]),
            }

    def list_ag_sessions(self, limit: int = 30) -> list[dict[str, Any]]:
        capped = max(1, min(limit, 100))
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM ag_sessions ORDER BY updated_at_ms DESC LIMIT ?",
                (capped,),
            ).fetchall()
            return [
                {
                    "conversationId": r["conversation_id"],
                    "roomId": r["room_id"],
                    "title": r["title"],
                    "model": r["model"],
                    "cwd": r["cwd"],
                    "createdAtMs": int(r["created_at_ms"]),
                    "updatedAtMs": int(r["updated_at_ms"]),
                }
                for r in rows
            ]

    def get_ui_prefs(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT persona_style, persona_watermark FROM runtime_state WHERE id = 1"
            ).fetchone()
            if row is None:
                return {"personaStyle": "anime", "personaWatermark": True}
            st = str(row["persona_style"] or "anime").strip().lower()
            if st not in ("anime", "minimal"):
                st = "anime"
            wm = bool(int(row["persona_watermark"]) if row["persona_watermark"] is not None else 1)
            return {"personaStyle": st, "personaWatermark": wm}

    def set_ui_prefs(
        self,
        *,
        persona_style: str | None = None,
        persona_watermark: bool | None = None,
    ) -> dict[str, Any]:
        cur = self.get_ui_prefs()
        next_style = cur["personaStyle"]
        next_wm = cur["personaWatermark"]
        if persona_style is not None:
            cand = str(persona_style).strip().lower()
            if cand in ("anime", "minimal"):
                next_style = cand
        if persona_watermark is not None:
            next_wm = bool(persona_watermark)
        with self._connect() as conn:
            conn.execute(
                "UPDATE runtime_state SET persona_style = ?, persona_watermark = ?, updated_at_ms = ? WHERE id = 1",
                (next_style, 1 if next_wm else 0, now_ms()),
            )
        return {"personaStyle": next_style, "personaWatermark": next_wm}

    def get_last_active_room_id(self) -> str:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT last_active_room_id FROM runtime_state WHERE id = 1"
            ).fetchone()
            return str(row["last_active_room_id"] or "").strip() if row else ""

    def set_last_active_room_id(self, room_id: str) -> None:
        rid = (room_id or "").strip()
        if not rid:
            return
        with self._connect() as conn:
            conn.execute(
                "UPDATE runtime_state SET last_active_room_id = ?, updated_at_ms = ? WHERE id = 1",
                (rid, now_ms()),
            )

    def touch_ui_bridge_heartbeat(self, pid: int, ttl_ms: int = 6000) -> None:
        ts = now_ms()
        until = ts + max(2500, int(ttl_ms))
        with self._connect() as conn:
            conn.execute(
                "UPDATE runtime_state SET ui_bridge_alive_until_ms = ?, ui_bridge_pid = ?, updated_at_ms = ? WHERE id = 1",
                (until, int(pid or 0), ts),
            )

    def is_ui_bridge_alive(self, exclude_pid: int | None = None) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT ui_bridge_alive_until_ms, ui_bridge_pid FROM runtime_state WHERE id = 1"
            ).fetchone()
            if row is None:
                return False
            until = int(row["ui_bridge_alive_until_ms"] or 0)
            pid = int(row["ui_bridge_pid"] or 0)
            if until <= now_ms():
                return False
            if exclude_pid is not None and pid == int(exclude_pid):
                return False
            return True

    def touch_claude_heartbeat(
        self,
        pid: int,
        window_state: str,
        window_title: str = "",
        ttl_ms: int = 15000,
        active_model: str | None = None,
        active_effort: str | None = None,
    ) -> None:
        ts = now_ms()
        until = ts + max(5000, ttl_ms)
        state = window_state if window_state in ("visible", "tray", "offline") else "offline"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runtime_state
                    (id, claude_alive_until_ms, claude_pid, claude_window_state, claude_window_title, updated_at_ms)
                VALUES (1, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    claude_alive_until_ms = excluded.claude_alive_until_ms,
                    claude_pid = excluded.claude_pid,
                    claude_window_state = excluded.claude_window_state,
                    claude_window_title = excluded.claude_window_title,
                    updated_at_ms = excluded.updated_at_ms
                """,
                (until, int(pid or 0), state, str(window_title or "")[:160], ts),
            )
            if active_model is not None and active_model.strip():
                conn.execute(
                    "UPDATE runtime_state SET claude_active_model = ? WHERE id = 1",
                    (active_model.strip()[:80],),
                )
            if active_effort is not None and active_effort.strip():
                conn.execute(
                    "UPDATE runtime_state SET claude_active_effort = ? WHERE id = 1",
                    (active_effort.strip()[:40],),
                )

    def get_claude_status(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM runtime_state WHERE id = 1").fetchone()
            if row is None:
                return {
                    "online": False,
                    "pid": 0,
                    "windowState": "offline",
                    "title": "",
                    "activeModel": "",
                    "activeEffort": "",
                    "updatedAtMs": 0,
                }
            keys = set(row.keys())
            alive = int(row["claude_alive_until_ms"]) > now_ms()
            return {
                "online": alive,
                "pid": int(row["claude_pid"]) if alive else 0,
                "windowState": str(row["claude_window_state"]) if alive else "offline",
                "title": str(row["claude_window_title"]) if alive else "",
                "activeModel": str(row["claude_active_model"]) if "claude_active_model" in keys else "",
                "activeEffort": str(row["claude_active_effort"]) if "claude_active_effort" in keys else "",
                "updatedAtMs": int(row["updated_at_ms"]),
            }

    def set_claude_quota(self, quota: dict[str, Any]) -> None:
        if not isinstance(quota, dict) or not quota:
            return
        cur = self.get_claude_quota() or {}
        merged = dict(cur)
        now_sec = int(time.time())
        rl_type = str(quota.get("rateLimitType") or "").strip().lower()
        is_seven_day = "seven" in rl_type or "7d" in rl_type or "week" in rl_type
        new_status = str(quota.get("status") or "").strip().lower()

        old_source = str(cur.get("source") or "").strip().lower()
        new_source = str(quota.get("source") or "").strip().lower()
        is_oauth_incoming = new_source == "oauth_usage"

        old_5h_reset = int(cur.get("fiveHourResetsAt") or (cur.get("resetsAt") if not ("seven" in str(cur.get("rateLimitType") or "").lower()) else 0) or 0)
        new_5h_reset = int(quota.get("fiveHourResetsAt") or (quota.get("resetsAt") if not is_seven_day else 0) or 0)
        has_new_5h_pct = ("fiveHourRemainingPct" in quota) or (not is_seven_day and "remainingPct" in quota)
        if not is_seven_day or is_oauth_incoming:
            window_changed_5h = (new_5h_reset > 0 and old_5h_reset > 0 and abs(new_5h_reset - old_5h_reset) > 60)
            window_expired_5h = (old_5h_reset > 0 and now_sec > old_5h_reset)
            # Only wipe 5h pct on passive "allowed" if previous pct was passive (preserve live oauth_usage on same window!)
            recovered_allowed_5h = (new_status == "allowed" and not has_new_5h_pct and old_source != "oauth_usage")
            if window_changed_5h or window_expired_5h or recovered_allowed_5h:
                for k in ("fiveHourUsedPct", "fiveHourRemainingPct", "fiveHourPctResetsAt", "usedPct", "remainingPct"):
                    merged.pop(k, None)

        old_7d_reset = int(cur.get("sevenDayResetsAt") or 0)
        new_7d_reset = int(quota.get("sevenDayResetsAt") or (quota.get("resetsAt") if is_seven_day else 0) or 0)
        has_new_7d_pct = ("sevenDayRemainingPct" in quota) or (is_seven_day and "remainingPct" in quota)
        if is_seven_day or is_oauth_incoming:
            window_changed_7d = (new_7d_reset > 0 and old_7d_reset > 0 and abs(new_7d_reset - old_7d_reset) > 60)
            window_expired_7d = (old_7d_reset > 0 and now_sec > old_7d_reset)
            recovered_allowed_7d = (new_status == "allowed" and not has_new_7d_pct and old_source != "oauth_usage")
            if window_changed_7d or window_expired_7d or recovered_allowed_7d:
                for k in ("sevenDayUsedPct", "sevenDayRemainingPct", "sevenDayPctResetsAt", "usedPct", "remainingPct"):
                    merged.pop(k, None)

        merged.update(quota)
        # Preserve oauth_usage marker if passive event arrived on the same active window
        if old_source == "oauth_usage" and not new_source and ("fiveHourRemainingPct" in merged or "sevenDayRemainingPct" in merged):
            merged["source"] = "oauth_usage"
        if has_new_5h_pct and new_5h_reset > 0:
            merged["fiveHourPctResetsAt"] = new_5h_reset
        if has_new_7d_pct and new_7d_reset > 0:
            merged["sevenDayPctResetsAt"] = new_7d_reset
        merged["updatedAtMs"] = now_ms()
        with self._connect() as conn:
            conn.execute(
                "UPDATE runtime_state SET claude_quota_json = ? WHERE id = 1",
                (json.dumps(merged, ensure_ascii=False),),
            )

    def get_claude_quota(self) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT claude_quota_json FROM runtime_state WHERE id = 1").fetchone()
            if row is None:
                return None
            raw = str(row["claude_quota_json"] or "").strip()
            if not raw:
                return None
            try:
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    return None
            except Exception:
                return None

        now_sec = int(time.time())
        status = str(parsed.get("status") or "").strip().lower()
        source = str(parsed.get("source") or "").strip().lower()
        r5 = int(parsed.get("fiveHourResetsAt") or 0)
        r7 = int(parsed.get("sevenDayResetsAt") or 0)
        r_gen = int(parsed.get("resetsAt") or 0)

        if r5 > 0 and now_sec > r5:
            for k in ("fiveHourUsedPct", "fiveHourRemainingPct", "fiveHourPctResetsAt", "fiveHourResetsAt"):
                parsed.pop(k, None)
            if r_gen == r5:
                for k in ("usedPct", "remainingPct", "resetsAt"):
                    parsed.pop(k, None)
                if status in ("allowed_warning", "rejected"):
                    parsed["status"] = "allowed"
        elif status == "allowed":
            pct_r5 = int(parsed.get("fiveHourPctResetsAt") or 0)
            rem5 = parsed.get("fiveHourRemainingPct")
            if (pct_r5 > 0 and r5 > 0 and abs(pct_r5 - r5) > 60) or (
                source != "oauth_usage" and isinstance(rem5, (int, float)) and float(rem5) <= 20.0
            ):
                for k in ("fiveHourUsedPct", "fiveHourRemainingPct", "fiveHourPctResetsAt", "usedPct", "remainingPct"):
                    parsed.pop(k, None)

        if r7 > 0 and now_sec > r7:
            for k in ("sevenDayUsedPct", "sevenDayRemainingPct", "sevenDayPctResetsAt", "sevenDayResetsAt"):
                parsed.pop(k, None)
            if r_gen == r7:
                for k in ("usedPct", "remainingPct", "resetsAt"):
                    parsed.pop(k, None)
                if status in ("allowed_warning", "rejected"):
                    parsed["status"] = "allowed"
        elif status == "allowed":
            pct_r7 = int(parsed.get("sevenDayPctResetsAt") or 0)
            rem7 = parsed.get("sevenDayRemainingPct")
            if (pct_r7 > 0 and r7 > 0 and abs(pct_r7 - r7) > 60) or (
                source != "oauth_usage" and isinstance(rem7, (int, float)) and float(rem7) <= 20.0
            ):
                for k in ("sevenDayUsedPct", "sevenDayRemainingPct", "sevenDayPctResetsAt"):
                    parsed.pop(k, None)

        return parsed

    def record_token_ledger(
        self,
        room_id: str,
        task_id: str,
        provider: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        duration_ms: int,
        cached_input_tokens: int = 0,
        ts_ms: int | None = None,
    ) -> dict[str, Any]:
        ts = ts_ms if ts_ms is not None else now_ms()
        inp = max(0, int(input_tokens))
        cached = max(0, min(inp, int(cached_input_tokens)))
        out = max(0, int(output_tokens))
        total = inp + out
        dur = max(1, int(duration_ms))
        rate = round(out / max(0.25, dur / 1000.0), 1)
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO token_ledger
                    (room_id, task_id, provider, model, input_tokens, cached_input_tokens,
                     output_tokens, total_tokens, duration_ms, tok_per_sec, ts_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (room_id or DEFAULT_ROOM_ID, task_id or "", provider or "claude", model or "Claude Sonnet 5.5", inp, cached, out, total, dur, rate, ts),
            )
            return {
                "id": cur.lastrowid,
                "roomId": room_id or DEFAULT_ROOM_ID,
                "taskId": task_id or "",
                "provider": provider or "claude",
                "model": model or "Claude Sonnet 5.5",
                "inputTokens": inp,
                "cachedInputTokens": cached,
                "outputTokens": out,
                "totalTokens": total,
                "durationMs": dur,
                "tokPerSec": rate,
                "tsMs": ts,
            }

    def list_token_ledger(self, since_ms: int = 0, room_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if room_id:
                rows = conn.execute(
                    "SELECT * FROM token_ledger WHERE room_id = ? AND ts_ms >= ? ORDER BY ts_ms ASC",
                    (room_id, int(since_ms)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM token_ledger WHERE ts_ms >= ? ORDER BY ts_ms ASC",
                    (int(since_ms),),
                ).fetchall()
            return [
                {
                    "id": r["id"],
                    "roomId": r["room_id"],
                    "taskId": r["task_id"],
                    "provider": r["provider"],
                    "model": r["model"],
                    "inputTokens": int(r["input_tokens"]),
                    "cachedInputTokens": int(r["cached_input_tokens"]),
                    "outputTokens": int(r["output_tokens"]),
                    "totalTokens": int(r["total_tokens"]),
                    "durationMs": int(r["duration_ms"]),
                    "tokPerSec": float(r["tok_per_sec"]),
                    "tsMs": int(r["ts_ms"]),
                }
                for r in rows
            ]

    def get_task_token_map(self, room_id: str = DEFAULT_ROOM_ID) -> dict[str, dict[str, Any]]:
        rows = self.list_token_ledger(since_ms=0, room_id=room_id)
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            tid = r["taskId"]
            if not tid:
                continue
            prev = out.get(tid)
            if not prev:
                out[tid] = {
                    "provider": r["provider"],
                    "model": r["model"],
                    "inputTokens": r["inputTokens"],
                    "cachedInputTokens": r["cachedInputTokens"],
                    "outputTokens": r["outputTokens"],
                    "totalTokens": r["totalTokens"],
                    "durationMs": r["durationMs"],
                    "tokPerSec": r["tokPerSec"],
                    "estimated": r["provider"] == "claude",
                }
            else:
                prev["inputTokens"] += r["inputTokens"]
                prev["cachedInputTokens"] += r["cachedInputTokens"]
                prev["outputTokens"] += r["outputTokens"]
                prev["totalTokens"] += r["totalTokens"]
                prev["durationMs"] += r["durationMs"]
                prev["tokPerSec"] = round(prev["outputTokens"] / max(0.25, prev["durationMs"] / 1000.0), 1)
        return out

    def touch_claude_standby(self, room_id: str = DEFAULT_ROOM_ID, ttl_ms: int = 55000) -> None:
        self.get_or_create_room(room_id)
        until = now_ms() + max(5000, ttl_ms)
        with self._connect() as conn:
            conn.execute(
                "UPDATE rooms SET claude_standby_until_ms = ? WHERE id = ?",
                (until, room_id),
            )

    def is_claude_standing_by(self, room_id: str = DEFAULT_ROOM_ID) -> bool:
        room = self.get_or_create_room(room_id)
        return int(room.get("claudeStandbyUntilMs", 0)) > now_ms()

    def add_message(
        self,
        room_id: str,
        sender: str,
        sender_name: str,
        kind: str,
        title: str,
        text: str,
        meta: str = "",
        task_id: str | None = None,
        ts_ms: int | None = None,
    ) -> dict[str, Any]:
        self.get_or_create_room(room_id)
        ts = ts_ms if ts_ms is not None else now_ms()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO messages (room_id, sender, sender_name, kind, title, meta, text, task_id, ts_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (room_id, sender, sender_name, kind, title, meta, text, task_id, ts),
            )
            conn.execute("UPDATE rooms SET updated_at_ms = ? WHERE id = ?", (ts, room_id))
            row = conn.execute("SELECT * FROM messages WHERE seq = ?", (cur.lastrowid,)).fetchone()
            return self._row_to_message(row)

    def read_messages(
        self,
        room_id: str = DEFAULT_ROOM_ID,
        after_seq: int = 0,
        limit: int = 120,
    ) -> list[dict[str, Any]]:
        self.get_or_create_room(room_id)
        capped = max(1, min(limit, 300))
        with self._connect() as conn:
            if after_seq > 0:
                rows = conn.execute(
                    "SELECT * FROM messages WHERE room_id = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
                    (room_id, after_seq, capped),
                ).fetchall()
            else:
                # Partition initial history into 4 dedicated buckets so marathon tool loops
                # from Codex OR Claude (hundreds of shell/read steps) can NEVER crowd out
                # actual dialogue (user, assistant, error, relay_notice, approval_gate)!
                dialogue_limit = max(140, capped)
                claude_tool_limit = min(90, max(50, capped))
                codex_tool_limit = min(60, max(30, capped // 2))
                ag_tool_limit = min(40, max(20, capped // 3))
                rows = conn.execute(
                    """
                    SELECT * FROM (
                        SELECT * FROM (
                            SELECT * FROM messages
                            WHERE room_id = ?
                              AND kind NOT IN ('tool', 'reasoning')
                            ORDER BY seq DESC
                            LIMIT ?
                        )
                        UNION
                        SELECT * FROM (
                            SELECT * FROM messages
                            WHERE room_id = ?
                              AND sender = 'claude'
                              AND kind IN ('tool', 'reasoning')
                            ORDER BY seq DESC
                            LIMIT ?
                        )
                        UNION
                        SELECT * FROM (
                            SELECT * FROM messages
                            WHERE room_id = ?
                              AND sender = 'codex'
                              AND kind IN ('tool', 'reasoning')
                            ORDER BY seq DESC
                            LIMIT ?
                        )
                        UNION
                        SELECT * FROM (
                            SELECT * FROM messages
                            WHERE room_id = ?
                              AND sender NOT IN ('claude', 'codex')
                              AND kind IN ('tool', 'reasoning')
                            ORDER BY seq DESC
                            LIMIT ?
                        )
                    )
                    ORDER BY seq ASC
                    """,
                    (
                        room_id,
                        dialogue_limit,
                        room_id,
                        claude_tool_limit,
                        room_id,
                        codex_tool_limit,
                        room_id,
                        ag_tool_limit,
                    ),
                ).fetchall()
            return [self._row_to_message(r) for r in rows]

    def create_task(
        self,
        room_id: str,
        target: str,
        kind: str,
        sender: str,
        prompt: str,
        context_files: list[str] | None = None,
        status: str = "pending",
        handoff_status: str = "none",
        handoff_prompt: str = "",
    ) -> dict[str, Any]:
        self.get_or_create_room(room_id)
        task_id = f"task_{uuid.uuid4().hex[:10]}"
        ts = now_ms()
        ctx_json = json.dumps(context_files or [], ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tasks
                    (id, room_id, target, kind, sender, prompt, context_files_json, status, result_text, handoff_prompt, handoff_status, created_at_ms, updated_at_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?)
                """,
                (
                    task_id,
                    room_id,
                    target,
                    kind,
                    sender,
                    prompt,
                    ctx_json,
                    status or "pending",
                    handoff_prompt or "",
                    handoff_status or "none",
                    ts,
                    ts,
                ),
            )
            conn.execute("UPDATE rooms SET updated_at_ms = ? WHERE id = ?", (ts, room_id))
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(row)

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(row) if row else None

    def mark_task_in_progress(self, task_id: str) -> None:
        ts = now_ms()
        with self._connect() as conn:
            conn.execute(
                "UPDATE tasks SET status = 'in_progress', updated_at_ms = ? WHERE id = ? AND status = 'pending'",
                (ts, task_id),
            )

    def complete_task(
        self,
        task_id: str,
        result_text: str,
        handoff_status: str | None = None,
    ) -> dict[str, Any] | None:
        ts = now_ms()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return None
            next_hs = handoff_status
            if next_hs is None:
                next_hs = "completed" if row["handoff_status"] == "dispatched_to_codex" else row["handoff_status"]
            conn.execute(
                """
                UPDATE tasks
                SET status = 'completed',
                    result_text = ?,
                    handoff_status = ?,
                    updated_at_ms = ?
                WHERE id = ?
                """,
                (result_text or "", next_hs, ts, task_id),
            )
            conn.execute("UPDATE rooms SET updated_at_ms = ? WHERE id = ?", (ts, row["room_id"]))
            updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(updated) if updated else None

    def fail_task(self, task_id: str, error_text: str, status: str = "failed") -> dict[str, Any] | None:
        ts = now_ms()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return None
            conn.execute(
                """
                UPDATE tasks
                SET status = ?,
                    result_text = ?,
                    handoff_status = 'failed',
                    updated_at_ms = ?
                WHERE id = ?
                """,
                (status or "failed", error_text or "", ts, task_id),
            )
            conn.execute("UPDATE rooms SET updated_at_ms = ? WHERE id = ?", (ts, row["room_id"]))
            updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(updated) if updated else None

    def approve_director_dispatch(self, task_id: str, extra_note: str = "") -> dict[str, Any]:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise ValueError(f"Task not found: {task_id}")
            prompt = str(row["prompt"] or "")
            if extra_note.strip():
                prompt = (prompt + "\n\n用户补充说明：\n" + extra_note.strip()).strip()
            next_status = "queued_for_codex" if row["target"] == "codex" else "dispatched_to_claude"
            ts = now_ms()
            changed = conn.execute(
                """
                UPDATE tasks
                SET prompt = ?, status = 'pending', handoff_status = ?, updated_at_ms = ?
                WHERE id = ? AND status = 'awaiting_approval'
                  AND handoff_status = 'awaiting_dispatch_approval'
                """,
                (prompt, next_status, ts, task_id),
            ).rowcount > 0
            if changed:
                conn.execute("UPDATE rooms SET updated_at_ms = ? WHERE id = ?", (ts, row["room_id"]))
                row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return {**self._row_to_task(row), "approvalApplied": changed}

    def wait_for_task(self, task_id: str, timeout_sec: float = 600.0) -> dict[str, Any] | None:
        deadline = time.monotonic() + max(1.0, float(timeout_sec))
        while True:
            task = self.get_task(task_id)
            if task is None:
                return None
            if task.get("status") in ("completed", "failed", "cancelled"):
                return task
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return task
            time.sleep(min(0.35, remaining))

    def claim_next_claude_task(self, room_id: str | None = None) -> dict[str, Any] | None:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT t.id FROM tasks t JOIN rooms r ON r.id = t.room_id
                WHERE t.target = 'claude' AND t.status = 'pending' AND r.claude_engine = 'desktop'
                  AND (? IS NULL OR t.room_id = ?)
                ORDER BY t.created_at_ms, t.id LIMIT 1
                """,
                (room_id or None, room_id or None),
            ).fetchone()
            return self._claim_claude_task(conn, row["id"]) if row else None

    def claim_cli_task(self, room_id: str, task_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT t.id FROM tasks t JOIN rooms r ON r.id = t.room_id
                WHERE t.id = ? AND t.room_id = ? AND t.target = 'claude'
                  AND t.status = 'pending' AND r.claude_engine = 'cli'
                  AND NOT EXISTS (
                      SELECT 1 FROM tasks running
                      WHERE running.room_id = t.room_id AND running.target = 'claude'
                        AND running.status = 'in_progress'
                  )
                """,
                (task_id, room_id),
            ).fetchone()
            return self._claim_claude_task(conn, row["id"]) if row else None

    def _claim_claude_task(self, conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
        claim_token = uuid.uuid4().hex
        changed = conn.execute(
            """
            UPDATE tasks SET status = 'in_progress', claim_token = ?, updated_at_ms = ?
            WHERE id = ? AND target = 'claude' AND status = 'pending'
            """,
            (claim_token, now_ms(), task_id),
        ).rowcount
        if not changed:
            return None
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return {**self._row_to_task(row), "claimToken": claim_token}

    def get_claimed_claude_task(self, task_id: str, claim_token: str, engine: str) -> dict[str, Any] | None:
        if not claim_token:
            return None
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT t.* FROM tasks t JOIN rooms r ON r.id = t.room_id
                WHERE t.id = ? AND t.target = 'claude' AND t.status = 'in_progress'
                  AND t.claim_token = ? AND r.claude_engine = ?
                """,
                (task_id, claim_token, engine),
            ).fetchone()
            return self._row_to_task(row) if row else None

    def fail_claude_task(
        self, room_id: str, task_id: str, error_text: str, *,
        claim_token: str = "", status: str = "failed",
    ) -> bool:
        with closing(self._connect()) as conn:
            return conn.execute(
                """
                UPDATE tasks SET status = ?, result_text = ?, handoff_status = 'failed', updated_at_ms = ?
                WHERE id = ? AND room_id = ? AND target = 'claude' AND claim_token = ?
                  AND status = ?
                """,
                (status, error_text, now_ms(), task_id, room_id, claim_token,
                 "in_progress" if claim_token else "pending"),
            ).rowcount > 0

    def complete_claude_task(
        self,
        task_id: str,
        plan_markdown: str,
        handoff_prompt: str = "",
        request_codex_handoff: bool = True,
        *,
        claim_token: str,
    ) -> dict[str, Any]:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise ValueError(f"Task not found: {task_id}")
            room = conn.execute("SELECT pipeline_mode FROM rooms WHERE id = ?", (row["room_id"],)).fetchone()
            pipeline_mode = room["pipeline_mode"] if room else "plan_then_exec"
            handoff_status = "none"
            if request_codex_handoff:
                handoff_status = {
                    "auto_relay": "queued_for_codex",
                    "plan_then_exec": "awaiting_approval",
                    "auto_relay_ag": "dispatched_to_ag",
                    "plan_then_ag": "awaiting_approval_ag",
                }.get(pipeline_mode, "none")
            ts = now_ms()
            changed = conn.execute(
                """
                UPDATE tasks
                SET status = 'completed', result_text = ?, handoff_prompt = ?,
                    handoff_status = ?, updated_at_ms = ?
                WHERE id = ? AND target = 'claude' AND status = 'in_progress'
                  AND claim_token = ? AND claim_token != ''
                """,
                (plan_markdown, handoff_prompt or "", handoff_status, ts, task_id, claim_token),
            ).rowcount > 0
            if changed:
                conn.execute("UPDATE rooms SET updated_at_ms = ? WHERE id = ?", (ts, row["room_id"]))
                row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return {**self._row_to_task(row), "completionApplied": changed}

    def cancel_pending_claude_tasks(self, room_id: str, *, include_running: bool = True) -> int:
        ts = now_ms()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = 'cancelled',
                    result_text = CASE WHEN result_text = '' THEN '用户已中断/取消待办任务' ELSE result_text END,
                    updated_at_ms = ?
                WHERE room_id = ? AND target = 'claude'
                  AND (status = 'pending' OR (? AND status = 'in_progress'))
                """,
                (ts, room_id, include_running),
            )
            return int(cur.rowcount or 0)

    def approve_codex_handoff(self, task_id: str, extra_note: str = "") -> dict[str, Any]:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise ValueError(f"Task not found: {task_id}")
            handoff_prompt = row["handoff_prompt"] or ""
            if extra_note.strip():
                handoff_prompt = (handoff_prompt + "\n\n补充说明：\n" + extra_note.strip()).strip()
            changed = conn.execute(
                """
                UPDATE tasks
                SET handoff_prompt = ?, updated_at_ms = ?,
                    handoff_status = CASE handoff_status
                        WHEN 'awaiting_approval_ag' THEN 'dispatched_to_ag'
                        ELSE 'queued_for_codex'
                    END
                WHERE id = ? AND target = 'claude' AND status = 'completed'
                  AND handoff_status IN ('awaiting_approval', 'awaiting_approval_ag')
                """,
                (handoff_prompt, now_ms(), task_id),
            ).rowcount > 0
            if changed:
                row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return {**self._row_to_task(row), "approvalApplied": changed}

    def pop_queued_codex_handoffs(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT * FROM tasks WHERE handoff_status = 'queued_for_codex' ORDER BY updated_at_ms, id"
            ).fetchall()
            ts = now_ms()
            results = []
            for row in rows:
                claimed = conn.execute(
                    """
                    UPDATE tasks SET handoff_status = 'dispatched_to_codex', updated_at_ms = ?
                    WHERE id = ? AND handoff_status = 'queued_for_codex'
                      AND status NOT IN ('cancelled', 'failed')
                    """,
                    (ts, row["id"]),
                ).rowcount
                if claimed:
                    task = self._row_to_task(row)
                    task["handoffStatus"] = "dispatched_to_codex"
                    task["updatedAtMs"] = ts
                    results.append({"task": task})
            return results

    def list_recent_tasks(self, room_id: str = DEFAULT_ROOM_ID, limit: int = 20) -> list[dict[str, Any]]:
        self.get_or_create_room(room_id)
        capped = max(1, min(limit, 50))
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE room_id = ? ORDER BY updated_at_ms DESC LIMIT ?",
                (room_id, capped),
            ).fetchall()
            return [self._row_to_task(r) for r in rows]

    def reset_relay_hops(self, room_id: str = DEFAULT_ROOM_ID) -> None:
        self.get_or_create_room(room_id)
        with self._connect() as conn:
            conn.execute(
                "UPDATE rooms SET relay_hop_count = 0, updated_at_ms = ? WHERE id = ?",
                (now_ms(), room_id),
            )

    def enqueue_wake_event(
        self,
        room_id: str,
        source_agent: str,
        target_agent: str,
        reason: str = "task_completed",
        summary_text: str = "",
        *,
        task_id: str = "",
        msg_seq: int = 0,
        dedup_key: str = "",
    ) -> dict[str, Any] | None:
        src = (source_agent or "").strip().lower()
        tgt = (target_agent or "").strip().lower()
        if src in ("ag", "antigravity_director"):
            src = "antigravity"
        if tgt in ("ag", "antigravity_director"):
            tgt = "antigravity"
        if tgt not in VALID_TARGETS or src == tgt:
            return None
        self.get_or_create_room(room_id)
        ts = now_ms()
        wid = f"wake_{uuid.uuid4().hex[:10]}"
        dk = (dedup_key or "").strip()
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            target_ide_cid = ""
            if tgt == "antigravity":
                room = conn.execute(
                    "SELECT ag_engine, ag_ide_conversation_id FROM rooms WHERE id = ?", (room_id,)
                ).fetchone()
                if room is None:
                    return None
                if room["ag_engine"] == "ide_chat":
                    target_ide_cid = str(room["ag_ide_conversation_id"] or "")
            if dk:
                existing = conn.execute(
                    "SELECT id FROM wake_events WHERE room_id = ? AND target_agent = ? AND dedup_key = ? LIMIT 1",
                    (room_id, tgt, dk),
                ).fetchone()
                if existing is not None:
                    return None
            conn.execute(
                """
                INSERT INTO wake_events
                    (id, room_id, source_agent, target_agent, reason, dedup_key, task_id, msg_seq,
                     summary_text, target_ide_conversation_id, status, created_at_ms, updated_at_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                """,
                (wid, room_id, src, tgt, reason or "task_completed", dk, task_id or "",
                 int(msg_seq or 0), summary_text or "", target_ide_cid, ts, ts),
            )
        return {
            "id": wid,
            "roomId": room_id,
            "sourceAgent": src,
            "targetAgent": tgt,
            "reason": reason or "task_completed",
            "dedupKey": dk,
            "taskId": task_id or "",
            "msgSeq": int(msg_seq or 0),
            "summaryText": summary_text or "",
            "targetIdeConversationId": target_ide_cid,
            "status": "queued",
            "createdAtMs": ts,
        }

    def pop_next_wake_events(self) -> list[dict[str, Any]]:
        """Atomically pop queued @mention wake events while enforcing per-room max_relay_hops (0 = unlimited)."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT * FROM wake_events WHERE status = 'queued' ORDER BY created_at_ms ASC LIMIT 12"
            ).fetchall()
            if not rows:
                conn.execute("COMMIT")
                return []
            ts = now_ms()
            results: list[dict[str, Any]] = []
            for r in rows:
                rid = str(r["room_id"])
                room_row = conn.execute("SELECT * FROM rooms WHERE id = ?", (rid,)).fetchone()
                if room_row is None:
                    conn.execute("UPDATE wake_events SET status = 'cancelled', updated_at_ms = ? WHERE id = ?", (ts, r["id"]))
                    continue
                room = self._row_to_room(room_row)
                max_hops = int(room.get("maxRelayHops", 8))
                cur_hops = int(room.get("relayHopCount", 0))
                if max_hops > 0 and cur_hops >= max_hops:
                    conn.execute(
                        "UPDATE wake_events SET status = 'paused_hop_limit', updated_at_ms = ? WHERE id = ?",
                        (ts, r["id"]),
                    )
                    results.append(
                        {
                            "event": {
                                "id": r["id"],
                                "roomId": rid,
                                "sourceAgent": r["source_agent"],
                                "targetAgent": r["target_agent"],
                                "reason": r["reason"],
                                "taskId": r["task_id"],
                                "msgSeq": int(r["msg_seq"] or 0),
                                "summaryText": r["summary_text"],
                                "status": "paused_hop_limit",
                            },
                            "room": room,
                            "hopLimitReached": True,
                            "hopNumber": cur_hops,
                            "maxRelayHops": max_hops,
                        }
                    )
                    continue
                next_hop = cur_hops + 1
                conn.execute(
                    "UPDATE rooms SET relay_hop_count = ?, updated_at_ms = ? WHERE id = ?",
                    (next_hop, ts, rid),
                )
                dispatch_status = (
                    "dispatching_ide"
                    if r["target_agent"] == "antigravity" and room.get("agEngine") == "ide_chat"
                    else "dispatched"
                )
                conn.execute(
                    "UPDATE wake_events SET status = ?, updated_at_ms = ? WHERE id = ?",
                    (dispatch_status, ts, r["id"]),
                )
                room["relayHopCount"] = next_hop
                results.append(
                    {
                        "event": {
                            "id": r["id"],
                            "roomId": rid,
                            "sourceAgent": r["source_agent"],
                            "targetAgent": r["target_agent"],
                            "reason": r["reason"],
                            "taskId": r["task_id"],
                            "msgSeq": int(r["msg_seq"] or 0),
                            "summaryText": r["summary_text"],
                            "status": dispatch_status,
                        },
                        "room": room,
                        "hopLimitReached": False,
                        "hopNumber": next_hop,
                        "maxRelayHops": max_hops,
                    }
                )
            conn.execute("COMMIT")
            return results
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def resume_paused_wake(self, wake_id: str) -> dict[str, Any]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM wake_events WHERE id = ?", (wake_id,)).fetchone()
            if row is None:
                raise ValueError(f"Wake event not found: {wake_id}")
            rid = str(row["room_id"])
            ts = now_ms()
            conn.execute("UPDATE rooms SET relay_hop_count = 0, updated_at_ms = ? WHERE id = ?", (ts, rid))
            conn.execute(
                "UPDATE wake_events SET status = 'queued', updated_at_ms = ? WHERE id = ? AND status = 'paused_hop_limit'",
                (ts, wake_id),
            )
            conn.execute("COMMIT")
            return {"ok": True, "wakeId": wake_id, "roomId": rid, "targetAgent": row["target_agent"]}
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def mark_wake_awaiting_ide_host(self, wake_id: str, prompt_text: str) -> bool:
        with closing(self._connect()) as conn:
            return conn.execute(
                """
                UPDATE wake_events
                SET status = 'awaiting_ide_host', summary_text = ?, updated_at_ms = ?
                WHERE id = ? AND status = 'dispatching_ide'
                  AND EXISTS (
                      SELECT 1 FROM rooms r WHERE r.id = wake_events.room_id AND r.ag_engine = 'ide_chat'
                        AND (wake_events.target_ide_conversation_id = ''
                             OR r.ag_ide_conversation_id = wake_events.target_ide_conversation_id)
                  )
                """,
                (f"{ide_wake_marker(wake_id)}\n{prompt_text}", now_ms(), wake_id),
            ).rowcount > 0

    def list_pending_ide_wakes(self, room_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if room_id:
                rows = conn.execute(
                    """
                    SELECT w.*, r.name AS room_name
                    FROM wake_events w
                    LEFT JOIN rooms r ON r.id = w.room_id
                    WHERE w.room_id = ? AND w.status = 'awaiting_ide_host'
                    ORDER BY w.created_at_ms ASC
                    LIMIT 10
                    """,
                    (room_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT w.*, r.name AS room_name
                    FROM wake_events w
                    LEFT JOIN rooms r ON r.id = w.room_id
                    WHERE w.status = 'awaiting_ide_host'
                    ORDER BY w.created_at_ms ASC
                    LIMIT 20
                    """
                ).fetchall()
            return [
                {
                    "id": r["id"],
                    "roomId": r["room_id"],
                    "roomName": r["room_name"] or r["room_id"],
                    "targetIdeConversationId": r["target_ide_conversation_id"],
                    "ideConversationId": r["target_ide_conversation_id"],
                    "sourceAgent": r["source_agent"],
                    "targetAgent": r["target_agent"],
                    "reason": r["reason"],
                    "taskId": r["task_id"],
                    "prompt": r["summary_text"],
                    "createdAtMs": int(r["created_at_ms"] or 0),
                }
                for r in rows
            ]

    def ack_ide_wake(
        self, wake_id: str, room_id: str, target_ide_cid: str, new_status: str = "dispatched",
    ) -> dict[str, Any]:
        if new_status not in ("dispatched", "superseded", "cancelled"):
            raise ValueError(f"Invalid IDE wake status: {new_status}")
        with closing(self._connect()) as conn:
            claimed = conn.execute(
                """
                UPDATE wake_events SET status = ?, updated_at_ms = ?
                WHERE id = ? AND room_id = ? AND target_ide_conversation_id = ?
                  AND status = 'awaiting_ide_host'
                  AND (? != 'dispatched' OR (
                      target_ide_conversation_id != '' AND EXISTS (
                          SELECT 1 FROM rooms r WHERE r.id = wake_events.room_id AND r.ag_engine = 'ide_chat'
                            AND r.ag_ide_conversation_id = wake_events.target_ide_conversation_id
                      )
                  ))
                """,
                (new_status, now_ms(), wake_id, room_id, target_ide_cid, new_status),
            ).rowcount > 0
        return {"ok": True, "wakeId": wake_id, "claimed": claimed, "status": new_status}

    def cancel_queued_wakes(self, room_id: str = DEFAULT_ROOM_ID) -> int:
        ts = now_ms()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE wake_events SET status = 'cancelled', updated_at_ms = ? WHERE room_id = ? AND status IN ('queued', 'paused_hop_limit', 'dispatching_ide', 'awaiting_ide_host')",
                (ts, room_id),
            )
            return int(cur.rowcount or 0)

    def delete_task_and_messages_for_test(self, task_id: str) -> None:
        """Helper used only by smoke tests to keep the user's room spotless."""
        with self._connect() as conn:
            conn.execute("DELETE FROM wake_events WHERE task_id = ?", (task_id,))
            conn.execute("DELETE FROM token_ledger WHERE task_id = ?", (task_id,))
            conn.execute("DELETE FROM messages WHERE task_id = ?", (task_id,))
            conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
