#!/usr/bin/env python3
"""Heterogeneous Multi-Vendor Swarm v3.0 Engine (Antigravity + Claude CLI + Codex CLI).

Synthesizes Antigravity native `/swarm` (`native_swarm`, `swarm_pane`, `swarm_monitor`,
`swarm_narrator`) across all 3 vendors on one shared SQLite `#seq` message board:
- Dynamic named roster (`coordinator`, `worker`, `verifier`, `narrator`, `monitor`)
- Batch sharding via `tasks` or `n` (`<name>-1`..`<name>-<k>`)
- `@name`, `@group`, `@all`, `@#channel` zero-cost wakeup doorbell
- `workspace="inherit"` vs `workspace="share"` (safe `git worktree` with unmerged-work guard)
- Authentic independent LLM `monitor` (3-min tick + automatic dormancy on `[done]` / idle)
  and `narrator` (`view.json` / `prefs.md` / optional sandboxed `view.html`)
- Strict global iron rules:
  1. Antigravity workers default-locked to `gemini-4-neon-high`
  2. Codex CLI inherits the configured service tier without escalating it
  3. Zero silent model downgrade on quota exhaustion — explicit alert & operator confirmation required.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from contextlib import ExitStack
from functools import wraps
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

from agy_bridge import (
    FALLBACK_AG_MODELS,
    build_agy_session_settings_json,
    build_agy_stream_command,
    encode_agy_user_prompt,
    format_agy_tool_step,
    get_agy_quota_cached,
    resolve_agy_binary,
)
from claude_cli_bridge import ClaudeTurnUsage, record_claude_usage, _map_claude_cli_effort
from claude_cli_guard import (
    CliIsolationContext,
    build_isolated_cli_env,
    check_cli_network_guard,
    resolve_claude_cli_binary,
)
from codex_cli_bridge import CodexCliBridge
from hub_store import (
    DEFAULT_AG_MODEL,
    DEFAULT_CWD,
    DEFAULT_ROOM_ID,
    SWARM_MAX_WORKERS,
    SWARM_NAME_RE,
    HubStore,
    now_ms,
    room_roles,
    swarm_capacity,
    swarm_post_targets,
)
from hub_swarm_mcp import _format_status_table, parse_board_mentions, parse_board_screenshots
from swarm_prompts import (
    build_monitor_tick_prompt,
    build_narrator_startup_prompt,
    build_worker_startup_prompt,
    build_worker_wake_prompt,
)
from swarm_flow import (MAX_REVIEW_ATTEMPTS, RESERVED_NAMES, VERDICT, SwarmReviews, file_shards, merge_snapshot, reviewer_plan, shard_brief,
                        target_name, worker_readonly as _worker_readonly)
from swarm_private import SwarmPrivate
from swarm_council import SwarmCouncil, owned_files, file_conflicts, guard_files
from swarm_worktree import ensure_worktree, inspect_worktree_status, integrate_worktree, remove_worktree, validate_worktree


PLUGIN_DIR = Path(__file__).resolve().parent
_TERMINAL_REPLY = re.compile(r"^(?:@coordinator\s+)?\[(done|pass|rework|handoff|error|quota)\](?:\s+|$)", re.I)


def _handoff_reason(text: str) -> str:
    """Only a leading protocol marker in a final reply or board post has control meaning."""
    match = _TERMINAL_REPLY.match(text)
    if match and match[1].lower() == "handoff":
        return text[match.end():].strip() or "成员请求交接，未附说明。"
    return ""


_QUOTA_ERR_RE = re.compile(
    r"(quota|rate[ _-]?limit|usage[ _-]?limit|429|insufficient_quota|capacity|out of credits|limit reached)",
    re.IGNORECASE,
)
_MONITOR_TICK_INTERVAL_SEC = 180.0
_MONITOR_MAX_IDLE_TICKS = 5
_SWARM_POLL_SEC = 1.0
_HELPER_FAILURE_BACKOFF_MS = 45_000
# Each admitted worker generates a launch plus a board post. Leave space for
# the batch command, optional helpers and a subsequent control command.
_COMMANDS_PER_TICK = 2 * SWARM_MAX_WORKERS + 4


def _serialize_roster_change(method: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Serialize UI changes with queued commands, including both halves of a kickoff."""
    @wraps(method)
    def run(self: SwarmEngine, **kwargs: Any) -> dict[str, Any]:
        with self._command_lock:
            return method(self, **kwargs)
    return run


def _require_worker_seats(
    room: dict[str, Any], members: list[dict[str, Any]], count: int, *, new_verifier: bool = False,
) -> None:
    seats = swarm_capacity(room, members)
    required = count + int(new_verifier)
    desired = seats["usedWorkers"] + required
    missing = desired - seats["maxWorkers"]
    if missing <= 0:
        return
    detail = "（含 1 名新增验收员）" if new_verifier else ""
    suggestion = (
        f"可在设置中将单频道上限调至至少 {desired} 席，或让已完成的成员退场。"
        if desired <= SWARM_MAX_WORKERS
        else f"单频道最多 {SWARM_MAX_WORKERS} 席，请减少本批人数或让已完成的成员退场。"
    )
    raise ValueError(
        f"蜂群席位不足，已占用 {seats['usedWorkers']}/{seats['maxWorkers']} 席，"
        f"本次需新增 {required} 席{detail}，还缺 {missing} 席。{suggestion}"
    )


_CLAUDE_READONLY_DISALLOWED_TOOLS = "Bash,PowerShell,Edit,Write,NotebookEdit,Agent,Task,EnterPlanMode,ExitPlanMode"
_CLAUDE_READONLY_BUILTINS = "Read,Glob,Grep,WebFetch,WebSearch"
_CLAUDE_READONLY_ALLOWED_TOOLS = ",".join(
    [
        _CLAUDE_READONLY_BUILTINS,
        "mcp__hub-swarm__hub_post_message",
        "mcp__hub-swarm__hub_read_board",
        "mcp__hub-swarm__hub_swarm_wait",
    ]
)


def build_agy_worker_command(
    binary: str,
    model: str,
    *,
    role: str = "worker",
    perm_mode: str = "full_access",
    conversation_id: str = "",
    effort: str = "",
) -> list[str]:
    """Build an agy stream-json command with --settings modelProvider=null and role-scoped permissions."""
    readonly = _worker_readonly(role, perm_mode, "antigravity", {})
    settings_json, skip_perms = build_agy_session_settings_json("readonly_worker" if readonly else "full_access")
    cmd = build_agy_stream_command(
        binary,
        model,
        conversation_id=conversation_id,
        effort=effort,
    )
    cmd[1:1] = ["--settings", settings_json]
    if skip_perms:
        cmd.append("--dangerously-skip-permissions")
    return cmd


def _build_claude_worker_command(
    binary: str,
    mcp_config_path: Path,
    *,
    session_id: str = "",
    model: str = "",
    perm_mode: str = "readonly_plan",
    role: str = "worker",
    effort: str = "",
) -> list[str]:
    cmd = [
        binary,
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--mcp-config",
        str(mcp_config_path),
    ]
    if session_id:
        cmd.extend(["--resume", session_id])
    if model:
        cmd.extend(["--model", model])
    if mapped := _map_claude_cli_effort(effort):
        cmd.extend(["--effort", mapped])
    if not _worker_readonly(role, perm_mode, "claude", {}):
        cmd.append("--dangerously-skip-permissions")
    else:
        # Headless read-only workers must NOT use `--permission-mode plan`, which blocks
        # MCP board posts (`hub_post_message`) and traps the session in interactive plan mode.
        cmd.extend(
            [
                "--permission-mode",
                "dontAsk",
                "--strict-mcp-config",
                "--tools",
                _CLAUDE_READONLY_BUILTINS,
                "--disallowedTools",
                _CLAUDE_READONLY_DISALLOWED_TOOLS,
                "--allowedTools",
                _CLAUDE_READONLY_ALLOWED_TOOLS,
            ]
        )
    return cmd


def _log(msg: str) -> None:
    sys.stderr.write(f"[swarm-engine] {msg}\n")
    sys.stderr.flush()


def _terminate_worker_process(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=2.5)
    except (OSError, subprocess.TimeoutExpired):
        try:
            proc.kill()
            proc.wait(timeout=2.5)
        except (OSError, subprocess.TimeoutExpired):
            pass


class _WorkerProcHandle:
    def __init__(self, member_name: str, vendor: str, role: str = "worker") -> None:
        self.member_name = member_name
        self.vendor = vendor
        self.role = role
        self.private = False
        self.started_mono = time.monotonic()
        self.proc: subprocess.Popen[str] | None = None
        self.interrupted = False
        self.on_delivered: Callable[[], None] | None = None
        self.started_ms = now_ms()
        self.live_items: list[dict[str, Any]] = []
        self.live_index: dict[str, int] = {}
        self.lock = threading.RLock()


class SwarmEngine:
    """Thread-safe coordinator & background scheduler for multi-vendor Swarm v3.0."""

    def __init__(
        self,
        hub: HubStore,
        codex_cli: CodexCliBridge,
        *,
        is_ui_host_fn: Callable[[], bool] | None = None,
    ) -> None:
        self._hub = hub
        self._reviews = SwarmReviews(hub)
        self._plans = SwarmCouncil(hub)
        self._private = SwarmPrivate(hub)
        self._codex_cli = codex_cli
        self._base_dir = hub.db_path.parent
        self._pid = os.getpid()
        self._is_ui_host_fn = is_ui_host_fn or (lambda: False)
        self._command_lock = threading.RLock()
        self._draining_commands = False
        self._lock = threading.RLock()
        self._procs: dict[tuple[str, str], _WorkerProcHandle] = {}
        # The durable board commands hold delivery state across process restarts.
        self._dispatched_seq: dict[str, int] = {}
        # Track monitor timer state per room: (last_tick_mono, last_seen_head, idle_ticks)
        self._monitor_state: dict[str, list[Any]] = {}
        self._stop = threading.Event()
        self._loop_thread: threading.Thread | None = None
        # UI snapshots only. Merge, diff, verification and removal check Git live.
        self._tree_cache: dict[tuple, tuple[float, dict[str, Any] | None]] = {}
        self._tree_pending: dict[tuple, bool] = {}
        self._prior_merges: dict[str, tuple[tuple, dict[str, Any] | None]] = {}
        self._tree_reader: threading.Thread | None = None

    def start_background_loop(self) -> None:
        with self._lock:
            if self._loop_thread is not None and self._loop_thread.is_alive():
                return
            try:
                self._hub.clear_stale_swarm_warnings()
                if not self._has_remote_ui_host():
                    self._hub.reset_orphaned_working_members(self._live_working_keys(), min_age_ms=0)
            except Exception:
                pass
            self._stop.clear()
            self._loop_thread = threading.Thread(
                target=self._scheduler_loop,
                daemon=True,
                name="swarm-v3-scheduler",
            )
            self._loop_thread.start()

    def stop_background_loop(self) -> None:
        self._stop.set()

    def _swarm_view_dir(self, room_id: str) -> Path:
        safe = re.sub(r"[^a-zA-Z0-9_-]+", "_", room_id or DEFAULT_ROOM_ID)[:40]
        return self._base_dir / "swarm_views" / safe

    def _default_narrator_prefs_path(self) -> Path:
        d = self._base_dir / "swarm_narrator"
        d.mkdir(parents=True, exist_ok=True)
        return d / "default_prefs.md"

    def _mcp_cmd_for_member(self, room_id: str, member_name: str) -> list[str]:
        return [
            sys.executable,
            str(PLUGIN_DIR / "hub_swarm_mcp.py"),
            "--room",
            room_id,
            "--member",
            member_name,
            "--db",
            str(self._hub.db_path),
        ]

    # ===== Public Operations (invoked by MCP tools & UI) =====

    def set_title(self, room_id: str, title: str) -> dict[str, Any]:
        clean = (title or "").strip()[:80]
        if not clean:
            raise ValueError("title cannot be empty")
        room = self._hub.update_room(room_id, swarmTitle=clean, swarmEnabled=True)
        return {"ok": True, "roomId": room_id, "title": clean, "room": room}

    def list_models(self, room_id: str, telemetry: Any = None) -> dict[str, Any]:
        """Aggregate available models and live quota snapshots across AG, Claude, and Codex."""
        ag_q = get_agy_quota_cached(force_refresh=False)
        cl_q = self._hub.get_claude_quota()
        codex_q = None
        if telemetry is not None:
            try:
                room = self._hub.get_or_create_room(room_id)
                summ = telemetry.get_summary(
                    str(room.get("codexThreadId") or ""),
                    room_id,
                    hub_store=self._hub,
                )
                codex_q = summ.get("quota")
            except Exception:
                codex_q = None
        return {
            "ok": True,
            "defaults": {
                "antigravity": DEFAULT_AG_MODEL,
                "claude": "claude-opus-5-5",
                "codex": "gpt-6.3-astra",
            },
            "rules": [
                "Antigravity Worker 默认模型永久锁定为 gemini-4-neon-high（除非用户明确点名其他模型）。",
                "Codex 速度档位遵循用户的频道设置或本机配置，不得自行开启 Fast 或 Priority。",
                "额度耗尽绝不静默降级，必须上报告警等待确认切换。",
            ],
            "antigravity": {
                "models": [m["id"] for m in FALLBACK_AG_MODELS],
                "quota": ag_q,
            },
            "claude": {
                "models": ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"],
                "quota": cl_q,
            },
            "codex": {
                "models": ["gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-terra", "gpt-6.1-sol", "gpt-6-luna"],
                "quota": codex_q,
            },
        }

    def _poll_tree(self, repo: str, member: dict[str, Any]) -> dict[str, Any] | None:
        key = (member["roomId"], member["name"], member["createdAtMs"], member["updatedAtMs"],
               repo, member["workspacePath"], member["workspaceBranch"], member["baseCommit"])
        with self._lock:
            hit = self._tree_cache.get(key)
            if not hit or time.monotonic() - hit[0] >= 60:
                if not self._stop.is_set() and len(self._tree_pending) < 256:
                    self._tree_pending[key] = ((member.get("lastError") or "").startswith("[handoff]") or
                                               (member.get("reviewNote") or "").startswith("已本地提交 "))
                    if self._tree_reader is None:
                        self._tree_reader = threading.Thread(
                            target=self._read_poll_trees, daemon=True, name="swarm-tree-status")
                        self._tree_reader.start()
            return hit[1] if hit else None

    def _read_poll_trees(self) -> None:
        # One reader per process, even for simultaneous polls of multiple rooms.
        while True:
            with self._lock:
                if self._stop.is_set() or not self._tree_pending:
                    self._tree_reader = None
                    return
                # Recover blocked handoffs before polling dozens of idle worktrees.
                key = next((k for k, urgent in self._tree_pending.items() if urgent), next(iter(self._tree_pending)))
            try:
                status = inspect_worktree_status(*key[-4:])
            except Exception:
                status = None
            with self._lock:
                self._tree_pending.pop(key, None)
                self._tree_cache.pop(key, None)
                if len(self._tree_cache) >= 256:
                    self._tree_cache.pop(next(iter(self._tree_cache)))
                self._tree_cache[key] = (time.monotonic(), status)

    def prior_merge(self, room: dict[str, Any], members: list[dict[str, Any]], *, load: bool) -> dict[str, Any] | None:
        """Backfill old clients' missing display receipt once, off the UI polling thread."""
        from swarm_worktree import prior_merge_result
        rid = room["id"]
        merged = [m for m in members if m.get("reviewStatus") == "merged"]
        key = (room.get("cwd"), room.get("rewindAtMs"), tuple(
            (m["name"], m["reviewHead"], m["reviewSeq"], m["workspaceBranch"]) for m in merged))
        with self._lock:
            cached = self._prior_merges.get(rid)
            if not merged:
                self._prior_merges.pop(rid, None)
                return None
            if cached and cached[0] == key:
                return cached[1]
            if not load or self._stop.is_set():
                return None
            self._prior_merges[rid] = (key, None)

        def read() -> None:
            try:
                result = prior_merge_result(room, merged)
            except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError):
                return
            with self._lock:
                if self._prior_merges.get(rid, (None,))[0] == key:
                    self._prior_merges[rid] = (key, result)

        threading.Thread(target=read, name="swarm-merge-history", daemon=True).start()
        return None

    def get_status(self, room_id: str, *, poll: bool = False) -> dict[str, Any]:
        room = self._hub.ensure_default_swarm_state(room_id)
        members = self._reviews.members(room_id, self._hub.list_swarm_members(room_id, include_killed=True, ensure=False))
        channels = self._hub.list_swarm_channels(room_id, members=[m for m in members if m["state"] != "killed"])
        head = self._hub.get_swarm_board_head(room_id)
        repo_cwd = str(room.get("cwd") or DEFAULT_CWD)
        enriched: list[dict[str, Any]] = []
        for m in members:
            item = dict(m)
            try:
                item["ownedFiles"] = owned_files(m["brief"]) if m["role"] == "worker" else []
            except ValueError:
                item["ownedFiles"] = []
            if m["workspaceMode"] == "share" and m["workspacePath"] and m["state"] != "killed":
                try:
                    item["worktreeStatus"] = self._poll_tree(repo_cwd, m) if poll else inspect_worktree_status(
                        repo_cwd, m["workspacePath"], m["workspaceBranch"], m["baseCommit"],
                    )
                except Exception:
                    item["worktreeStatus"] = None
            if (m["role"] == "worker" and m["workspaceMode"] == "share" and m["workspaceBranch"]
                    and m["state"] in ("waiting", "stopped") and not m["activeStartedMs"]
                    and m["reviewStatus"] not in ("superseded", "in_review", "approved", "merged")):
                tree = item.get("worktreeStatus")
                item["localCommitAllowed"] = not _worker_readonly(m["role"], m["permMode"], m["vendor"], room)
                if tree and tree["dirtyCount"]:
                    item["localCommitState"] = "pending" if item["localCommitAllowed"] else "read_only"
                elif tree is None and (m["lastError"] or m["reviewNote"]).startswith("[handoff]"):
                    item["localCommitState"] = "checking"
            enriched.append(item)
        bp_bundle = self._hub.resolve_room_swarm_blueprint(room_id)
        return {
            "ok": True,
            "roomId": room_id,
            "title": room.get("swarmTitle") or room.get("name") or room_id,
            "swarmEnabled": bool(room.get("swarmEnabled")),
            "swarmDone": bool(room.get("swarmDone")),
            **swarm_capacity(room, members),
            "autoMonitor": bool(room.get("swarmAutoMonitor", True)),
            "autoNarrator": bool(room.get("swarmAutoNarrator", True)),
            "blueprint": bp_bundle,
            "boardHead": head,
            "channels": channels,
            "members": enriched,
            "fileConflicts": file_conflicts(enriched),
            "council": self._plans.status(room_id),
            "table": _format_status_table(self._hub, room_id, room=room, members=members),
            "overview": self.get_overview_view(room_id, members=members),
        }

    @_serialize_roster_change
    def add_workers(
        self,
        *,
        room_id: str,
        name: str,
        brief: str,
        vendor: str = "",
        role: str = "worker",
        model: str = "",
        effort: str = "",
        perm_mode: str = "",
        workspace: str = "",
        channels: list[str] | None = None,
        tasks: list[str] | None = None,
        n: int = 1,
        fork_from: str = "",
        auto_spawn_helpers: bool = True,
        _kickoff_verifier: dict[str, Any] | None = None,
        _reviewers: list[str] | None = None,
        _new_reviewers: list[str] | None = None,
        _plan_id: str = "",
    ) -> dict[str, Any]:
        room = self._hub.ensure_default_swarm_state(room_id)
        bp = self._hub.resolve_room_swarm_blueprint(room_id)["effective"]
        base_name = (name or "").strip().lower()
        if not base_name or base_name in RESERVED_NAMES or base_name.startswith(("coordinator-", "panel-")):
            raise ValueError(f"Invalid worker name: {name!r} (reserved or empty)")
        if not SWARM_NAME_RE.match(base_name):
            raise ValueError(f"Invalid worker name: {name!r} (must match ^[a-z0-9][a-z0-9_-]{{0,23}}$)")
        clean_role = (role or "worker").strip().lower()
        if clean_role not in ("worker", "verifier", "narrator", "monitor"):
            raise ValueError(f"Invalid role: {role!r}")

        slot_cfg = (
            bp.get("verifier")
            if clean_role == "verifier"
            else bp.get("helpers")
            if clean_role in ("narrator", "monitor")
            else bp.get("implementer")
        ) or {}
        clean_vendor = (vendor or str(slot_cfg.get("vendor") or "codex")).strip().lower()
        if clean_vendor not in ("antigravity", "claude", "codex", "api"):
            raise ValueError(f"Invalid vendor: {vendor!r} (use codex, claude, api or antigravity)")
        default_ws = str(slot_cfg.get("workspace") or ("inherit" if clean_role != "worker" else "inherit"))
        clean_ws = (workspace or default_ws).strip().lower()
        if clean_ws not in ("inherit", "share", "branch"):
            raise ValueError(f"Invalid workspace: {workspace!r}")
        if not perm_mode:
            perm_mode = "readonly_plan" if clean_role == "verifier" else str(slot_cfg.get("permMode") or "full_access")
        clean_brief = (brief or "").strip()
        if not clean_brief and clean_role not in ("narrator", "monitor"):
            raise ValueError("brief cannot be empty")

        # Bound the batch before constructing names or expanding the brief.
        count = len(tasks) if isinstance(tasks, list) and tasks else int(n)
        if not 1 <= count <= SWARM_MAX_WORKERS:
            raise ValueError(f"每批需新增 1 到 {SWARM_MAX_WORKERS} 名成员，收到 {count}。")
        roster = self._hub.list_swarm_members(room_id, include_killed=True)
        reviewers, new_reviewers = _reviewers or [], _new_reviewers or []
        if clean_role in ("worker", "verifier"):
            _require_worker_seats(room, roster, count + max(0, len(new_reviewers) - 1), new_verifier=bool(new_reviewers))
        slices: list[tuple[str, str]] = []
        empty_scopes: set[str] = set()
        group_name = ""
        if isinstance(tasks, list) and len(tasks) > 0:
            group_name = base_name
            for idx, sl in enumerate(tasks, 1):
                wname = f"{base_name}-{idx}"
                if not SWARM_NAME_RE.match(wname):
                    raise ValueError(f"Sharded worker name too long: {wname!r}")
                flow_hint = ("\n若遇阻需要交接，仅最终回复 [handoff] 和已完成内容、余项及原因。禁止扩大任务范围。" if _plan_id else "")
                slices.append((wname, f"{clean_brief}\n\n[分片目标 #{idx}]\n{str(sl).strip()}{flow_hint}"))
        elif count > 1:
            group_name = base_name
            if owned_files(clean_brief) and clean_role == "worker" and perm_mode != "readonly_plan":
                raise ValueError("文件归属冲突：批量派发时请在各自的分工中分别声明文件。")
            claimed = {
                path for m in self._reviews.members(room_id, roster)
                if m["role"] == "worker" and m["state"] != "killed" and m["permMode"] != "readonly_plan"
                and m["reviewStatus"] not in ("merged", "superseded")
                for path in owned_files(m["brief"])
            }
            scopes = file_shards(str(room.get("cwd") or ""), count, claimed)
            for idx in range(1, count + 1):
                wname = f"{base_name}-{idx}"
                if not SWARM_NAME_RE.match(wname):
                    raise ValueError(f"Sharded worker name too long: {wname!r}")
                if not scopes[idx-1]:
                    empty_scopes.add(wname)
                slices.append((wname, shard_brief(clean_brief, idx, count, scopes[idx-1])))
        else:
            slices.append((base_name, clean_brief))

        # Bind each author to one reviewer before admitting the roster and its launch commands.
        assignments: dict[str, str] = {}
        if reviewers:
            for i, (wname, wbrief) in enumerate(slices):
                reviewer = reviewers[i % len(reviewers)]
                assignments[wname] = reviewer
                slices[i] = (wname, wbrief + f"\n指定验收员：{reviewer}。完成后回复 @coordinator [done] 和检查证据，由宿主转交。")
        for verifier_name in new_reviewers:
            authors = ", ".join(n for n, reviewer in assignments.items() if reviewer == verifier_name)
            slices.append((verifier_name, (
                f"独立只读验收员，负责 {authors}。目标：{clean_brief[:500]}。"
                "先待命，收到带编号的 [review] 后逐项检查对应工作树和提交，使用 [pass] 或 [rework] 反馈。"
            )))

        existing_all = {m["name"]: m for m in roster}
        for wname, _ in slices:
            if wname in existing_all:
                st_cur = existing_all[wname]["state"]
                raise ValueError(
                    f"成员名 `{wname}` 已存在（状态：{st_cur}；已 kill 的名字不可复用，请换用 `{wname}-2` 等新名称）。"
                )

        # Use the requested model or the configured vendor default.
        eff_model = (model or "").strip()
        eff_effort = (effort or "").strip().lower()
        if not eff_model and clean_vendor != "antigravity" and str(slot_cfg.get("vendor") or "").lower() == clean_vendor:
            eff_model = str(slot_cfg.get("model") or "").strip()
        if not eff_effort and str(slot_cfg.get("vendor") or "").lower() == clean_vendor:
            eff_effort = str(slot_cfg.get("effort") or "").strip().lower()
        if clean_vendor == "api":
            if not re.fullmatch(r"api-[A-Za-z0-9_-]+", eff_model):
                raise ValueError("请指定有效的 API 配置 ID。")
        elif clean_vendor == "antigravity":
            eff_model = eff_model or DEFAULT_AG_MODEL
        elif clean_vendor == "claude":
            eff_model = eff_model or str(room.get("claudeModel") or "claude-opus-5-5")
        else:
            eff_model = eff_model or str(room.get("codexModel") or "gpt-6.3-astra")

        if clean_role == "verifier" and fork_from:
            raise PermissionError("验收员须使用独立会话，不能继承派单者或其他成员的上下文。")
        # Resolve optional fork sessionRef
        fork_sid = ""
        if fork_from:
            src_m = existing_all.get(fork_from.strip().lower())
            if src_m and src_m["vendor"] == clean_vendor and src_m.get("sessionRef"):
                fork_sid = str(src_m["sessionRef"])

        repo_cwd = str(room.get("cwd") or DEFAULT_CWD)
        chan_list = ["main"]
        for ch in (channels or []):
            c = str(ch).strip().lstrip("#").lower()
            if c and c not in chan_list:
                chan_list.append(c)
        primary_ch = next((c for c in chan_list if c != "main"), "main")

        created_members: list[dict[str, Any]] = []
        posts_created: list[dict[str, Any]] = []
        head_before = self._hub.get_swarm_board_head(room_id)
        with self._hub.swarm_admission(room_id, [wname for wname, _ in slices], clean_role, group_name=group_name) as conn:
            if _plan_id:
                self._plans.consume(conn, room_id, _plan_id, clean_brief, tasks or [])
            for wname, wbrief in slices:
                verifier = _kickoff_verifier if wname in new_reviewers else None
                member_role = "verifier" if verifier else clean_role
                member_vendor = verifier["vendor"] if verifier else clean_vendor
                member_ws = verifier["workspace"] if verifier else clean_ws
                separate_workspace = member_ws in ("share", "branch") and member_role in ("worker", "verifier")
                mem = self._hub.upsert_swarm_member(
                    room_id,
                    wname,
                    role=member_role,
                    vendor=member_vendor,
                    engine="agy_cli" if member_vendor == "antigravity" else "cli",
                    model=verifier["model"] if verifier else eff_model,
                    effort=verifier.get("effort", "") if verifier else eff_effort,
                    perm_mode="readonly_plan" if wname in empty_scopes or member_role in ("verifier", "monitor") else perm_mode,
                    workspace_mode="share" if separate_workspace else "inherit",
                    workspace_path="" if separate_workspace else (
                        str(self._swarm_view_dir(room_id)) if clean_role == "narrator" else repo_cwd
                    ),
                    state="waiting",
                    brief=wbrief,
                    group_name="" if verifier else group_name,
                    channels=chan_list,
                    parked_since_seq=head_before,
                    parked_mentions_only=(clean_role != "narrator"),
                    wake_narrator=clean_role == "narrator",
                    _conn=conn,
                )
                created_members.append(mem)
                if wname in assignments:
                    self._reviews.assign(conn, room_id, wname, assignments[wname])

                if clean_role in ("worker", "verifier"):
                    post = self._hub.add_swarm_post(
                        room_id,
                        "coordinator",
                        f"@{wname} {wbrief}",
                        channel=primary_ch,
                        mentions=[wname],
                        is_done=False,
                        mirror_to_messages=True,
                        author_vendor=room_roles(room)[0],
                        startup_member=wname,
                        fork_from_session="" if member_role == "verifier" else fork_sid,
                        _conn=conn,
                    )
                    post.pop("commandId")
                    posts_created.append(post)

            if _plan_id:
                self._plans.admitted(conn, room_id, _plan_id, [m for m in created_members if m["role"] == "worker"])
            guard_files(conn, room_id, created_members)

        # Auto-attach authentic LLM narrator & monitor on first Swarm worker expansion (per blueprint/room toggles)
        auto_attached: list[str] = []
        if auto_spawn_helpers and clean_role in ("worker", "verifier"):
            hp_cfg = bp.get("helpers") or {}
            hp_vendor = str(hp_cfg.get("vendor") or "codex").strip().lower()
            if hp_vendor not in ("antigravity", "claude", "codex", "api"):
                hp_vendor = "codex"
            hp_engine = "agy_cli" if hp_vendor == "antigravity" else "cli"
            hp_model = str(hp_cfg.get("model") or "").strip() or (
                DEFAULT_AG_MODEL if hp_vendor == "antigravity" else ("claude-opus-5-5" if hp_vendor == "claude" else "gpt-6.2-sol")
            )
            want_narr = bool(hp_cfg.get("autoNarrator", True) and room.get("swarmAutoNarrator", True))
            want_mon = bool(hp_cfg.get("autoMonitor", True) and room.get("swarmAutoMonitor", True))
            live_roles = {m["role"] for m in self._hub.list_swarm_members(room_id, include_killed=False)}
            has_narr, has_mon = "narrator" in live_roles, "monitor" in live_roles
            if want_narr and not has_narr:
                n_name = self._next_helper_name(room_id, "narrator")
                self._hub.upsert_swarm_member(
                    room_id,
                    n_name,
                    role="narrator",
                    vendor=hp_vendor,
                    engine=hp_engine,
                    model=hp_model,
                    effort=str(hp_cfg.get("effort") or ""),
                    perm_mode="full_access",
                    workspace_mode="inherit",
                    workspace_path=str(self._swarm_view_dir(room_id)),
                    state="waiting",
                    brief="Swarm Narrator: maintain view.json / prefs.md without posting to board.",
                    channels=["main"],
                    parked_since_seq=0,
                    parked_mentions_only=False,
                    wake_narrator=True,
                )
                auto_attached.append(n_name)
            if want_mon and not has_mon:
                m_name = self._next_helper_name(room_id, "monitor")
                cur_head = self._hub.get_swarm_board_head(room_id)
                self._hub.upsert_swarm_member(
                    room_id,
                    m_name,
                    role="monitor",
                    vendor=hp_vendor,
                    engine=hp_engine,
                    model=hp_model,
                    effort=str(hp_cfg.get("effort") or ""),
                    perm_mode="readonly_plan",
                    workspace_mode="inherit",
                    workspace_path=repo_cwd,
                    state="waiting",
                    brief="Swarm Stall Monitor: wake on 3-min timer when stalled; post only to break a stall.",
                    channels=["main"],
                    parked_since_seq=cur_head,
                    parked_mentions_only=True,
                )
                auto_attached.append(m_name)
        self._drain_swarm_commands(room_id=room_id)
        names = {m["name"] for m in created_members}
        refreshed = {m["name"]: m for m in self._hub.list_swarm_members(room_id, ensure=False) if m["name"] in names}
        added = self._reviews.members(room_id, [refreshed.get(m["name"], m) for m in created_members])
        failures = {m["name"]: m["lastError"] for m in added if m["lastError"]}
        phase = "failed" if failures else "registered" if not any(m["state"] == "working" for m in added) else "starting"
        return {
            "ok": not failures, "launchStatus": phase, "launchErrors": failures,
            **({"error": "启动失败：" + str(failures)} if failures else {}),
            "roomId": room_id,
            "added": added,
            "autoAttachedHelpers": auto_attached,
            "posts": posts_created,
            "boardHead": self._hub.get_swarm_board_head(room_id),
        }

    @_serialize_roster_change
    def kickoff_default_swarm(
        self,
        *,
        room_id: str,
        goal: str,
        title: str = "",
        tasks: list[str] | None = None,
        n: int | None = None,
        force_direct: bool = False,
        acceptance_criteria: str = "",
        plan_id: str = "",
        council: bool = False,
    ) -> dict[str, Any]:
        """Kick off a Swarm following the room's effective default blueprint (meeting_then_spawn or direct_spawn)."""
        room = self._hub.ensure_default_swarm_state(room_id)
        resolved = self._hub.resolve_room_swarm_blueprint(room_id)
        bp = resolved["effective"]
        clean_goal = (goal or "").strip()
        if not clean_goal:
            raise ValueError("kickoff 需要提供 goal（本轮目标说明）")
        if acceptance_criteria.strip():
            clean_goal += "\n验收标准：" + acceptance_criteria.strip()
        pl = bp.get("planner") or {}
        im = bp.get("implementer") or {}
        vr = bp.get("verifier") or {}
        clean_tasks = [str(t).strip() for t in (tasks or []) if str(t).strip()]
        impl_count = len(clean_tasks) or int(n if n is not None else im.get("count") or 2)
        if not 1 <= impl_count <= SWARM_MAX_WORKERS:
            raise ValueError(f"每批需新增 1 到 {SWARM_MAX_WORKERS} 名实施成员，收到 {impl_count}。")
        roster = self._hub.list_swarm_members(room_id, include_killed=True)
        existing_live = {m["name"]: m for m in roster if m["state"] != "killed"}

        if council:
            if force_direct or clean_tasks or plan_id or not pl.get("enabled"):
                raise ValueError("多人协商需要启用规划员，且不能同时提交直接派单或指定分工。")
            has_verifier = any(m["role"] == "verifier" for m in existing_live.values())
            _require_worker_seats(room, roster, max(3, 1 + impl_count + int(bool(vr.get("enabled")) and not has_verifier)))
            result = self._plans.begin_council(room, goal.strip(), title, impl_count, acceptance_criteria.strip(), bp)
            self._drain_swarm_commands(room_id=room_id)
            return result

        # Phase 1: Short kickoff meeting with Planner when configured and no explicit task slices passed yet
        if bp.get("kickoffMode") == "meeting_then_spawn" and not force_direct and not clean_tasks and pl.get("enabled"):
            planner_name = next((
                nm for nm, m in existing_live.items()
                if (nm == "planner" or nm.startswith("planner-"))
                and m["role"] == "worker" and m["permMode"] == "readonly_plan"
            ), "")
            if not planner_name:
                _require_worker_seats(room, roster, 1)
            if title:
                self.set_title(room_id, title)
            new_pl_name = planner_name or self._next_helper_name(room_id, "planner")
            meeting_id = self._plans.begin(room_id, new_pl_name, goal.strip(), title, impl_count, acceptance_criteria.strip())
            meeting_brief = (
                f"【会前短会 · 方案与边界对齐】\n"
                f"目标：{clean_goal}\n"
                f"拟派实施编队：{impl_count}× {im.get('vendor')}/{im.get('model')} (workspace={im.get('workspace')})\n"
                f"只读核查。给出恰好 {impl_count} 条互不重叠的分工，各自写明文件、职责、禁改边界和验收标准。"
                "本轮不发板，不调用派群工具。最终回复必须仅含 [plan] 和一份 JSON，宿主核对后自动派发或申请确认。"
                "此格式优先于普通交单规则。示例（按实际人数填写 tasks）\n"
                + '[plan] {"planId":"' + meeting_id + '","tasks":["第一个分工","第二个分工"]}'
            )
            if planner_name:
                self._hub.update_room(room_id, swarmEnabled=True, swarmDone=False)
                post_res = self.post_message(
                    room_id=room_id,
                    author="coordinator",
                    channel="main",
                    text=f"@{planner_name} {meeting_brief}",
                )
                return {
                    "ok": True,
                    "phase": "meeting",
                    "planner": planner_name,
                    "planId": meeting_id,
                    "reusedPlanner": True,
                    "post": post_res.get("post"),
                    "blueprint": bp,
                    "summary": resolved["summary"],
                }
            add_res = self.add_workers(
                room_id=room_id,
                name=new_pl_name,
                role="worker",
                vendor=str(pl.get("vendor") or "claude"),
                model=str(pl.get("model") or ""),
                effort=str(pl.get("effort") or ""),
                perm_mode="readonly_plan",
                workspace=str(pl.get("workspace") or "inherit"),
                brief=meeting_brief,
                auto_spawn_helpers=True,
            )
            return {
                "ok": add_res["ok"],
                "phase": "meeting" if add_res["ok"] else "failed",
                "launchStatus": add_res["launchStatus"],
                "launchErrors": add_res["launchErrors"],
                "planner": new_pl_name,
                "planId": meeting_id,
                "reusedPlanner": False,
                "added": add_res.get("added"),
                "autoAttachedHelpers": add_res.get("autoAttachedHelpers"),
                "blueprint": bp,
                "summary": resolved["summary"],
            }

        # Phase 2: Direct dispatch of default blueprint Implementer(s) + optional Verifier
        reviewers, new_reviewers, warning = reviewer_plan(room, roster, impl_count) if vr.get("enabled") else ([], [], "")
        _require_worker_seats(room, roster, impl_count + max(0, len(new_reviewers) - 1), new_verifier=bool(new_reviewers))
        if title:
            self.set_title(room_id, title)
        existing_all = {m["name"] for m in roster}
        impl_base = "impl"
        if impl_base in existing_all or f"{impl_base}-1" in existing_all:
            seq = 2
            while f"impl{seq}" in existing_all or f"impl{seq}-1" in existing_all:
                seq += 1
            impl_base = f"impl{seq}"

        impl_res = self.add_workers(
            room_id=room_id,
            name=impl_base,
            role="worker",
            vendor=str(im.get("vendor") or "codex"),
            model=str(im.get("model") or ""),
            effort=str(im.get("effort") or ""),
            perm_mode=str(im.get("permMode") or "full_access"),
            workspace=str(im.get("workspace") or "share"),
            brief=clean_goal,
            tasks=clean_tasks if clean_tasks else None,
            n=impl_count if not clean_tasks else 1,
            auto_spawn_helpers=True,
            _kickoff_verifier=vr,
            _reviewers=reviewers,
            _new_reviewers=new_reviewers,
            _plan_id=plan_id,
        )

        return {
            "ok": impl_res["ok"],
            "phase": "dispatched" if impl_res["ok"] else "failed",
            "launchStatus": impl_res["launchStatus"], "launchErrors": impl_res["launchErrors"],
            "reviewers": reviewers, "warning": warning,
            **({"error": impl_res["error"]} if not impl_res["ok"] else {}),
            "added": list(impl_res.get("added") or []),
            "autoAttachedHelpers": impl_res.get("autoAttachedHelpers"),
            "blueprint": bp,
            "summary": resolved["summary"],
        }

    def _next_helper_name(self, room_id: str, prefix: str) -> str:
        existing = {m["name"] for m in self._hub.list_swarm_members(room_id, include_killed=True)}
        if prefix not in existing:
            return prefix
        idx = 2
        while f"{prefix}-{idx}" in existing:
            idx += 1
        return f"{prefix}-{idx}"

    def post_message(
        self,
        *,
        room_id: str,
        text: str,
        author: str = "coordinator",
        channel: str = "",
    ) -> dict[str, Any]:
        self._hub.ensure_default_swarm_state(room_id)
        clean_author = (author or "coordinator").strip().lower()
        mem = self._hub.get_swarm_member(room_id, clean_author)
        if mem and mem["role"] == "narrator":
            raise PermissionError("Narrator is forbidden from posting to the board.")
        clean_ch = (channel or "").strip().lstrip("#").lower()
        if not clean_ch:
            if mem:
                non_main = [c for c in mem["channels"] if c != "main"]
                clean_ch = non_main[0] if non_main else "main"
            else:
                clean_ch = "main"

        mentions = parse_board_mentions(text)
        shots = parse_board_screenshots(text)
        is_done = bool(re.search(r"\[done\]", text, re.IGNORECASE))
        with self._command_lock:
            post = self._hub.add_swarm_post(
                room_id,
                clean_author,
                text,
                channel=clean_ch,
                mentions=mentions,
                is_done=is_done,
                screenshots=shots,
                mirror_to_messages=True,
                author_vendor=str(mem["vendor"]) if mem else ("panel" if clean_author == "user" else "antigravity"),
            )
            command_id = post.pop("commandId")
            if not command_id:
                return {"ok": True, "post": post, "woken": [], "queued": False}
            result = self._drain_swarm_commands(room_id=room_id, through=command_id)
        return {"ok": True, "post": post, "woken": (result or {}).get("woken", []), "queued": result is None}

    def read_board(
        self,
        *,
        room_id: str,
        since: int = 0,
        channel: str = "",
        limit: int = 100,
        status: bool = False,
        as_member: str = "coordinator",
    ) -> dict[str, Any]:
        self._hub.ensure_default_swarm_state(room_id)
        if status:
            return self.get_status(room_id)
        mem = self._hub.get_swarm_member(room_id, as_member)
        see_all = (as_member == "coordinator") or bool(mem and mem["role"] in ("coordinator", "narrator", "monitor"))
        res = self._hub.read_swarm_board(
            room_id,
            since=since,
            channel=channel or ("*" if see_all else ""),
            member_channels=None if (see_all or channel) else ((mem or {}).get("channels") or ["main"]),
            limit=limit,
        )
        if mem and res["posts"]:
            self._hub.acknowledge_swarm_posts(room_id, mem["name"], res["posts"])
        return {"ok": True, "roomId": room_id, **res}

    def switch_member_model(
        self,
        *,
        room_id: str,
        name: str,
        model: str,
        vendor: str = "",
        effort: str = "",
        reason: str = "",
    ) -> dict[str, Any]:
        clean_name = (name or "coordinator").strip().lower()
        return self._request_swarm_command(
            room_id, "model", clean_name, model=model, vendor=vendor, effort=effort, reason=reason,
        )

    def _switch_member_model(
        self, room_id: str, clean_name: str, model: str, vendor: str, effort: str, reason: str,
    ) -> dict[str, Any]:
        mem = self._hub.get_swarm_member(room_id, clean_name)
        if mem is None:
            raise ValueError(f"Swarm member not found: {clean_name}")
        if mem["state"] == "killed":
            raise ValueError(f"Member `{clean_name}` is killed and cannot be switched.")
        if mem["state"] == "working":
            raise ValueError(f"Member `{clean_name}` is currently working; wait for it to stop or interrupt first.")
        next_vendor = (vendor or mem["vendor"]).strip().lower()
        if clean_name == "coordinator":
            raise ValueError("总指挥模型和厂商请在频道设置中切换。")
        if next_vendor not in ("antigravity", "claude", "codex", "api"):
            raise ValueError(f"Invalid vendor: {next_vendor!r}")
        next_model = (model or "").strip()
        if next_vendor == "api" and not re.fullmatch(r"api-[A-Za-z0-9_-]+", next_model):
            raise ValueError("请指定有效的 API 配置 ID。")
        if not next_model:
            next_model = DEFAULT_AG_MODEL if next_vendor == "antigravity" else ("claude-opus-5-5" if next_vendor == "claude" else "gpt-6.2-sol")
        next_engine = "agy_cli" if next_vendor == "antigravity" else "cli"
        patch: dict[str, Any] = {
            "vendor": next_vendor,
            "engine": next_engine if clean_name != "coordinator" else mem["engine"],
            "model": next_model,
            "quotaError": "",
            "lastError": "",
            "retryAfterMs": 0,
        }
        if effort:
            patch["effort"] = effort.strip()
        # Reset sessionRef only if vendor actually changed
        if next_vendor != mem["vendor"] or next_vendor == "api":
            patch["sessionRef"] = ""
        updated = self._hub.update_swarm_member(room_id, clean_name, **patch)
        if clean_name != "narrator":
            note = f"模型已切换为 `{next_vendor}/{next_model}`" + (f"（原因：{reason}）" if reason else "")
            self._hub.add_swarm_post(
                room_id,
                "coordinator",
                f"@{clean_name} [model-switch] {note}，请继续之前的工作。",
                channel="main",
                mentions=[clean_name],
                mirror_to_messages=True,
                author_vendor="antigravity",
            )
        return {"ok": True, "member": updated}

    def kill_member(
        self,
        *,
        room_id: str,
        name: str,
        force: bool = False,
        expected_members: list[str] | None = None,
    ) -> dict[str, Any]:
        clean = target_name(name)
        return self._request_swarm_command(room_id, "kill", clean, force=force, expectedMembers=expected_members)

    def _kill_member(self, room_id: str, clean: str, force: bool, expected_members: list[str] | None = None) -> dict[str, Any]:
        clean = target_name(clean)
        room = self._hub.get_or_create_room(room_id)
        repo_cwd = str(room.get("cwd") or DEFAULT_CWD)
        all_live = self._hub.list_swarm_members(room_id, include_killed=False)
        direct = [m for m in all_live if m["name"] == clean]
        group = [m for m in all_live if m["groupName"] == clean]
        if direct and group:
            raise ValueError("成员与组同名，请明确选择单个成员。")
        targets = direct or group
        if any(m["role"] == "coordinator" for m in targets):
            raise ValueError("禁止让总指挥退场。")
        actual = sorted(m["name"] for m in targets)
        if group and (not isinstance(expected_members, list) or sorted(str(n) for n in expected_members) != actual):
            return {"ok": False, "needsConfirmation": True, "expectedMembers": actual,
                    "error": "请核对本组退场名单，并携带相同的 expectedMembers 再次提交。"}
        if not targets:
            raise ValueError(f"No live member or group named `{clean}`")

        # First check worktree safety for ALL targets before killing any
        for m in targets:
            if m["workspaceMode"] == "share" and m["workspacePath"] and not force:
                st = inspect_worktree_status(repo_cwd, m["workspacePath"], m["workspaceBranch"], m["baseCommit"])
                if st["hasUnsavedWork"]:
                    raise RuntimeError(
                        f"成员 `{m['name']}` 的独立 worktree ({m['workspaceBranch']}) 存在未提交({st['dirtyCount']})或未合入({st['unmergedCount']})改动，"
                        f"已拦截销毁！请先调用 hub_swarm(action='merge', name='{m['name']}') 合入，或确认丢弃后传 force=true。"
                    )

        killed: list[str] = []
        for m in targets:
            self._interrupt_member(room_id, m["name"])
            if m["workspaceMode"] == "share" and m["workspacePath"]:
                result = remove_worktree(
                    repo_cwd,
                    m["workspacePath"],
                    m["workspaceBranch"],
                    base_commit=m["baseCommit"],
                    force=force,
                )
                if not (result.get("ok") and result.get("removed")):
                    raise RuntimeError(result.get("error") or f"Failed to remove worktree for {m['name']}")
            self._hub.update_swarm_member(
                room_id, m["name"], state="killed", activeStartedMs=0, workspacePath="",
            )
            killed.append(m["name"])
        return {"ok": True, "killed": killed}

    def _verified_head(self, room: dict[str, Any], member: dict[str, Any], *, quick: bool = False) -> str:
        if member["workspaceMode"] != "share":
            return ""
        root = str(room.get("cwd") or DEFAULT_CWD)
        worktree = validate_worktree(root, member["workspacePath"], member["workspaceBranch"],
                                     room_id=room["id"], member_name=member["name"])
        if quick:
            from git_checkpoint_service import _status_paths
            dirty = bool(_status_paths(Path(member["workspacePath"])))
            if worktree.get("baseCommit") != member["baseCommit"]:
                raise ValueError("工作树基线与成员登记不一致。")
        else:
            dirty = bool(inspect_worktree_status(root, member["workspacePath"], member["workspaceBranch"],
                                                  member["baseCommit"])["dirtyCount"])
        if dirty:
            raise RuntimeError("工作树仍有未提交的改动，请在成员详情点击「本地提交」，核对文件后再交验。")
        paths = owned_files(member.get("brief", ""))
        if paths:
            from git_checkpoint_service import _run_git_env
            base, head = worktree.get("baseCommit"), worktree["headSha"]
            if not base or not all(re.fullmatch(r"[a-fA-F0-9]{40,64}", sha) for sha in (base,head)):
                raise RuntimeError("工作树缺少可核验的基线或提交。")
            rc, changed, err = _run_git_env(Path(member["workspacePath"]), [
                "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", base, head, "--",
            ])
            if rc:
                raise RuntimeError("无法核对分工文件：" + err[:400])
            for path in changed.split("\0"):
                if path and not any(path == p or path.startswith(p + "/") for p in paths):
                    raise RuntimeError(f"提交超出独占文件范围：{path}。请重新确认归属并修正交付。")
        return worktree["headSha"]

    @staticmethod
    def _record_local_commit(db, rid: str, name: str, sha: str) -> None:
        db.execute("""UPDATE swarm_reviews SET status='pending',head_sha='',report_seq=0,
                      review_seq=0,note=? WHERE room_id=? AND worker=?""",
                   ("已本地提交 " + sha[:12] + "，尚未交验。", rid, name))
        db.execute("""UPDATE swarm_members SET updated_at_ms=?,
                      last_error=CASE WHEN last_error LIKE '[handoff]%' THEN '' ELSE last_error END
                      WHERE room_id=? AND name=?""", (now_ms(), rid, name))

    def _restore_unchanged_review(self, room: dict, worker: dict, previous: dict) -> bool:
        """Reattach only the original signed receipt after an evidence-only follow-up."""
        rid, name = room["id"], worker["name"]
        status, head = previous["reviewStatus"], previous["reviewHead"]
        seq, ticket, verifier = previous["reviewSeq"], previous["reviewTicket"], previous["reviewer"]
        if (status not in ("approved", "merged") or not seq or not ticket or not head or verifier == name
                or worker["workspaceMode"] != "share" or worker["roomId"] != rid):
            return False
        if self._verified_head(room, worker, quick=True) != head:
            return False
        with self._hub._swarm_write(rid) as db:
            current, _ = self._hub._swarm_binding(db, rid)
            row = db.execute("SELECT * FROM swarm_members WHERE room_id=? AND name=?", (rid, name)).fetchone()
            m = self._hub._row_to_swarm_member(row) if row else None
            if (not m or m["state"] != "waiting" or m["activeStartedMs"] or m["role"] != "worker"
                    or any(current[k] != room[k] for k in ("cwd", "commanderGeneration", "rewindAtMs"))
                    or any(m[k] != worker[k] for k in ("createdAtMs", "brief", "baseCommit", "workspacePath",
                                                        "workspaceMode", "workspaceBranch"))):
                return False
            self._reviews.check_identity(db, rid, verifier, historical=True)
            # Verify the original ticket's author, worker, branch and full SHA, not a quoted hash.
            post = db.execute("SELECT text,ts_ms FROM swarm_board_posts WHERE room_id=? AND seq=? AND author='coordinator'",
                              (rid, ticket)).fetchone()
            scope = (f"@{verifier} [review] #{ticket} 请只读复核 {name} 的第 {previous['reviewAttempt']} 次交付。\n"
                     f"目录 {m['workspacePath']}，分支 {m['workspaceBranch']}，提交 {head}。\n")
            if (not post or post["ts_ms"] < m["createdAtMs"] or not post["text"].startswith(scope)
                    or self._reviews._proof(db, rid, verifier, "pass", name, ticket, previous["reviewNote"], seq) != seq):
                return False
            changed = db.execute("""UPDATE swarm_reviews SET status=?,head_sha=?,report_seq=?,note=?
                       WHERE room_id=? AND worker=? AND status='pending' AND head_sha='' AND note=''
                         AND report_seq=0 AND review_seq=? AND verifier=? AND attempt=?""",
                       (status, head, ticket, previous["reviewNote"], rid, name, seq, verifier, previous["reviewAttempt"]))
            return changed.rowcount == 1

    def _auto_commit_turn(self, room: dict, member: dict, start_head: str, reviewer: str, reply: str) -> str:
        """Only the current launch's successful final reply can enter here, never a post or a poll."""
        from git_checkpoint_service import worker_commit

        rid, name = room["id"], member["name"]
        lines = reply.splitlines()
        subject = re.fullmatch(r"(?:@coordinator\s+)?\[commit\]\s+(.+)", lines[0], re.I)
        manifest = re.fullmatch(r"\[files\]\s+(.+)", lines[1].strip(), re.I) if len(lines) > 1 else None
        if (not subject or not manifest or not subject[1].strip() or
                re.search(r"\[(?:error|quota|handoff|done|pass|rework|stall)\]", reply, re.I)
                or re.search(r"(?im)^\s*(?:@coordinator\s+)?\[(?:commit|files)\]", "\n".join(lines[2:]))):
            raise ValueError("未收到完整的提交说明和交付清单。")
        paths = [p.strip().strip("`").replace("\\", "/").removeprefix("./")
                 for p in manifest[1].split("|")]
        if not all(paths) or len(paths) != len(set(paths)):
            raise ValueError("交付清单有空路径或重复路径。")
        title = " ".join(subject[1].split())[:160]

        def check_live(db):
            current, _ = self._hub._swarm_binding(db, rid)
            if (not current["swarmEnabled"] or current["swarmDone"] or
                    current["commitPolicy"] not in ("auto", "auto_review") or
                    any(current[k] != room[k] for k in ("commitGeneration", "commitPolicy", "cwd",
                                                         "commanderGeneration", "relayRound", "rewindAtMs"))):
                raise ValueError("本轮启动后频道或提交方式已变化。")
            row = db.execute("SELECT * FROM swarm_members WHERE room_id=? AND name=?", (rid, name)).fetchone()
            m = self._hub._row_to_swarm_member(row) if row else None
            if (not m or m["state"] != "waiting" or m["activeStartedMs"] or m["role"] != "worker"
                    or m["workspaceMode"] != "share" or _worker_readonly(m["role"], m["permMode"], m["vendor"], current)
                    or any(m[k] != member[k] for k in ("createdAtMs", "vendor", "brief", "workspacePath",
                                                        "workspaceBranch", "baseCommit"))):
                raise ValueError("执行员身份、权限或工作树已变化。")
            prior = db.execute("SELECT * FROM swarm_reviews WHERE room_id=? AND worker=?", (rid, name)).fetchone()
            if prior and prior["status"] != "pending":
                raise ValueError("本次交付已转交或验收状态已变化。")
            return current, m, prior

        # Stage once in a private index. Serialize just the final decision, Git write and receipt.
        with ExitStack() as stack:
            db = None

            def authorize(head: str) -> None:
                nonlocal db
                if not start_head or head != start_head:
                    raise ValueError("执行期间分支版本已变化。")
                db = stack.enter_context(self._hub._swarm_write(rid))
                check_live(db)
                guard_files(db, rid, [member], delivery=paths)

            result = worker_commit(room, member, owned_files(member["brief"]), message=f"{name}: {title}",
                                   manifest=paths, authorize=authorize)
            if db is None:
                raise RuntimeError("未核实自动提交权限。")
            sha = result["commitSha"]
            self._record_local_commit(db, rid, name, sha)
        notice = f"已自动提交 {sha[:12]} · {result['fileCount']} 个文件 · {title}"
        if room["commitPolicy"] != "auto_review":
            return notice + "。待手动发起独立验收。"
        # A failed review request must not relabel a real commit as failed, or trigger another commit.
        try:
            if not reviewer:
                raise ValueError("未指定独立验收员。")
            if self._verified_head(room, member, quick=True) != sha:
                raise ValueError("提交后分支已变化。")
            with self._hub._swarm_write(rid) as db:
                current, m, prior = check_live(db)
                if (not prior or prior["verifier"] != reviewer
                        or not prior["note"].startswith("已本地提交 " + sha[:12])):
                    raise ValueError("原验收员或交付记录已变化。")
                ticket = self._reviews.request(current, m, reviewer, sha, reply[:5000], only_assignee=True, _conn=db)
            return notice + f"。已送独立验收员 {reviewer}，交验 #{ticket['reviewTicket']}。"
        except Exception as exc:
            return notice + f"。自动交验未发起，请核对后手动送验。{str(exc)[:240]}"

    @_serialize_roster_change
    def commit_worker(self, *, room_id: str, name: str, preview_id: str = "", message: str = "") -> dict[str, Any]:
        """A panel-confirmed local commit never dispatches a worker or accepts its output."""
        from git_checkpoint_service import worker_commit
        from contextlib import nullcontext

        name = target_name(name)
        with (self._hub._swarm_write(room_id) if preview_id else nullcontext()) as db:
            room = self._hub.get_room(room_id)
            m = self._hub.get_swarm_member(room_id, name)
            if (not room or not m or m["role"] != "worker" or m["state"] not in ("waiting", "stopped")
                    or m["activeStartedMs"] or m["workspaceMode"] != "share" or not m["workspaceBranch"]
                    or _worker_readonly(m["role"], m["permMode"], m["vendor"], room)):
                raise ValueError("仅可提交已停止执行、可写且有独立工作树的执行员。")
            review = self._reviews.get(room_id, name)
            if review["reviewStatus"] in ("superseded", "in_review", "approved", "merged"):
                raise ValueError("该任务已转交、正在验收或已经验收通过。")
            result = worker_commit(room, m, owned_files(m["brief"]), expected=preview_id, message=message)
            if db is not None:
                self._record_local_commit(db, room_id, name, result["commitSha"])
            return result

    @_serialize_roster_change
    def review_submissions(self, *, room_id: str, targets: list[dict[str, Any]]) -> dict[str, Any]:
        """Open all confirmed review tickets together so a shared verifier gets one wake."""
        from concurrent.futures import ThreadPoolExecutor

        room = self._hub.get_room(room_id)
        if (not room or not room["swarmEnabled"] or room["swarmDone"] or not isinstance(targets, list)
                or not 1 <= len(targets) <= SWARM_MAX_WORKERS):
            raise ValueError("请核对频道和交验名单。")
        requests = {}
        for target in targets:
            if not isinstance(target, dict):
                raise ValueError("交验名单无效。")
            name = target_name(str(target.get("name") or ""))
            sha = str(target.get("headSha") or "")
            if name in requests or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
                raise ValueError("交验名单重复或缺少完整提交号。")
            requests[name] = (sha, target_name(str(target.get("reviewer") or "")))

        def check(name: str) -> dict[str, Any]:
            m = self._hub.get_swarm_member(room_id, name)
            sha, verifier = requests[name]
            r = self._reviews.get(room_id, name)
            if (not m or m["state"] not in ("waiting", "stopped") or m["role"] != "worker"
                    or m["workspaceMode"] != "share" or m["activeStartedMs"] or r["reviewer"] != verifier
                    or r["reviewStatus"] not in ("pending", "in_review")):
                raise ValueError(f"{name} 未处于待交验状态，或原验收员已变更。")
            if (sha == m["baseCommit"] or self._verified_head(room, m, quick=True) != sha
                    or (r["reviewNote"].startswith("已本地提交 ") and not r["reviewNote"].startswith("已本地提交 " + sha[:12]))
                    or (r["reviewStatus"] == "in_review" and r["reviewHead"] != sha)):
                raise ValueError(f"{name} 分支或提交已变化，请重新核对。")
            return m

        with ThreadPoolExecutor(max_workers=min(3, len(requests))) as pool:
            members = list(pool.map(check, requests))
        receipts = []
        with self._hub._swarm_write(room_id) as db:
            current = self._hub.get_room(room_id)
            if not current or any(current[k] != room[k] for k in ("commanderGeneration", "relayRound", "cwd")):
                raise ValueError("频道或总指挥已变化，请重新核对。")
            for m in members:
                name = m["name"]
                sha, verifier = requests[name]
                prior = db.execute("SELECT * FROM swarm_reviews WHERE room_id=? AND worker=?", (room_id,name)).fetchone()
                if (not prior or prior["verifier"] != verifier or prior["status"] not in ("pending", "in_review")
                        or (prior["status"] == "in_review" and prior["head_sha"] != sha)
                        or self._hub.get_swarm_member(room_id, name) != m):
                    raise ValueError(f"{name} 的交验状态已变化，请刷新重试。")
                summary = ("仅只读复核本次提交，逐项检查上一轮的返工要求和对应回归。每席单独给回执。"
                           "不要改文件、派单、合入、推送或点名执行员。")
                receipt = self._reviews.request(current, m, verifier, sha, summary, _conn=db)
                receipts.append({"name": name, **receipt})
        return {"ok": True, "receipts": receipts}

    @_serialize_roster_change
    def request_review(self, *, room_id: str, name: str, reviewer: str = "", summary: str = "", manual: bool = True) -> dict[str, Any]:
        name = target_name(name)
        room = self._hub.get_room(room_id)
        worker = self._hub.get_swarm_member(room_id, name)
        if not room or not worker or worker["role"] != "worker" or worker["state"] not in ("waiting", "stopped"):
            raise ValueError("仅可交验已结束当前执行的在场执行员。")
        candidates = [m["name"] for m in self._hub.list_swarm_members(room_id, include_killed=False)
                      if m["role"] == "verifier"]
        original = self._reviews.get(room_id, name)
        if original["reviewStatus"] == "superseded":
            raise ValueError("该任务已转交给替补成员。")
        assigned = original["reviewer"]
        verifier = reviewer.strip().lower() or (assigned if assigned in candidates else next(iter(candidates), ""))
        if verifier not in candidates:
            raise ValueError("缺少独立验收员，请添加在场验收员后再交验。")
        return self._reviews.request(room, worker, verifier, self._verified_head(room, worker), summary or "请复核交付结果。", manual=manual)

    @_serialize_roster_change
    def retry_member(self, *, room_id: str, name: str) -> dict[str, Any]:
        name = target_name(name)
        mem = self._hub.get_swarm_member(room_id, name)
        if not mem or mem["state"] not in ("waiting", "stopped") or not mem["lastError"]:
            raise ValueError("仅可重试当前已失败且空闲的成员。")
        if mem["workspaceMode"] == "share" and mem["lastError"].startswith("[handoff]"):
            from git_checkpoint_service import worker_change_report
            if worker_change_report(self._hub.get_room(room_id), mem)["dirtyCount"]:
                raise ValueError("原工作树仍有未提交改动，请先核对频道顶部「待提交」，不要重启执行员。")
        self._hub.update_swarm_member(room_id, name, retryAfterMs=0)
        pending = self._hub.pending_swarm_posts(room_id, name, 1)
        if mem["role"] == "monitor":
            launched = self._wake_monitor_async(room_id, name)
        elif mem["role"] == "narrator":
            launched = self._wake_narrator_async(room_id, name, startup=True)
        else:
            launched = self._launch_member_turn(room_id, name, startup=not bool(pending))
        return {"ok": launched, "name": name, "launchStatus": "starting" if launched else "blocked"}

    @_serialize_roster_change
    def merge_approved_batch(self, *, room_id: str, plan: dict[str, Any]) -> dict[str, Any]:
        """Called only after consuming one panel authorization, never by the command queue."""
        mode = plan["mergeMode"]
        names = [e["name"] for e in plan["entries"]]
        snapshot = merge_snapshot(self._hub, room_id, names, require_ready=True)
        if mode not in ("merge", "cherry-pick") or {**snapshot, "mergeMode": mode} != plan:
            raise ValueError("合入名单、目标提交或验收回执已改变。未执行合入，请重新预览。")
        target = plan["targetHead"]
        completed = []
        for seat in plan["entries"]:
            try:
                room = self._hub.get_room(room_id)
                if (not room or room["swarmDone"] or not room["swarmEnabled"] or
                        any(room[k] != plan[k] for k in ("cwd", "commanderGeneration", "relayRound"))):
                    raise ValueError("频道绑定已变化。")
                result = self.merge_member_worktree(room_id=room_id, name=seat["name"], mode=mode,
                                                    expected=seat, expected_target=target)
                if not result.get("ok") or not result.get("targetHead"):
                    raise RuntimeError(result.get("error") or "Git 没有返回合入结果。")
                target = result["targetHead"]
                completed.append({"name": seat["name"], "headSha": seat["headSha"], "targetHead": target,
                                  "mergedCommits": result["mergedCommits"]})
            except Exception as exc:
                return {"ok": False, "phase": "stopped", "completed": completed, "failed": seat["name"],
                        "error": f"已合入 {len(completed)}/{len(names)} 席，在 @{seat['name']} 停止，后续未执行。{exc}"}
        return {"ok": True, "phase": "merged", "completed": completed, "targetBranch": plan["targetBranch"],
                "targetHead": target, "mergedCommits": sum(i["mergedCommits"] for i in completed)}

    @_serialize_roster_change
    def merge_member_worktree(
        self,
        *,
        room_id: str,
        name: str,
        mode: str = "diff",
        expected: dict[str, Any] | None = None,
        expected_target: str = "",
    ) -> dict[str, Any]:
        room = self._hub.get_or_create_room(room_id)
        repo_cwd = str(room.get("cwd") or DEFAULT_CWD)
        mem = self._hub.get_swarm_member(room_id, name)
        if mem is None:
            raise ValueError(f"Member not found: {name}")
        if mem["workspaceMode"] != "share" or not mem["workspaceBranch"]:
            raise ValueError(f"Member `{name}` is using shared `inherit` workspace (no worktree branch to merge).")
        if mode == "diff":
            return {
                "ok": True,
                "member": mem["name"],
                **inspect_worktree_status(repo_cwd, mem["workspacePath"], mem["workspaceBranch"], mem["baseCommit"]),
            }
        if mode not in ("merge", "cherry-pick"):
            raise ValueError(f"Invalid merge mode: {mode!r} (use diff, merge, or cherry-pick)")
        if mem["state"] not in ("waiting", "stopped") or name in self.active_members(room_id):
            raise RuntimeError("成员仍在工作或已退场，禁止合入。")
        review = self._reviews.require_approved(room_id, mem["name"])
        if expected and (mem["role"] != "worker" or mem["activeStartedMs"] or
                         mem["workspaceBranch"] != expected["branch"] or mem["workspacePath"] != expected["workspacePath"] or
                         mem["createdAtMs"] != expected["memberCreated"] or mem["baseCommit"] != expected["baseCommit"] or
                         any(review[k] != expected[k] for k in ("reviewHead", "reviewer", "reviewTicket", "reviewSeq"))):
            raise RuntimeError("该席或原验收回执在确认后已改变。")
        if self._verified_head(room, mem, quick=bool(expected)) != review["reviewHead"]:
            self._reviews.invalidate(room_id, mem["name"], blocked="验收后提交已变化。")
            raise RuntimeError("工作树提交与验收时不一致，请重新交验。")
        result = integrate_worktree(repo_cwd, mem["workspaceBranch"], mode=mode, expected_target=expected_target,
                                    worktree_path=mem["workspacePath"], expected_head=review["reviewHead"])
        if not result.get("ok") or not result.get("mergedCommits"):
            return {**result, "ok": False, "error": result.get("error") or "无可合入内容。"}
        with self._hub._swarm_write(room_id) as db:
            changed = db.execute("""UPDATE swarm_reviews SET status='merged' WHERE room_id=? AND worker=?
                                    AND head_sha=? AND status='approved' AND review_seq=? AND report_seq=?""",
                                 (room_id, mem["name"], review["reviewHead"], review["reviewSeq"], review["reviewTicket"]))
            if changed.rowcount != 1:
                raise RuntimeError("Git 已执行，但回执在合入时发生变化，请检查频道历史。")
        return result

    def manage_channel(
        self,
        *,
        room_id: str,
        op: str,
        channel: str = "",
        topic: str = "",
        name: str = "",
    ) -> dict[str, Any]:
        clean_op = (op or "list").strip().lower()
        if clean_op == "list":
            return {"ok": True, "channels": self._hub.list_swarm_channels(room_id)}
        if clean_op == "create":
            ch = self._hub.create_swarm_channel(room_id, channel, topic=topic)
            return {"ok": True, "channel": ch, "channels": self._hub.list_swarm_channels(room_id)}
        if clean_op == "archive":
            ch = self._hub.archive_swarm_channel(room_id, channel)
            return {"ok": True, "channel": ch, "channels": self._hub.list_swarm_channels(room_id)}
        if clean_op in ("subscribe", "unsubscribe"):
            mem = self._hub.get_swarm_member(room_id, name)
            if mem is None:
                raise ValueError(f"Member not found: {name}")
            c = (channel or "").strip().lstrip("#").lower()
            if not c or c == "main":
                raise ValueError("Cannot subscribe/unsubscribe 'main'")
            chans = list(mem["channels"])
            if clean_op == "subscribe":
                self._hub.create_swarm_channel(room_id, c)
                if c not in chans:
                    chans.append(c)
            else:
                chans = [x for x in chans if x != c]
            updated = self._hub.update_swarm_member(room_id, mem["name"], channels=chans)
            return {"ok": True, "member": updated}
        raise ValueError(f"Unknown channel op: {op!r}")

    def clear_member_warning(self, room_id: str, name: str) -> dict[str, Any]:
        clean = target_name(name)
        mem = self._hub.clear_swarm_member_warning(room_id, clean)
        return {"ok": mem is not None, "member": mem, "name": clean}

    def interrupt_member(self, room_id: str, name: str) -> bool:
        clean = (name or "").strip().lower()
        if not clean or self._hub.get_swarm_member(room_id, clean) is None:
            return False
        result = self._request_swarm_command(room_id, "interrupt", clean)
        return bool(result.get("interrupted") or result.get("queued"))

    def _interrupt_member(self, room_id: str, clean: str) -> bool:
        clean = target_name(clean)
        key = (room_id, clean)
        with self._lock:
            handle = self._procs.get(key)
        interrupted = False
        self._private.cancel(room_id, clean)
        if handle and handle.vendor == "codex" and clean != "codex":
            interrupted = self._codex_cli.interrupt(room_id, clean)
        if handle is not None:
            with handle.lock:
                handle.interrupted = True
                proc = handle.proc
            if proc is not None:
                _terminate_worker_process(proc)
            interrupted = True
        mem = self._hub.get_swarm_member(room_id, clean)
        if mem and mem["role"] in ("worker", "verifier"):
            # A manual stop must not be undone by mentions from the interrupted turn.
            self._hub.update_swarm_member(room_id, clean, parkedSinceSeq=self._hub.get_swarm_board_head(room_id))
        if handle is None and mem and mem["state"] == "working":
            self._hub.update_swarm_member(room_id, clean, state="waiting", activeStartedMs=0)
        return interrupted

    @_serialize_roster_change
    def reassign_member(self, *, room_id: str, name: str, brief: str) -> dict[str, Any]:
        result = self._plans.transfer(room_id, target_name(name), brief)
        if not result:
            raise ValueError("仅可重新指派本轮多人协商生成的原始执行分片。")
        if result.get("commandId"):
            applied = self._drain_swarm_commands(room_id=room_id, through=result["commandId"])
            if applied:
                return applied
        return result

    def private_message(self, *, room_id: str, name: str, text: str) -> dict[str, Any]:
        return self._private.send(room_id, target_name(name), text)

    def private_history(self, *, room_id: str, name: str) -> dict[str, Any]:
        return self._private.history(room_id, target_name(name))

    def _launch_private(self, rid: str, name: str) -> None:
        request = self._private.claim(rid, name)
        if not request:
            return
        mid, prompt = request
        try:
            if self._launch_member_turn(rid, name, startup=False, custom_prompt=prompt, private_id=mid):
                return
        except Exception:
            pass
        self._private.finish(rid, mid, "", "成员暂不可用，未发送私聊。")

    def get_member_live_items(self, room_id: str, member_name: str = "") -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if member_name:
            clean = member_name.strip().lower()
            with self._lock:
                active = self._procs.get((room_id, clean))
                if active and active.private:
                    return []
            out.extend(self._codex_cli.get_live_items(room_id, clean))
            with self._lock:
                h = self._procs.get((room_id, clean))
            if h is not None:
                with h.lock:
                    out.extend(dict(it) for it in h.live_items)
            return out
        out.extend(self._codex_cli.get_all_live_items(room_id))
        with self._lock:
            handles = [h for (r, _), h in self._procs.items() if r == room_id]
        hidden = {h.member_name for h in handles if h.private}
        out = [it for it in out if it.get("memberName") not in hidden]
        for h in handles:
            if h.private:
                continue
            with h.lock:
                out.extend(dict(it) for it in h.live_items)
        return out

    # ===== Overview (`view.json` / `view.html` + clean fallback) =====

    def get_overview_view(self, room_id: str, *, members: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        vdir = self._swarm_view_dir(room_id)
        vjson = vdir / "view.json"
        vhtml = vdir / "view.html"
        narrator_view: dict[str, Any] | None = None
        if vjson.is_file():
            try:
                if vjson.stat().st_size <= 65_536:
                    parsed = json.loads(vjson.read_text(encoding="utf-8-sig"))
                    if isinstance(parsed, dict) and parsed.get("version") == 1:
                        narrator_view = parsed
            except Exception:
                narrator_view = None

        has_custom_html = False
        custom_html = ""
        if vhtml.is_file():
            try:
                if vhtml.stat().st_size <= 49_152:
                    custom_html = vhtml.read_text(encoding="utf-8", errors="replace")
                    has_custom_html = bool(custom_html.strip())
            except Exception:
                has_custom_html = False

        if narrator_view is not None:
            return {
                "source": "narrator",
                "view": narrator_view,
                "hasCustomHtml": has_custom_html,
                "customHtml": custom_html if has_custom_html else "",
            }

        # Synthesize clean structural fallback until Narrator publishes its first view.json
        room = self._hub.get_or_create_room(room_id)
        if members is None:
            members = self._reviews.members(room_id, self._hub.list_swarm_members(room_id, include_killed=True))
        completed = self._hub.completed_swarm_members(room_id)
        # Only recent screenshots need a bounded window. A delivery never expires with pagination.
        window = 2 * SWARM_MAX_WORKERS
        board = self._hub.read_swarm_board(
            room_id, since=max(0, self._hub.get_swarm_board_head(room_id) - window), channel="*", limit=window,
        )
        posts = board["posts"]
        head = board["head"]

        now_map: dict[str, str] = {}
        workstreams: list[dict[str, Any]] = []
        attention: list[dict[str, Any]] = []
        frames: list[dict[str, Any]] = []

        for p in posts:
            for sh in p.get("screenshots") or []:
                if isinstance(sh, dict) and sh.get("path"):
                    frames.append({"path": sh["path"], "seq": p["seq"], "caption": sh.get("caption") or ""})

        for m in members:
            nm = m["name"]
            if m["state"] == "killed":
                now_map[nm] = "已退场"
                continue
            if m["quotaError"]:
                now_map[nm] = "额度不足待换模"
                attention.append(
                    {
                        "id": f"att-quota-{nm}",
                        "kind": "quota",
                        "severity": "high",
                        "title": f"{nm} 额度不足（{m['vendor']}/{m['model']}）",
                        "why": m["quotaError"][:140],
                        "short": {"title": f"{nm} 额度耗尽", "line": "请在成员页为其切换模型"},
                        "refs": [{"member": nm}],
                        "actions": [{"type": "open_conv", "target": nm, "label": f"查看 {nm}"}],
                    }
                )
            elif m["state"] == "working":
                now_map[nm] = "执行中"
            else:
                now_map[nm] = "待命"
            if m["role"] in ("worker", "verifier"):
                ws_state = "active" if m["state"] == "working" else ("failed" if m["quotaError"] else "queued")
                review = m.get("reviewStatus") or "none"
                if ws_state == "queued" and (review in ("approved", "merged") or
                                             (review == "none" and nm in completed)):
                    ws_state = "done"
                workstreams.append(
                    {
                        "id": f"ws-{nm}",
                        "title": nm,
                        "owners": [nm],
                        "state": ws_state,
                        "note": (m["brief"] or "待命").splitlines()[0][:90],
                        "short": {"title": nm, "line": (m["brief"] or "待命").splitlines()[0][:48]},
                        "refs": [{"member": nm}],
                    }
                )

        running_names = [m["name"] for m in members if m["state"] == "working" and m["role"] in ("worker", "verifier")]
        running_sum = (
            f"{len(running_names)} 个成员并发运行中：{', '.join(running_names)}"
            if running_names
            else ("蜂群任务已完成" if room.get("swarmDone") else "全员待命中")
        )
        fallback = {
            "version": 1,
            "as_of_seq": head,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "goal": {
                "title": room.get("swarmTitle") or room.get("name") or "多端异构蜂群",
                "line": running_sum,
            },
            "headline": running_sum,
            "running_summary": running_sum,
            "now": now_map,
            "threads": [
                {
                    "id": "t-main",
                    "title": "蜂群执行队列",
                    "goal": room.get("swarmTitle") or "多端并发协作",
                    "now": running_sum,
                    "workstreams": [w["id"] for w in workstreams],
                    "attention": [a["id"] for a in attention],
                }
            ] if (workstreams or attention) else [],
            "workstreams": workstreams,
            "attention": attention,
            "milestones": [],
            "risks": [],
            "reel": {"frames": frames[-24:]} if frames else None,
        }
        return {"source": "fallback", "view": fallback, "hasCustomHtml": has_custom_html, "customHtml": ""}

    # ===== Durable dispatch and board routing =====

    def _has_remote_ui_host(self) -> bool:
        return self._hub.is_ui_bridge_alive(exclude_pid=self._pid)

    def _request_swarm_command(self, room_id: str, action: str, name: str, **payload: Any) -> dict[str, Any]:
        with self._command_lock:
            if not self._hub.get_room(room_id):
                raise ValueError(f"Swarm room not found: {room_id}")
            command_id = self._hub.enqueue_swarm_command(room_id, action, name, **payload)
            result = self._drain_swarm_commands(room_id=room_id, through=command_id)
        return result if result is not None else {"ok": True, "queued": True, "commandId": command_id}

    def _drain_swarm_commands(self, room_id: str | None = None, through: int = 0) -> dict[str, Any] | None:
        if self._has_remote_ui_host():
            return None
        pid = self._pid
        with self._command_lock:
            if self._draining_commands:
                return None
            self._draining_commands = True
            try:
                for _ in range(_COMMANDS_PER_TICK):
                    command = self._hub.claim_swarm_command(pid, room_id)
                    if command is None:
                        break
                    command_id = command["id"]
                    try:
                        result = self._execute_swarm_command(command)
                    except Exception as exc:
                        error = str(exc) or type(exc).__name__
                        self._hub.finish_swarm_command(command_id, pid, error)
                        plan_id = command["payload"].get("_planId")
                        if plan_id and self._plans.fail(command["roomId"], plan_id, error):
                            self._hub.add_swarm_post(command["roomId"], "coordinator", f"[error] 会议派单失败：{error}")
                        _log(f"Swarm command {command_id} ({command['action']}, {command['roomId']}) failed: {error}")
                        if command_id == through:
                            if command["action"] == "board_post":
                                return {"woken": []}
                            raise
                    else:
                        self._hub.finish_swarm_command(command_id, pid, result=result if isinstance(result, dict) else None)
                        if command_id == through:
                            return result
            finally:
                self._draining_commands = False
        return None

    def _execute_swarm_command(self, command: dict[str, Any]) -> dict[str, Any]:
        room_id, name, action, payload = (command[k] for k in ("roomId", "name", "action", "payload"))
        room = self._hub.get_room(room_id)
        if not room:
            raise ValueError("频道不存在。")
        if ("_commanderGeneration" in payload and (
            payload["_commanderGeneration"] != room["commanderGeneration"]
            or payload.get("_commanderVendor") != room_roles(room)[0]
            or payload.get("_relayRound", room["relayRound"]) != room["relayRound"]
        )):
            raise PermissionError("指挥或派发轮次已变更，旧命令失效。")
        if action in ("add", "kickoff", "retry") and room.get("agOrchestrateMode") == "confirm_before_dispatch":
            raise PermissionError("本频道要求确认后派发，未通过审批的指令已拦截。")
        if action in ("launch", "wake_narrator", "wake_monitor", "board_post", "retry") and (
            not room.get("swarmEnabled") or room.get("swarmDone")
        ):
            return {"ok": False, "woken": [], "error": "蜂群已结束或停用。"}
        if action == "board_post":
            seq = int(payload["seq"])
            try:
                posts = self._hub.read_swarm_board(room_id, since=seq - 1, channel="*", limit=1)["posts"]
                if not posts or posts[0]["seq"] != seq:
                    raise ValueError(f"Swarm board post #{seq} not found")
                return {"woken": self._dispatch_wakes_for_post(room_id, posts[0])}
            finally:
                # A malformed post or a failed wake must not replay on the next tick.
                self._dispatched_seq[room_id] = max(self._dispatched_seq.get(room_id, 0), seq)
        if action == "launch":
            try:
                launched = self._launch_member_turn(room_id, name, startup=True, fork_from_session=payload.get("forkFromSession", ""))
            except Exception as exc:
                self._hub.update_swarm_member(room_id, name, lastError=str(exc)[:2000])
                raise
            if not launched:
                raise RuntimeError("该成员当前不可启动。")
        elif action == "wake_narrator":
            self._wake_narrator_async(room_id, name, startup=True)
        elif action == "wake_monitor":
            self._wake_monitor_async(room_id, name)
        elif action == "interrupt":
            return {"ok": True, "interrupted": self._interrupt_member(room_id, name)}
        elif action == "kill":
            return self._kill_member(room_id, name, bool(payload.get("force", False)), payload.get("expectedMembers"))
        elif action == "model":
            return self._switch_member_model(
                room_id, name, **{key: str(payload.get(key) or "") for key in ("model", "vendor", "effort", "reason")}
            )
        elif action == "kickoff":
            return self.kickoff_default_swarm(
                room_id=room_id,
                goal=str(payload.get("goal") or ""),
                title=str(payload.get("title") or ""),
                tasks=payload.get("tasks") if isinstance(payload.get("tasks"), list) else None,
                n=int(payload["n"]) if payload.get("n") is not None else None,
                force_direct=bool(payload.get("forceDirect", False)),
                council=payload.get("council") is True,
                acceptance_criteria=str(payload.get("acceptanceCriteria") or ""),
                plan_id=str(payload.get("_planId") or ""),
            )
        elif action == "add":
            return self.add_workers(
                room_id=room_id,
                name=name or str(payload.get("name") or ""),
                brief=str(payload.get("brief") or ""),
                vendor=str(payload.get("vendor") or ""),
                role=str(payload.get("role") or "worker"),
                model=str(payload.get("model") or ""),
                effort=str(payload.get("effort") or ""),
                perm_mode=str(payload.get("permMode") or ""),
                workspace=str(payload.get("workspace") or ""),
                channels=payload.get("channels") if isinstance(payload.get("channels"), list) else None,
                tasks=payload.get("tasks") if isinstance(payload.get("tasks"), list) else None,
                n=int(payload.get("n", 1)),
                fork_from=str(payload.get("fork") or ""),
            )
        elif action == "review":
            return self.request_review(room_id=room_id, name=name, reviewer=payload.get("reviewer", ""))
        elif action == "retry":
            return self.retry_member(room_id=room_id, name=name)
        elif action == "merge":
            return self.merge_member_worktree(room_id=room_id, name=name, mode=str(payload.get("mergeMode") or "diff"))
        elif action == "title":
            return self.set_title(room_id, str(payload.get("title") or ""))
        elif action == "done":
            done = bool(payload.get("done", True))
            self._hub.coordinator_done(room_id, done)
            return {"ok": True, "swarmDone": done}
        else:
            raise ValueError(f"Unknown Swarm command: {action!r}")
        return {"ok": True}

    def _resolve_wake_targets(self, room_id: str, post: dict[str, Any]) -> list[dict[str, Any]]:
        author = str(post.get("author") or "").lower()
        channel = str(post.get("channel") or "main").lower()
        mentions = {str(m).lower() for m in (post.get("mentions") or [])}
        live = self._hub.list_swarm_members(room_id, include_killed=False, ensure=False)
        return [m for m in live if swarm_post_targets(m, author, channel, mentions)]

    def _dispatch_wakes_for_post(self, room_id: str, post: dict[str, Any]) -> list[str]:
        targets = self._resolve_wake_targets(room_id, post)
        woken: list[str] = []
        room_obj = self._hub.get_room(room_id) or {}
        for m in targets:
            nm = m["name"]
            if nm == "coordinator":
                # A submitted delivery goes straight to the assigned verifier, not to its dispatcher.
                if post.get("isDone") and self._reviews.get(room_id, post["author"])["reviewer"]:
                    continue
                # An API-only team must never wake an unrelated, possibly billable CLI.
                bp = self._hub.resolve_room_swarm_blueprint(room_id)["effective"]
                if all(bp.get(k,{}).get("vendor") == "api" for k in ("planner","implementer","verifier","helpers")):
                    continue
                # Wake whichever vendor currently serves as Swarm coordinator (Antigravity / Claude / Codex)
                coord_vendor = room_roles(room_obj)[0]
                if coord_vendor not in ("antigravity", "claude", "codex", "api"):
                    coord_vendor = "antigravity"
                wake = self._hub.enqueue_wake_event(
                    room_id=room_id,
                    source_agent=str(post["author"]),
                    target_agent=coord_vendor,
                    reason="swarm_board_mention",
                    dedup_key=f"swarm:{room_id}:{post['seq']}:coord",
                    summary_text=f"[Swarm 留言板 #{post['seq']} · {post['author']}]\n{post['text'][:3600]}",
                    msg_seq=int(post["seq"]),
                )
                if wake:
                    woken.append(nm)
                continue
            if m["role"] == "narrator":
                if room_obj.get("swarmAutoNarrator", True) and self._wake_narrator_async(room_id, nm):
                    woken.append(nm)
                continue
            if m["role"] == "monitor":
                if self._wake_monitor_async(room_id, nm):
                    woken.append(nm)
                continue
            if (m["state"] in ("waiting", "stopped") and int(post["seq"]) > int(m["parkedSinceSeq"])
                    and self._launch_pending_worker(room_id, m)):
                woken.append(nm)
        return woken

    def _launch_pending_worker(self, room_id: str, member: dict[str, Any]) -> bool:
        if member["state"] not in ("waiting", "stopped") or member["retryAfterMs"] > now_ms():
            return False
        try:
            return self._launch_member_turn(room_id, member["name"], startup=False)
        except Exception as exc:
            # One broken workspace must not strand other recipients of a broadcast.
            self._hub.update_swarm_member(room_id, member["name"], lastError=str(exc)[:2000],
                                          retryAfterMs=now_ms() + _HELPER_FAILURE_BACKOFF_MS)
            _log(f"[{room_id}/{member['name']}] Wake launch failed: {exc}")
            return False

    def _scheduler_loop(self) -> None:
        orphan_since: float | None = None
        while not self._stop.wait(_SWARM_POLL_SEC):
            try:
                if self._has_remote_ui_host():
                    orphan_since = None
                    continue
                if not self._is_ui_host_fn():
                    now_m = time.monotonic()
                    if orphan_since is None:
                        orphan_since = now_m
                    if now_m - orphan_since < 2:
                        continue
                self._scheduler_tick()
            except Exception as exc:
                _log(f"scheduler tick error: {exc}")

    def active_members(self, room_id: str) -> list[str]:
        with self._lock:
            live = {name for rid, name in self._procs if rid == room_id}
        live.update(m["name"] for m in self._hub.list_swarm_members(room_id, ensure=False) if m["state"] == "working")
        return sorted(live)

    def _live_working_keys(self) -> set[tuple[str, str]]:
        keys: set[tuple[str, str]] = set()
        with self._lock:
            keys.update(self._procs.keys())
        keys.update(self._codex_cli.running_keys())
        return keys

    def _reconcile_stuck_members(self) -> None:
        now_m = time.monotonic()
        # 1) Watchdog: interrupt monitor / narrator subprocesses stuck > 5 minutes
        stale_helpers: list[tuple[str, str, _WorkerProcHandle]] = []
        with self._lock:
            for (rid, mname), handle in list(self._procs.items()):
                if handle.role in ("monitor", "narrator") and (now_m - handle.started_mono) > 300.0:
                    stale_helpers.append((rid, mname, handle))
        for rid, mname, handle in stale_helpers:
            _log(f"Watchdog interrupting stuck {mname} in {rid} (>300s)")
            try:
                self._interrupt_member(rid, mname)
                # No completion callback arrives if a launcher dies before starting
                # its reader thread. Release just this expired generation.
                if handle.proc is not None and handle.proc.poll() is None:
                    continue
                if handle.vendor == "codex" and self._codex_cli.is_running(rid, mname):
                    continue
                with self._lock:
                    if self._procs.get((rid, mname)) is not handle:
                        continue
                    self._procs.pop((rid, mname))
                mem = self._hub.get_swarm_member(rid, mname)
                if mem and mem["state"] == "working" and mem["activeStartedMs"] == handle.started_ms:
                    self._hub.update_swarm_member(rid, mname, state="waiting", activeStartedMs=0,
                                                  lastError="辅助成员运行超过 5 分钟，已中断。",
                                                  retryAfterMs=now_ms() + _HELPER_FAILURE_BACKOFF_MS)
            except Exception as exc:
                _log(f"[{rid}/{mname}] Watchdog interrupt failed: {exc}")
        # 2) Clear orphaned DB 'working' rows whose owning subprocess no longer exists
        self._hub.reset_orphaned_working_members(self._live_working_keys(), min_age_ms=45_000)

    def _scheduler_tick(self) -> None:
        # One autocommit reader per tick, independent of the number of open rooms.
        # Claiming work and updating member state still use separate write transactions.
        with self._command_lock, self._hub.poll_reads():
            if self._has_remote_ui_host():
                return
            self._drain_swarm_commands()
            try:
                self._reconcile_stuck_members()
            except Exception as exc:
                _log(f"Swarm watchdog error: {exc}")
            for room in self._hub.list_rooms():
                if not room.get("swarmEnabled") or room.get("swarmDone"):
                    continue
                rid = room["id"]
                self._plans.expire(rid)
                private = self._private.pending(rid)
                head = self._hub.get_swarm_board_head(rid)
                members = self._hub.list_swarm_members(rid, include_killed=False, ensure=False)
                pending = self._hub.pending_swarm_workers(rid) if not room.get("swarmDone") else set()
                for member in members:
                    if member["name"] in pending and member["role"] in ("worker", "verifier"):
                        self._launch_pending_worker(rid, member)
                    elif member["name"] in private and member["retryAfterMs"] <= now_ms():
                        self._launch_private(rid, member["name"])
                    # Catch new posts accumulated while Narrator was busy or cooling down.
                    if member["role"] == "narrator" and room.get("swarmAutoNarrator", True) and head > int(member["lastReadSeq"]):
                        self._wake_narrator_async(rid, member["name"], member=member)
                self._maybe_tick_monitor(room, head, members)

    def _maybe_tick_monitor(self, room: dict[str, Any], head: int, members: list[dict[str, Any]]) -> None:
        rid = room["id"]
        if room.get("swarmDone") or not room.get("swarmAutoMonitor", True):
            return
        monitors = [m for m in members if m["role"] == "monitor"]
        if not monitors:
            return
        mon = monitors[0]
        if mon["state"] == "working":
            return
        workers = [m for m in members if m["role"] in ("worker", "verifier")]
        if not workers:
            return

        now_m = time.monotonic()
        st = self._monitor_state.get(rid)
        if st is None:
            self._monitor_state[rid] = [now_m, head, 0]
            return
        last_tick, last_head, idle_ticks = st
        if head != last_head:
            st[1] = head
            st[2] = 0
            return
        if (now_m - last_tick) < _MONITOR_TICK_INTERVAL_SEC:
            return
        st[0] = now_m
        any_working = any(m["state"] == "working" for m in members if m["role"] not in ("monitor", "narrator"))
        if any_working:
            st[2] = 0
            return
        if idle_ticks >= _MONITOR_MAX_IDLE_TICKS:
            # Dormant — 0 token burn until board moves again
            return
        st[2] = idle_ticks + 1
        self._request_swarm_command(rid, "wake_monitor", mon["name"])

    # ===== Multi-Vendor Subprocess Launchers =====

    def _launch_member_turn(
        self,
        room_id: str,
        member_name: str,
        *,
        startup: bool,
        fork_from_session: str = "",
        custom_prompt: str = "",
        read_seq: int = 0,
        private_id: int = 0,
        _approved_turn: bool = False,
    ) -> bool:
        key = (room_id, member_name)
        with self._lock:
            if key in self._procs:
                return False
        room = self._hub.get_room(room_id)
        if not room or not room.get("swarmEnabled") or room.get("swarmDone"):
            return False
        mem = self._hub.get_swarm_member(room_id, member_name)
        if mem is None or mem["state"] in ("killed", "working") or mem["retryAfterMs"] > now_ms():
            return False
        if member_name in RESERVED_NAMES:
            raise ValueError("成员名与主端身份冲突，请使用新名字重新加入。")
        if mem["role"] == "verifier":
            if fork_from_session:
                raise PermissionError("验收员禁止继承其他成员的会话。")
            if mem.get("sessionRef"):
                self._reviews.check_session(room_id, member_name)
        if not _approved_turn and not private_id and mem["role"] not in ("narrator", "monitor"):
            from turn_control import queue_if_needed
            if queue_if_needed(self, self._hub, room_id, member_name, {
                "startup": startup, "fork_from_session": fork_from_session, "custom_prompt": custom_prompt,
                "read_seq": read_seq, "private_id": private_id,
            }):
                return True
        readonly = bool(private_id) or _worker_readonly(mem["role"], mem["permMode"], mem["vendor"], room)
        host_commit = (not readonly and mem["role"] == "worker" and mem["workspaceMode"] == "share"
                       and (mem["vendor"] == "api" or
                            (mem["vendor"] == "codex" and room.get("codexSandbox") == "workspace-write")))
        if private_id and not mem.get("workspacePath"):
            return False
        if mem["workspaceMode"] == "share" and not mem["workspaceBranch"]:
            try:
                workspace = ensure_worktree(str(room.get("cwd") or DEFAULT_CWD), room_id, member_name, self._base_dir)
            except Exception as exc:
                self._hub.update_swarm_member(room_id, member_name, lastError=str(exc)[:2000])
                raise
            mem = self._hub.update_swarm_member(
                room_id, member_name, workspacePath=workspace["workspacePath"],
                workspaceBranch=workspace["workspaceBranch"], baseCommit=workspace["baseCommit"],
            )
            if mem is None:
                return False
        auto_head, reviewer, manual_reason = "", "", ""
        previous_receipt = None
        if mem["workspaceMode"] == "share":
            bound = validate_worktree(str(room.get("cwd") or DEFAULT_CWD), mem["workspacePath"],
                                      mem["workspaceBranch"], room_id=room_id, member_name=member_name)
            if mem["role"] == "worker" and not private_id:
                prior = self._reviews.get(room_id, member_name)
                if (prior["reviewStatus"] in ("approved", "merged")
                        and bound.get("headSha") == prior["reviewHead"]):
                    previous_receipt = prior
            if (not readonly and mem["role"] == "worker" and not mem["brief"].startswith("[council] ")
                    and room.get("commitPolicy") in ("auto", "auto_review")):
                from git_checkpoint_service import _status_paths
                host_commit = True
                reviewer = prior["reviewer"]
                try:
                    if (prior["reviewStatus"] in ("in_review", "approved", "merged", "superseded")
                            or prior["reviewAttempt"] >= MAX_REVIEW_ATTEMPTS):
                        manual_reason = "原验收状态需核对"
                    elif (not bound.get("headSha") or bound.get("baseCommit") != mem["baseCommit"]
                          or (Path(bound["gitDir"]) / "index.lock").exists()
                          or _status_paths(Path(mem["workspacePath"]))):
                        manual_reason = "本轮开始时工作树不干净或索引被占用"
                    else:
                        auto_head = bound["headSha"]
                except Exception as exc:
                    manual_reason = "无法检查本轮初始状态，" + str(exc)[:120]

        primary_ch = next((c for c in mem["channels"] if c != "main"), "main")
        head_before = self._hub.get_swarm_board_head(room_id)
        pending_posts: list[dict[str, Any]] = []
        if custom_prompt:
            prompt = custom_prompt
        elif startup:
            prompt = build_worker_startup_prompt(
                room_id=room_id,
                room_name=str(room.get("name") or room_id),
                member_name=mem["name"],
                role=mem["role"],
                vendor=mem["vendor"],
                brief=mem["brief"],
                workspace_path=mem["workspacePath"] or str(room.get("cwd") or DEFAULT_CWD),
                workspace_mode=mem["workspaceMode"],
                workspace_branch=mem["workspaceBranch"],
                primary_channel=primary_ch,
                channels=mem["channels"],
                board_head=head_before,
                readonly=readonly,
                host_commit=host_commit,
                auto_commit=bool(auto_head),
            )
        else:
            # Only acknowledge posts that fit into this turn's actual prompt.
            pending_posts = self._hub.pending_swarm_posts(room_id, member_name, limit=12)
            if not pending_posts:
                return False
            prompt = build_worker_wake_prompt(
                room_id=room_id,
                member_name=mem["name"],
                primary_channel=primary_ch,
                posts=pending_posts,
                auto_commit=bool(auto_head),
            )

        if private_id:
            mem = {**mem, "sessionRef": ""}
        council_ticket = None if private_id else self._plans.ticket(room_id, member_name, startup, pending_posts)
        if mem["brief"].startswith("[council] ") and not council_ticket and not private_id:
            return False
        if council_ticket:
            prompt = mem["brief"] if startup else "\n".join(
                post["text"] for post in pending_posts if post["author"] == "coordinator")
        if not startup and not custom_prompt and not council_ticket and not mem.get("sessionRef"):
            prompt = f"你在处理原任务，以下为原始简报。\n{mem['brief']}\n\n{prompt}"
        if mem["vendor"] == "antigravity" and mem["role"] in ("worker", "verifier") and not private_id and not council_ticket:
            # This client has no per-member MCP binding. Its own turn callback posts under its identity.
            prompt += "\n本轮只用最终回复提交交付或验收结果，宿主会按你的身份转发。禁止借用总指挥的公共发帖接口。"
        if mem["role"] == "verifier" and not private_id:
            prompt = ("仅处理宿主分配给你的交验编号。你是独立验收员，无派单权，"
                      "请仅提出核查证据或返工理由，禁止代替执行员操作。"
                      "同一轮有多个交验编号时，每项都要独立核对对应提交，在最终回复中每项各写一行 "
                      "@coordinator [pass] 成员名 #交验编号 证据 或 @coordinator [rework] 成员名 #交验编号 理由。"
                      "不要点名执行员或重复发帖。\n" + prompt)
        if readonly:
            mem = {**mem, "permMode": "readonly_plan"}
            prompt = "本轮权限为只读。保持工作区原样，仅检查并汇报。\n" + prompt
        elif auto_head:
            prompt += ("\n【本轮本地自动提交规则，首次与返修均适用】仅修改本席负责文件。不执行 git add、git commit、"
                       "删锁、提权或更改 Git 配置。完成修改、验证并准备好交付时，仅在最终回复开头按以下格式写两行，"
                       "随后附验证证据和未测项。不要用代码块、不要提前发交接帖、不要复用旧提交号。\n"
                       "[commit] 一句话说明本轮完成的修改\n[files] 相对路径1|相对路径2\n"
                       "清单逐一列出本轮全部修改、新建和删除文件，使用 / 分隔目录。"
                       "宿主核对后在原执行分支提交。未完成、验证失败、归属不明或需人工处理时只用 [handoff] 说明，"
                       "没有变更则只汇报检查结果。")
        elif host_commit:
            prompt += ("\n【本席提交规则，首次与返修均适用】工作树的 Git 索引由宿主管理。只编辑本席文件，"
                       "不执行 git add、git commit、删锁、提权或修改 Git 配置。完成修改后只在最终回复中"
                       "以 [handoff] 开头，列明变更文件、验证结果和剩余事项。协同台会提示用户核对本地提交。"
                       "不要再发相同交接帖，不得用上一轮的提交号或 [done] 报告本轮交付。")
        vendor = mem["vendor"]
        prev_read_seq = int(mem["lastReadSeq"] or 0)
        handle = _WorkerProcHandle(member_name, vendor, mem["role"])
        handle.private = bool(private_id)
        if not self._hub.start_swarm_member_turn(
            room_id, member_name, handle.started_ms, read_seq,
            wake_seqs=tuple(int(p["seq"]) for p in pending_posts),
        ):
            return False
        with self._lock:
            self._procs[key] = handle
        if mem["role"] == "worker" and not private_id:
            self._reviews.invalidate(room_id, member_name)
        last_post_before = int(mem["lastPostSeq"] or 0)
        delivered = False

        def _delivered() -> None:
            nonlocal delivered
            if pending_posts and not delivered:
                self._hub.acknowledge_swarm_posts(room_id, member_name, pending_posts)
            delivered = True

        handle.on_delivered = _delivered
        planning_id = self._plans.pending(room_id, member_name, prompt)

        def _finish(res: dict[str, Any]) -> None:
            is_quota = bool(res.get("isQuotaError"))
            err_msg = str(res.get("error") or "").strip()
            final_txt = str(res.get("finalMessage") or res.get("text") or "").strip()
            with self._command_lock:
                with self._lock:
                    if self._procs.get(key) is not handle:
                        return
                    self._procs.pop(key)
                cur = self._hub.get_swarm_member(room_id, member_name)
                if cur is None or cur["state"] != "working" or cur["activeStartedMs"] != handle.started_ms:
                    return
                interrupted = bool(res.get("interrupted") or handle.interrupted)
                failure = ""
                if not interrupted and not res.get("ok"):
                    failure = err_msg or "Worker exited without a successful result"
                if private_id:
                    self._private.finish(room_id, private_id, final_txt, "私聊已中断。" if interrupted else failure)
                    self._hub.update_swarm_member(room_id, member_name, state="waiting", activeStartedMs=0,
                                                  lastError=mem["lastError"],quotaError=mem["quotaError"])
                    return
                helper = cur["role"] in ("narrator", "monitor")
                patch: dict[str, Any] = {
                    "state": "waiting",
                    "activeStartedMs": 0,
                    "lastError": failure[:2000],
                    "retryAfterMs": now_ms() + _HELPER_FAILURE_BACKOFF_MS if failure and (helper or not delivered) else 0,
                }
                if helper and failure:
                    patch["lastReadSeq"] = prev_read_seq
                if res.get("sessionId"):
                    patch["sessionRef"] = str(res["sessionId"]).strip()
                if is_quota and not interrupted:
                    patch["quotaError"] = err_msg or "Model quota exhausted"
                elif not failure and not interrupted:
                    patch["quotaError"] = ""
                    patch["lastError"] = ""
                self._hub.update_swarm_member(room_id, member_name, **patch)
                if failure:
                    _log(f"[{room_id}/{member_name}] Worker failed: {failure[:1000]}")

                current = self._hub.get_room(room_id)
                if not current or current.get("swarmDone") or not current.get("swarmEnabled") or interrupted:
                    return
                if cur["role"] == "narrator":
                    return
                if planning_id or council_ticket:
                    plan_key = council_ticket[0] if council_ticket else planning_id
                    try:
                        if failure:
                            raise RuntimeError(failure)
                        result = (self._plans.respond(room_id, member_name, council_ticket, final_txt)
                                  if council_ticket else self._plans.submit(room_id, planning_id, final_txt))
                        if result["phase"] in ("council", "ignored"):
                            return
                        summary = "待用户确认后派发" if result["phase"] == "awaiting_approval" else "已登记自动派发"
                        self.post_message(room_id=room_id, author=member_name,
                                          text=f"[plan] 会议 {plan_key} 分工已核对，{summary}。")
                    except Exception as exc:
                        if self._plans.fail(room_id, plan_key, str(exc)):
                            self._hub.update_swarm_member(room_id, member_name, lastError=str(exc)[:2000])
                            self.post_message(room_id=room_id, author=member_name,
                                              text=f"@coordinator [error] 规划未派发：{exc}")
                    return
                reports = self._reviews.turn_posts(room_id, member_name, last_post_before)
                texts = [p["text"].strip() for p in reports]
                handoff = _handoff_reason(final_txt)
                if not handoff and texts and not _TERMINAL_REPLY.match(final_txt):
                    handoff = _handoff_reason(texts[-1])
                # Never treat a board message, a progress fragment, or a failed process as a commit request.
                completed = str(res.get("finalMessage", res.get("text")) or "").strip()
                if (auto_head and not failure and not is_quota and not handoff and not err_msg
                        and re.match(r"^(?:@coordinator\s+)?\[commit\](?:\s|$)", completed, re.I)):
                    try:
                        notice = self._auto_commit_turn(room, mem, auto_head, reviewer, completed)
                    except Exception as exc:
                        notice = "[handoff] 自动提交受阻，请手动核对。" + str(exc)[:400]
                        self._reviews.invalidate(room_id, member_name, blocked=notice)
                        self._hub.update_swarm_member(room_id, member_name, lastError=notice)
                    self._hub.add_swarm_post(room_id, member_name, notice, receipt_only=True,
                                             author_vendor=mem["vendor"])
                    return
                restored_receipt = False
                if previous_receipt and not (failure or handoff or is_quota or err_msg):
                    try:
                        restored_receipt = self._restore_unchanged_review(room, mem, previous_receipt)
                    except Exception as exc:
                        _log(f"[{room_id}/{member_name}] Cannot reuse prior review: {exc}")
                if (cur["role"] == "worker" and not is_quota and not restored_receipt
                        and (failure or handoff or host_commit)):
                    reason = failure or handoff
                    blocked = ""
                    if cur["workspaceMode"] == "share" and cur["workspacePath"]:
                        # A replacement in a new checkout cannot see the original uncommitted files.
                        try:
                            status = inspect_worktree_status(current["cwd"], cur["workspacePath"],
                                                             cur["workspaceBranch"], cur["baseCommit"])
                            if status["dirtyCount"]:
                                why = manual_reason or ("本轮未收到明确的成功交付" if auto_head else "")
                                blocked = (why + "。" if why else "") + (
                                    f"原工作树有 {status['dirtyCount']} 个未提交文件，请在频道顶部「待提交」核对本地提交。")
                        except Exception as exc:
                            blocked = "无法核对原工作树，已暂停补位。" + str(exc)[:180]
                    try:
                        moved = None if blocked or not reason else self._plans.transfer(room_id, member_name, reason)
                        if moved:
                            self._reviews.invalidate(room_id, member_name, blocked=reason)
                            notice = "补位等待确认" if moved["phase"] == "awaiting_approval" else "已排队补位"
                            self.post_message(room_id=room_id, author=member_name, text=f"[handoff] {notice}。")
                            return
                    except Exception as exc:
                        blocked = f"未能补位：{exc}。"
                    if handoff or blocked:
                        note = "[handoff] " + (blocked or "需处理交接。") + (reason or final_txt)
                        self._reviews.invalidate(room_id, member_name, blocked=note[:1000])
                        self._hub.update_swarm_member(room_id, member_name, lastError=note[:2000])
                        # Posts are scoped to this author and this turn. A final summary can reword the same handoff.
                        if not any(_handoff_reason(t) for t in texts):
                            self.post_message(room_id=room_id, author=member_name, channel=primary_ch,
                                              text="@coordinator " + note.replace("@", "＠"))
                        return
                # Progress is not a terminal report. Mirror missing final output once, including
                # explicit monitor alerts, and evaluate only this generation's successful replies.
                terminal = any(re.search(r"\[(done|pass|rework|error|quota|stall)\]", text, re.I) for text in texts)
                if is_quota:
                    body = f"@coordinator [quota] 成员 {member_name}（{cur['vendor']}/{cur['model']}）额度不足：{err_msg[:300]}。请确认模型。"
                elif failure:
                    body = f"@coordinator [error] 执行异常：{failure[:600]}"
                else:
                    body = final_txt
                if cur["role"] == "verifier" and body and not failure:
                    # The verifier may post evidence via MCP, then summarize the same
                    # signed tickets in the final reply. Publish only missing tickets.
                    posted = {(v[2].lower(), v[3]) for text in texts for v in VERDICT.finditer(text)}
                    if posted and VERDICT.search(body):
                        body = "\n".join(v[0].strip() for v in VERDICT.finditer(body)
                                         if (v[2].lower(), v[3]) not in posted)
                if cur["role"] == "monitor" and not failure and not re.search(r"\[stall\]", body, re.I):
                    body = ""
                if body and body not in texts and (not terminal or failure or VERDICT.search(body)):
                    if not parse_board_mentions(body):
                        body = f"@coordinator {body}"
                    if body not in texts:
                        self.post_message(room_id=room_id, author=member_name, channel=primary_ch, text=body)
                        texts.append(body)
                if failure:
                    if cur["role"] == "worker":
                        self._reviews.invalidate(room_id, member_name, blocked=failure)
                    return
                if cur["role"] == "worker":
                    review = self._reviews.get(room_id, member_name)
                    done = next((t for t in reversed(texts) if re.search(r"\[done\]", t, re.I)), "")
                    if review["reviewer"] and done and not restored_receipt:
                        try:
                            self.request_review(room_id=room_id, name=member_name, summary=done, manual=False)
                        except Exception as exc:
                            self._reviews.invalidate(room_id, member_name, blocked=str(exc))
                            self.post_message(room_id=room_id, author=member_name,
                                              text=f"@coordinator [error] 交验受阻：{exc}")
                elif cur["role"] == "verifier":
                    tickets = {p["seq"] for p in pending_posts}
                    for text in texts:
                        for match in VERDICT.finditer(text):
                            verdict, worker, seq, note = match.groups()
                            if len(seq) > 18 or (int(seq) not in tickets and cur["lastReadSeq"] < int(seq)):
                                continue
                            self._reviews.decide(current, member_name, verdict.lower(), worker.lower(), int(seq), note)

        cwd = mem["workspacePath"] or str(room.get("cwd") or DEFAULT_CWD)
        mcp_cmd = self._mcp_cmd_for_member(room_id, member_name) + ["--member-started-ms", str(handle.started_ms)]

        if private_id or council_ticket:
            mcp_cmd = []
        try:
            if vendor == "api":
                threading.Thread(target=self._run_api_worker, args=(mem, cwd, prompt, readonly, handle, _finish),
                                 daemon=True, name=f"swarm-api-{room_id}-{member_name}").start()
            elif vendor == "codex":
                res = self._codex_cli.send_prompt(
                    room_id=room_id,
                    prompt=prompt,
                    kind="review" if readonly else "implement",
                    member_name=member_name,
                    session_id=mem["sessionRef"] or "",
                    fork_from_session=fork_from_session,
                    cwd=cwd,
                    model=mem["model"] or "gpt-6.3-astra",
                    effort=mem["effort"] or str(room.get("codexEffort") or ""),
                    sandbox="read-only" if readonly else str(room.get("codexSandbox") or ""),
                    approval="never" if readonly else str(room.get("codexApprovalPolicy") or ""),
                    mcp_server_cmd=mcp_cmd,
                    swarm_mode=True,
                    on_complete=_finish,
                    on_delivered=_delivered,
                )
                if not res.get("ok"):
                    raise RuntimeError(res.get("error") or "Codex CLI launch failed")
                if not res.get("started"):  # Synchronous transports already accepted the full prompt.
                    _delivered()
            elif vendor == "claude":
                threading.Thread(
                    target=self._run_claude_worker,
                    args=(mem, cwd, prompt, mcp_cmd, handle, _finish),
                    daemon=True,
                    name=f"swarm-cl-{room_id}-{member_name}",
                ).start()
            else:
                threading.Thread(
                    target=self._run_agy_worker,
                    args=(mem, cwd, prompt, handle, _finish),
                    daemon=True,
                    name=f"swarm-ag-{room_id}-{member_name}",
                ).start()
        except Exception as exc:
            err = str(exc) or type(exc).__name__
            _finish({"ok": False, "error": err, "isQuotaError": bool(_QUOTA_ERR_RE.search(err))})
            raise
        return True

    def _wake_narrator_async(
        self, room_id: str, narrator_name: str, *, startup: bool = False, member: dict[str, Any] | None = None,
    ) -> bool:
        mem = member or self._hub.get_swarm_member(room_id, narrator_name)
        if not mem or mem["state"] not in ("waiting", "stopped") or mem["retryAfterMs"] > now_ms():
            return False
        head = self._hub.get_swarm_board_head(room_id)
        if (not startup or mem["lastReadSeq"] > 0) and head <= mem["lastReadSeq"]:
            return False
        room = self._hub.get_or_create_room(room_id)
        board = self._hub.read_swarm_board(room_id, since=max(0, head - 100), channel="*", limit=100)
        view_dir = self._swarm_view_dir(room_id)
        view_dir.mkdir(parents=True, exist_ok=True)
        prompt = build_narrator_startup_prompt(
            room_id=room_id,
            room_name=str(room.get("name") or room_id),
            swarm_view_dir=view_dir,
            default_prefs_path=self._default_narrator_prefs_path(),
            posts=board["posts"],
            members_summary=_format_status_table(self._hub, room_id),
        )
        read_seq = board["posts"][-1]["seq"] if board["posts"] else head
        return self._launch_member_turn(room_id, narrator_name, startup=False, custom_prompt=prompt, read_seq=read_seq)

    def _wake_monitor_async(self, room_id: str, monitor_name: str) -> bool:
        mem = self._hub.get_swarm_member(room_id, monitor_name)
        if not mem or mem["state"] not in ("waiting", "stopped") or mem["retryAfterMs"] > now_ms():
            return False
        room = self._hub.get_or_create_room(room_id)
        head = self._hub.get_swarm_board_head(room_id)
        board = self._hub.read_swarm_board(room_id, since=max(0, head - 40), channel="*", limit=40)
        prompt = build_monitor_tick_prompt(
            room_id=room_id,
            room_name=str(room.get("name") or room_id),
            status_table=_format_status_table(self._hub, room_id),
            recent_posts=board["posts"],
        )
        return self._launch_member_turn(room_id, monitor_name, startup=False, custom_prompt=prompt)

    def _run_api_worker(self, mem: dict, cwd: str, prompt: str, readonly: bool,
                        handle: _WorkerProcHandle, on_done: Callable[[dict], None]) -> None:
        try:
            from model_gateway import run_api_worker
            if handle.interrupted:
                raise InterruptedError("API 任务已中断。")
            if handle.on_delivered:
                handle.on_delivered()
            reply = run_api_worker(self._hub, mem["roomId"], mem, prompt, cwd, readonly, lambda: handle.interrupted)
            if not isinstance(reply, str) or not reply.strip():
                raise ValueError("API 返回空回复。")
            result = {"ok": True, "text": reply}
        except Exception as exc:
            result = {"ok": False, "error": str(exc), "isQuotaError": bool(_QUOTA_ERR_RE.search(str(exc)))}
        on_done({**result, "interrupted": handle.interrupted})

    def _run_claude_worker(
        self,
        mem: dict[str, Any],
        cwd: str,
        prompt: str,
        mcp_cmd: list[str],
        handle: _WorkerProcHandle,
        on_done: Any,
    ) -> None:
        proc: subprocess.Popen[str] | None = None
        mcp_tmp: Path | None = None
        final_parts: list[str] = []
        stderr_lines: deque[str] = deque(maxlen=8)
        err_text = ""
        sid = mem.get("sessionRef") or ""
        usage = ClaudeTurnUsage()
        saw_result = False

        try:
            binary = resolve_claude_cli_binary()
            if not binary:
                raise RuntimeError("未检测到 claude.exe，无法启动 Claude CLI Swarm Worker。")
            guard = check_cli_network_guard(wait_sec=4.5, claude_exe=binary)
            if not guard.get("ready"):
                raise RuntimeError(f"Fail-Closed 隔离拦截：{guard.get('reason') or '安全网关未放行'}")
            iso = CliIsolationContext.from_guard(guard)
            env = build_isolated_cli_env(
                {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
                isolation=iso,
            )

            mcp_cfg = {
                "mcpServers": {
                    "hub-swarm": {
                        "command": mcp_cmd[0],
                        "args": mcp_cmd[1:],
                        "env": {
                            "PYTHONUTF8": "1",
                            "PYTHONIOENCODING": "utf-8",
                        },
                    }
                } if mcp_cmd else {}
            }
            fd, tmp_name = tempfile.mkstemp(prefix=f"swarm_mcp_{mem['name']}_", suffix=".json")
            os.close(fd)
            mcp_tmp = Path(tmp_name)
            mcp_tmp.write_text(json.dumps(mcp_cfg, ensure_ascii=False), encoding="utf-8")

            cmd = _build_claude_worker_command(
                binary,
                mcp_tmp,
                session_id=sid,
                model=str(mem.get("model") or ""),
                effort=str(mem.get("effort") or ""),
                perm_mode=str(mem.get("permMode") or "readonly_plan"),
                role=str(mem.get("role") or "worker"),
            )

            kwargs: dict[str, Any] = {
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "cwd": cwd,
                "env": env,
                "bufsize": 1,
            }
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            with handle.lock:
                if handle.interrupted:
                    raise InterruptedError("Claude worker interrupted before launch")
                proc = subprocess.Popen(cmd, **kwargs)
                handle.proc = proc

            def _drain() -> None:
                assert proc is not None
                assert proc.stderr is not None
                for ln in proc.stderr:
                    s = ln.strip()
                    if s:
                        stderr_lines.append(s)

            et = threading.Thread(target=_drain, daemon=True)
            et.start()

            assert proc.stdin is not None
            proc.stdin.write(prompt)
            proc.stdin.close()
            if handle.on_delivered:
                handle.on_delivered()

            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue
                if ev.get("session_id"):
                    sid = str(ev["session_id"]).strip()
                usage.observe(ev)
                etype = str(ev.get("type") or "")
                if etype == "assistant":
                    msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                    for blk in (msg.get("content") or []):
                        if not isinstance(blk, dict):
                            continue
                        if blk.get("type") == "text" and blk.get("text"):
                            txt = str(blk["text"])
                            with handle.lock:
                                handle.live_items = [
                                    {
                                        "key": f"swcl:{mem['name']}:msg",
                                        "kind": "assistant",
                                        "sender": "claude",
                                        "senderName": mem["name"],
                                        "title": mem["name"],
                                        "memberName": mem["name"],
                                        "text": txt,
                                        "tsMs": now_ms(),
                                        "running": True,
                                    }
                                ]
                elif etype == "result":
                    saw_result = True
                    if ev.get("is_error"):
                        err_text = str(ev.get("result") or "Claude CLI error")
                    elif ev.get("result"):
                        final_parts.append(str(ev["result"]))

            rc = proc.wait()
            et.join(timeout=1.5)
            if (rc != 0 or not saw_result) and not err_text and not handle.interrupted:
                err_text = "\n".join(stderr_lines) or f"Claude exited without a successful result (exit={rc})"
        except Exception as exc:
            err_text = str(exc)
        finally:
            if proc is not None:
                _terminate_worker_process(proc)
            if mcp_tmp is not None:
                try:
                    mcp_tmp.unlink(missing_ok=True)
                except OSError:
                    pass
        record_claude_usage(
            self._hub, str(mem.get("roomId") or DEFAULT_ROOM_ID), f"swarm:{mem['name']}:{handle.started_ms}",
            sid, str(mem.get("model") or ""), usage.snapshot(), int((time.monotonic() - handle.started_mono) * 1000),
        )
        final_txt = "\n\n".join(p.strip() for p in final_parts if p.strip()).strip()
        on_done(
            {
                "ok": not handle.interrupted and not err_text,
                "interrupted": handle.interrupted,
                "isQuotaError": bool(err_text and _QUOTA_ERR_RE.search(err_text)),
                "error": err_text,
                "text": final_txt,
                "finalMessage": next((p.strip() for p in reversed(final_parts) if p.strip()), ""),
                "sessionId": sid,
            }
        )

    def _run_agy_worker(
        self,
        mem: dict[str, Any],
        cwd: str,
        prompt: str,
        handle: _WorkerProcHandle,
        on_done: Any,
    ) -> None:
        proc: subprocess.Popen[str] | None = None
        stderr_lines: deque[str] = deque(maxlen=8)
        responses: dict[int, str] = {}
        result_text = ""
        err_text = ""
        saw_result = False
        result_usage: dict[str, Any] = {}
        result_duration_sec = 0.0
        started_mono = time.monotonic()
        cid = mem.get("sessionRef") or ""
        eff_model = (mem.get("model") or DEFAULT_AG_MODEL).strip() or DEFAULT_AG_MODEL

        def publish_step(index: int, kind: str, title: str, text: str, running: bool) -> None:
            key = f"swag:{mem['name']}:{index}:{kind}"
            with handle.lock:
                pos = handle.live_index.get(key)
                item = {
                    "key": key,
                    "kind": kind,
                    "sender": "antigravity",
                    "senderName": mem["name"],
                    "title": title,
                    "memberName": mem["name"],
                    "text": text,
                    "tsMs": now_ms(),
                    "running": running,
                }
                if pos is None:
                    handle.live_index[key] = len(handle.live_items)
                    handle.live_items.append(item)
                else:
                    handle.live_items[pos] = item

        stderr_thread: threading.Thread | None = None
        try:
            cmd = build_agy_worker_command(
                resolve_agy_binary(),
                eff_model,
                role=str(mem.get("role") or "worker"),
                perm_mode=str(mem.get("permMode") or ""),
                conversation_id=cid,
                effort=str(mem.get("effort") or "").strip().lower(),
            )
            kwargs: dict[str, Any] = {
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "cwd": cwd,
                "bufsize": 1,
            }
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            with handle.lock:
                if handle.interrupted:
                    raise InterruptedError("Antigravity worker interrupted before launch")
                proc = subprocess.Popen(cmd, **kwargs)
                handle.proc = proc

            def drain_stderr() -> None:
                assert proc is not None and proc.stderr is not None
                for line in proc.stderr:
                    if line.strip():
                        stderr_lines.append(line.strip())

            stderr_thread = threading.Thread(target=drain_stderr, daemon=True)
            stderr_thread.start()

            assert proc.stdin is not None and proc.stdout is not None
            write_err: Exception | None = None
            try:
                proc.stdin.write(encode_agy_user_prompt(prompt))
                proc.stdin.flush()
                if handle.on_delivered:
                    handle.on_delivered()
            except (BrokenPipeError, OSError) as exc:
                write_err = exc
            # Keep stdin open through the terminal result, as the commander runner does.
            for raw in proc.stdout:
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                event_type = event.get("event")
                if event_type == "init":
                    cid = str(event.get("conversation_id") or cid).strip()
                elif event_type == "step_update":
                    step = event.get("step_update")
                    if not isinstance(step, dict):
                        continue
                    index = step.get("step_index", 0)
                    if not isinstance(index, int):
                        continue
                    running = step.get("state") != "DONE"
                    step_type = step.get("step_type")
                    if step_type == "agent_response":
                        delta = step.get("text_delta")
                        if isinstance(delta, str):
                            responses[index] = responses.get(index, "") + delta
                        if responses.get(index):
                            publish_step(index, "assistant", mem["name"], responses[index][-4000:], running)
                    elif step_type == "tool":
                        title, body = format_agy_tool_step(str(step.get("tool_name") or ""), step.get("tool_info"))
                        publish_step(index, "tool", title, body, running)
                elif event_type == "result":
                    result = event.get("result")
                    if not isinstance(result, dict):
                        err_text = "agy returned a malformed result"
                        break
                    saw_result = True
                    cid = str(result.get("conversation_id") or cid).strip()
                    if isinstance(result.get("usage"), dict):
                        result_usage = dict(result["usage"])
                    try:
                        result_duration_sec = float(result.get("duration_seconds") or 0.0)
                    except (ValueError, TypeError):
                        result_duration_sec = 0.0
                    status = str(result.get("status") or "ERROR").upper()
                    if status == "SUCCESS":
                        result_text = str(result.get("response") or "").strip()
                    else:
                        err_text = str(result.get("error") or f"agy status={status}")
                    break
                elif event_type == "error":
                    err_text = str(event.get("message") or event.get("error") or "agy error")
                    break

            try:
                proc.stdin.close()
            except OSError:
                pass
            rc = proc.wait(timeout=3)
            stderr_thread.join(timeout=1.5)
            if (rc != 0 or not saw_result) and not err_text and not handle.interrupted:
                err_text = "\n".join(stderr_lines) or (
                    f"{write_err} (exit={rc})" if write_err else f"agy exited without a successful result (exit={rc})"
                )
        except Exception as exc:
            if stderr_thread is not None:
                stderr_thread.join(timeout=1.5)
            stderr_summary = "\n".join(stderr_lines).strip()
            err_text = err_text or stderr_summary or str(exc) or type(exc).__name__
        finally:
            if proc is not None:
                _terminate_worker_process(proc)

        if result_usage:
            try:
                eff_sec = result_duration_sec if result_duration_sec > 0.05 else (time.monotonic() - started_mono)
                self._hub.record_ag_usage(
                    cid, room_id=str(mem.get("roomId") or DEFAULT_ROOM_ID),
                    task_id=f"swarm:{mem['name']}:{handle.started_ms}", model=eff_model,
                    usage=result_usage, duration_ms=max(250, int(eff_sec * 1000)),
                )
            except Exception as exc:
                _log(f"record_token_ledger (agy swarm) failed: {exc}")

        on_done(
            {
                "ok": not handle.interrupted and not err_text,
                "interrupted": handle.interrupted,
                "isQuotaError": bool(err_text and _QUOTA_ERR_RE.search(err_text)),
                "error": err_text,
                "text": result_text or "\n\n".join(responses[i] for i in sorted(responses)).strip(),
                "sessionId": cid,
            }
        )
