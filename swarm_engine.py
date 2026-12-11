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
  2. Codex CLI strictly enforces non-Fast (`--disable fast_mode --disable ultrafast_mode` + config preflight)
  3. Zero silent model downgrade on quota exhaustion — explicit alert & operator confirmation required.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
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
from claude_cli_guard import (
    CliIsolationContext,
    build_isolated_cli_env,
    check_cli_network_guard,
    resolve_claude_cli_binary,
)
from codex_cli_bridge import CodexCliBridge, assert_codex_non_fast_config
from hub_store import (
    DEFAULT_AG_MODEL,
    DEFAULT_CWD,
    DEFAULT_ROOM_ID,
    SWARM_NAME_RE,
    HubStore,
    now_ms,
    room_roles,
)
from hub_swarm_mcp import _format_status_table, parse_board_mentions, parse_board_screenshots
from swarm_prompts import (
    build_monitor_tick_prompt,
    build_narrator_startup_prompt,
    build_worker_startup_prompt,
    build_worker_wake_prompt,
)
from swarm_worktree import ensure_worktree, inspect_worktree_status, integrate_worktree, remove_worktree


PLUGIN_DIR = Path(__file__).resolve().parent
_RESERVED_NAMES = {"all", "coordinator"}
_QUOTA_ERR_RE = re.compile(
    r"(quota|rate[ _-]?limit|usage[ _-]?limit|429|insufficient_quota|capacity|out of credits|limit reached)",
    re.IGNORECASE,
)
_MONITOR_TICK_INTERVAL_SEC = 180.0
_MONITOR_MAX_IDLE_TICKS = 5
_SWARM_POLL_SEC = 1.0
_HELPER_FAILURE_BACKOFF_MS = 45_000


_CLAUDE_READONLY_DISALLOWED_TOOLS = "Edit,Write,NotebookEdit,EnterPlanMode,ExitPlanMode"
_CLAUDE_READONLY_ALLOWED_TOOLS = ",".join(
    [
        "Read",
        "Glob",
        "Grep",
        "WebFetch",
        "WebSearch",
        "Bash",
        "mcp__hub-swarm__*",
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
    conversation_id: str = "",
    effort: str = "",
) -> list[str]:
    """Build an agy stream-json command with --settings modelProvider=null and role-scoped permissions."""
    perm_mode = "readonly_commander" if role in ("verifier", "monitor") else "full_access"
    settings_json, skip_perms = build_agy_session_settings_json(perm_mode)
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
    if perm_mode == "full_access" and role not in ("verifier", "monitor"):
        cmd.append("--dangerously-skip-permissions")
    else:
        # Headless read-only workers must NOT use `--permission-mode plan`, which blocks
        # MCP board posts (`hub_post_message`) and traps the session in interactive plan mode.
        cmd.extend(
            [
                "--permission-mode",
                "dontAsk",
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
    def __init__(self, member_name: str, vendor: str) -> None:
        self.member_name = member_name
        self.vendor = vendor
        self.proc: subprocess.Popen[str] | None = None
        self.interrupted = False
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
                "Codex 严禁开启 fast_mode / ultrafast_mode / service_tier=fast|priority。",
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

    def get_status(self, room_id: str) -> dict[str, Any]:
        room = self._hub.ensure_default_swarm_state(room_id)
        members = self._hub.list_swarm_members(room_id, include_killed=True)
        channels = self._hub.list_swarm_channels(room_id)
        head = self._hub.get_swarm_board_head(room_id)
        repo_cwd = str(room.get("cwd") or DEFAULT_CWD)
        enriched: list[dict[str, Any]] = []
        for m in members:
            item = dict(m)
            if m["workspaceMode"] == "share" and m["workspacePath"] and m["state"] != "killed":
                try:
                    item["worktreeStatus"] = inspect_worktree_status(
                        repo_cwd, m["workspacePath"], m["workspaceBranch"], m["baseCommit"],
                    )
                except Exception:
                    item["worktreeStatus"] = None
            enriched.append(item)
        bp_bundle = self._hub.resolve_room_swarm_blueprint(room_id)
        return {
            "ok": True,
            "roomId": room_id,
            "title": room.get("swarmTitle") or room.get("name") or room_id,
            "swarmEnabled": bool(room.get("swarmEnabled")),
            "swarmDone": bool(room.get("swarmDone")),
            "maxWorkers": int(room.get("swarmMaxWorkers") or 8),
            "autoMonitor": bool(room.get("swarmAutoMonitor", True)),
            "autoNarrator": bool(room.get("swarmAutoNarrator", True)),
            "blueprint": bp_bundle,
            "boardHead": head,
            "channels": channels,
            "members": enriched,
            "table": _format_status_table(self._hub, room_id),
            "overview": self.get_overview_view(room_id),
        }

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
    ) -> dict[str, Any]:
        room = self._hub.ensure_default_swarm_state(room_id)
        bp = self._hub.resolve_room_swarm_blueprint(room_id)["effective"]
        base_name = (name or "").strip().lower()
        if not base_name or base_name in _RESERVED_NAMES or base_name.startswith("coordinator-"):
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
        clean_vendor = (vendor or str(slot_cfg.get("vendor") or "antigravity")).strip().lower()
        if clean_vendor not in ("antigravity", "claude", "codex"):
            raise ValueError(f"Invalid vendor: {vendor!r} (use antigravity, claude, or codex)")
        default_ws = str(slot_cfg.get("workspace") or ("inherit" if clean_role != "worker" else "inherit"))
        clean_ws = (workspace or default_ws).strip().lower()
        if clean_ws not in ("inherit", "share", "branch"):
            raise ValueError(f"Invalid workspace: {workspace!r}")
        if not perm_mode:
            perm_mode = "readonly_plan" if clean_role == "verifier" else str(slot_cfg.get("permMode") or "full_access")
        clean_brief = (brief or "").strip()
        if not clean_brief and clean_role not in ("narrator", "monitor"):
            raise ValueError("brief cannot be empty")

        # Validate count & soft cap
        slices: list[tuple[str, str]] = []
        group_name = ""
        if isinstance(tasks, list) and len(tasks) > 0:
            group_name = base_name
            for idx, sl in enumerate(tasks, 1):
                wname = f"{base_name}-{idx}"
                if not SWARM_NAME_RE.match(wname):
                    raise ValueError(f"Sharded worker name too long: {wname!r}")
                slices.append((wname, f"{clean_brief}\n\n[分片目标 #{idx}]\n{str(sl).strip()}"))
        elif int(n or 1) > 1:
            count = int(n)
            group_name = base_name
            for idx in range(1, count + 1):
                wname = f"{base_name}-{idx}"
                if not SWARM_NAME_RE.match(wname):
                    raise ValueError(f"Sharded worker name too long: {wname!r}")
                slices.append((wname, clean_brief))
        else:
            slices.append((base_name, clean_brief))

        live_members = self._hub.list_swarm_members(room_id, include_killed=False)
        live_workers = [m for m in live_members if m["role"] in ("worker", "verifier")]
        max_w = int(room.get("swarmMaxWorkers") or 8)
        if clean_role in ("worker", "verifier") and (len(live_workers) + len(slices) > max_w):
            raise ValueError(
                f"超出单频道活跃 Worker 上限（当前 {len(live_workers)} + 新增 {len(slices)} > 上限 {max_w}）；"
                "请先 kill 已完成成员或在设置中调高上限。"
            )

        existing_all = {m["name"]: m for m in self._hub.list_swarm_members(room_id, include_killed=True)}
        for wname, _ in slices:
            if wname in existing_all:
                st_cur = existing_all[wname]["state"]
                raise ValueError(
                    f"成员名 `{wname}` 已存在（状态：{st_cur}；已 kill 的名字不可复用，请换用 `{wname}-2` 等新名称）。"
                )

        # Enforce default model lock & Codex non-Fast guard
        eff_model = (model or "").strip()
        eff_effort = (effort or "").strip().lower()
        if not eff_model and clean_vendor != "antigravity" and str(slot_cfg.get("vendor") or "").lower() == clean_vendor:
            eff_model = str(slot_cfg.get("model") or "").strip()
        if not eff_effort and str(slot_cfg.get("vendor") or "").lower() == clean_vendor:
            eff_effort = str(slot_cfg.get("effort") or "").strip().lower()
        if clean_vendor == "antigravity":
            eff_model = eff_model or DEFAULT_AG_MODEL
            eff_engine = "agy_cli"
        elif clean_vendor == "claude":
            eff_model = eff_model or str(room.get("claudeModel") or "claude-opus-5-5")
            eff_engine = "cli"
        else:
            assert_codex_non_fast_config()
            eff_model = eff_model or str(room.get("codexModel") or "gpt-6.3-astra")
            eff_engine = "cli"

        # Resolve optional fork sessionRef
        fork_sid = ""
        if fork_from:
            src_m = existing_all.get(fork_from.strip().lower())
            if src_m and src_m["vendor"] == clean_vendor and src_m.get("sessionRef"):
                fork_sid = str(src_m["sessionRef"])

        repo_cwd = str(room.get("cwd") or DEFAULT_CWD)
        self._hub.update_room(room_id, swarmEnabled=True, swarmDone=False)

        chan_list = ["main"]
        for ch in (channels or []):
            c = str(ch).strip().lstrip("#").lower()
            if c and c not in chan_list:
                chan_list.append(c)
        primary_ch = next((c for c in chan_list if c != "main"), "main")

        created_members: list[dict[str, Any]] = []
        posts_created: list[dict[str, Any]] = []
        head_before = self._hub.get_swarm_board_head(room_id)

        for wname, wbrief in slices:
            separate_workspace = clean_ws in ("share", "branch") and clean_role in ("worker", "verifier")
            mem = self._hub.upsert_swarm_member(
                room_id,
                wname,
                role=clean_role,
                vendor=clean_vendor,
                engine=eff_engine,
                model=eff_model,
                effort=eff_effort,
                perm_mode="readonly_plan" if clean_role in ("verifier", "monitor") else perm_mode,
                workspace_mode="share" if separate_workspace else "inherit",
                workspace_path="" if separate_workspace else (
                    str(self._swarm_view_dir(room_id)) if clean_role == "narrator" else repo_cwd
                ),
                state="waiting",
                brief=wbrief,
                group_name=group_name,
                channels=chan_list,
                parked_since_seq=head_before,
                parked_mentions_only=(clean_role != "narrator"),
                wake_narrator=clean_role == "narrator",
            )
            created_members.append(mem)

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
                    fork_from_session=fork_sid,
                )
                post.pop("commandId")
                posts_created.append(post)

        # Auto-attach authentic LLM narrator & monitor on first Swarm worker expansion (per blueprint/room toggles)
        auto_attached: list[str] = []
        if auto_spawn_helpers and clean_role in ("worker", "verifier"):
            hp_cfg = bp.get("helpers") or {}
            hp_vendor = str(hp_cfg.get("vendor") or "antigravity").strip().lower()
            if hp_vendor not in ("antigravity", "claude", "codex"):
                hp_vendor = "antigravity"
            hp_engine = "agy_cli" if hp_vendor == "antigravity" else "cli"
            hp_model = str(hp_cfg.get("model") or "").strip() or (
                DEFAULT_AG_MODEL if hp_vendor == "antigravity" else ("claude-opus-5-5" if hp_vendor == "claude" else "gpt-6.2-sol")
            )
            want_narr = bool(hp_cfg.get("autoNarrator", room.get("swarmAutoNarrator", True)))
            want_mon = bool(hp_cfg.get("autoMonitor", room.get("swarmAutoMonitor", True)))
            live_names = {m["name"] for m in self._hub.list_swarm_members(room_id, include_killed=False)}
            has_narr = any(nm == "narrator" or nm.startswith("narrator-") for nm in live_names)
            has_mon = any(nm == "monitor" or nm.startswith("monitor-") for nm in live_names)
            if want_narr and not has_narr:
                n_name = self._next_helper_name(room_id, "narrator")
                self._hub.upsert_swarm_member(
                    room_id,
                    n_name,
                    role="narrator",
                    vendor=hp_vendor,
                    engine=hp_engine,
                    model=hp_model,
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

        return {
            "ok": True,
            "roomId": room_id,
            "added": [self._hub.get_swarm_member(room_id, member["name"]) or member for member in created_members],
            "autoAttachedHelpers": auto_attached,
            "posts": posts_created,
            "boardHead": self._hub.get_swarm_board_head(room_id),
        }

    def kickoff_default_swarm(
        self,
        *,
        room_id: str,
        goal: str,
        title: str = "",
        tasks: list[str] | None = None,
        force_direct: bool = False,
    ) -> dict[str, Any]:
        """Kick off a Swarm following the room's effective default blueprint (meeting_then_spawn or direct_spawn)."""
        room = self._hub.ensure_default_swarm_state(room_id)
        resolved = self._hub.resolve_room_swarm_blueprint(room_id)
        bp = resolved["effective"]
        clean_goal = (goal or "").strip()
        if not clean_goal:
            raise ValueError("kickoff 需要提供 goal（本轮目标说明）")
        if title:
            self.set_title(room_id, title)

        pl = bp.get("planner") or {}
        im = bp.get("implementer") or {}
        vr = bp.get("verifier") or {}
        has_explicit_tasks = isinstance(tasks, list) and len([t for t in tasks if str(t).strip()]) > 0

        # Phase 1: Short kickoff meeting with Planner when configured and no explicit task slices passed yet
        if bp.get("kickoffMode") == "meeting_then_spawn" and not force_direct and not has_explicit_tasks and pl.get("enabled"):
            existing_live = {m["name"]: m for m in self._hub.list_swarm_members(room_id, include_killed=False)}
            planner_name = next((nm for nm in existing_live if nm == "planner" or nm.startswith("planner-")), "")
            meeting_brief = (
                f"【会前短会 · 方案与边界对齐】\n"
                f"目标：{clean_goal}\n"
                f"拟派实施编队：{im.get('count', 2)}× {im.get('vendor')}/{im.get('model')} (workspace={im.get('workspace')})\n"
                "请只读核查相关代码，给出 1 份精简的任务拆分方案（每片负责哪些文件、禁改边界、验收标准），"
                "完成后在 #main 回复 `@coordinator [done] ...` 供总指挥按默认蓝图批量派单。"
            )
            if planner_name:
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
                    "reusedPlanner": True,
                    "post": post_res.get("post"),
                    "blueprint": bp,
                    "summary": resolved["summary"],
                }
            new_pl_name = self._next_helper_name(room_id, "planner")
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
                "ok": True,
                "phase": "meeting",
                "planner": new_pl_name,
                "reusedPlanner": False,
                "added": add_res.get("added"),
                "autoAttachedHelpers": add_res.get("autoAttachedHelpers"),
                "blueprint": bp,
                "summary": resolved["summary"],
            }

        # Phase 2: Direct dispatch of default blueprint Implementer(s) + optional Verifier
        existing_all = {m["name"] for m in self._hub.list_swarm_members(room_id, include_killed=True)}
        impl_base = "impl"
        if impl_base in existing_all or f"{impl_base}-1" in existing_all:
            seq = 2
            while f"impl{seq}" in existing_all or f"impl{seq}-1" in existing_all:
                seq += 1
            impl_base = f"impl{seq}"

        clean_tasks = [str(t).strip() for t in (tasks or []) if str(t).strip()]
        impl_count = len(clean_tasks) if clean_tasks else max(1, min(6, int(im.get("count") or 2)))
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
        )

        ver_added: list[dict[str, Any]] = []
        if vr.get("enabled"):
            live_members = self._hub.list_swarm_members(room_id, include_killed=False)
            has_ver = any(m["role"] == "verifier" for m in live_members)
            if not has_ver:
                v_name = self._next_helper_name(room_id, "verifier")
                ver_res = self.add_workers(
                    room_id=room_id,
                    name=v_name,
                    role="verifier",
                    vendor=str(vr.get("vendor") or "claude"),
                    model=str(vr.get("model") or ""),
                    effort=str(vr.get("effort") or ""),
                    perm_mode="readonly_plan",
                    workspace=str(vr.get("workspace") or "inherit"),
                    brief=(
                        f"独立只读验收员（目标：{clean_goal[:240]}）。"
                        "先待命；当实施成员在 #main 发 `@verifier [done]` 交单后，按要求只读复核代码/构建/测试并向 @coordinator 汇报结果。"
                    ),
                    auto_spawn_helpers=False,
                )
                ver_added = list(ver_res.get("added") or [])

        return {
            "ok": True,
            "phase": "dispatched",
            "added": list(impl_res.get("added") or []) + ver_added,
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
            mx = max(int(p["seq"]) for p in res["posts"])
            self._hub.update_swarm_member(room_id, as_member, lastReadSeq=max(int(mem["lastReadSeq"]), mx))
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
        if next_vendor not in ("antigravity", "claude", "codex"):
            raise ValueError(f"Invalid vendor: {next_vendor!r}")
        if next_vendor == "codex":
            assert_codex_non_fast_config()
        next_model = (model or "").strip()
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
        if next_vendor != mem["vendor"]:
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
    ) -> dict[str, Any]:
        clean = (name or "").strip().lower()
        if not clean or clean == "coordinator":
            raise ValueError("Cannot kill coordinator")
        return self._request_swarm_command(room_id, "kill", clean, force=force)

    def _kill_member(self, room_id: str, clean: str, force: bool) -> dict[str, Any]:
        room = self._hub.get_or_create_room(room_id)
        repo_cwd = str(room.get("cwd") or DEFAULT_CWD)
        all_live = self._hub.list_swarm_members(room_id, include_killed=False)
        targets = [m for m in all_live if m["name"] == clean or m["groupName"] == clean]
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
                remove_worktree(
                    repo_cwd,
                    m["workspacePath"],
                    m["workspaceBranch"],
                    base_commit=m["baseCommit"],
                    force=force,
                )
            self._hub.update_swarm_member(
                room_id, m["name"], state="killed", activeStartedMs=0, workspacePath="",
            )
            killed.append(m["name"])
        return {"ok": True, "killed": killed}

    def merge_member_worktree(
        self,
        *,
        room_id: str,
        name: str,
        mode: str = "diff",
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
        return integrate_worktree(repo_cwd, mem["workspaceBranch"], mode=mode)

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
        clean = sanitize_worker_name(name)
        if not clean:
            raise ValueError("Invalid member name")
        mem = self._hub.clear_swarm_member_warning(room_id, clean)
        return {"ok": mem is not None, "member": mem, "name": clean}

    def interrupt_member(self, room_id: str, name: str) -> bool:
        clean = (name or "").strip().lower()
        if not clean or self._hub.get_swarm_member(room_id, clean) is None:
            return False
        result = self._request_swarm_command(room_id, "interrupt", clean)
        return bool(result.get("interrupted") or result.get("queued"))

    def _interrupt_member(self, room_id: str, clean: str) -> bool:
        interrupted = self._codex_cli.interrupt(room_id, clean)
        key = (room_id, clean)
        with self._lock:
            handle = self._procs.get(key)
        if handle is not None:
            with handle.lock:
                handle.interrupted = True
                proc = handle.proc
            if proc is not None:
                _terminate_worker_process(proc)
            interrupted = True
        mem = self._hub.get_swarm_member(room_id, clean)
        if handle is None and mem and mem["state"] == "working":
            self._hub.update_swarm_member(room_id, clean, state="waiting", activeStartedMs=0)
        return interrupted

    def get_member_live_items(self, room_id: str, member_name: str = "") -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if member_name:
            clean = member_name.strip().lower()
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
        for h in handles:
            with h.lock:
                out.extend(dict(it) for it in h.live_items)
        return out

    # ===== Overview (`view.json` / `view.html` + clean fallback) =====

    def get_overview_view(self, room_id: str) -> dict[str, Any]:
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
        members = self._hub.list_swarm_members(room_id, include_killed=True)
        board = self._hub.read_swarm_board(room_id, since=0, channel="*", limit=60)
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
                if any(p["author"] == nm and p["isDone"] for p in posts):
                    ws_state = "done"
                workstreams.append(
                    {
                        "id": f"ws-{nm}",
                        "title": nm,
                        "owners": [nm],
                        "state": ws_state,
                        "note": (m["brief"] or "").splitlines()[0][:90],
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
                for _ in range(32):
                    command = self._hub.claim_swarm_command(pid, room_id)
                    if command is None:
                        break
                    command_id = command["id"]
                    try:
                        result = self._execute_swarm_command(command)
                    except Exception as exc:
                        error = str(exc) or type(exc).__name__
                        self._hub.finish_swarm_command(command_id, pid, error)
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
            self._launch_member_turn(room_id, name, startup=True, fork_from_session=payload["forkFromSession"])
        elif action == "wake_narrator":
            self._wake_narrator_async(room_id, name, startup=True)
        elif action == "wake_monitor":
            self._wake_monitor_async(room_id, name)
        elif action == "interrupt":
            return {"ok": True, "interrupted": self._interrupt_member(room_id, name)}
        elif action == "kill":
            return self._kill_member(room_id, name, bool(payload.get("force", False)))
        elif action == "model":
            return self._switch_member_model(room_id, name, **payload)
        elif action == "kickoff":
            return self.kickoff(
                room_id,
                goal=str(payload.get("goal") or ""),
                tasks=payload.get("tasks") if isinstance(payload.get("tasks"), list) else None,
                force_direct=bool(payload.get("forceDirect", False)),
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
                n=int(payload.get("n") or 1),
                fork_from=str(payload.get("fork") or ""),
            )
        elif action == "merge":
            return self.merge_member(room_id, name, commit_message=str(payload.get("commitMessage") or ""))
        elif action == "title":
            return self.set_title(room_id, str(payload.get("title") or ""))
        elif action == "done":
            return self.mark_done(room_id, bool(payload.get("done", True)))
        else:
            raise ValueError(f"Unknown Swarm command: {action!r}")
        return {"ok": True}

    def _resolve_wake_targets(self, room_id: str, post: dict[str, Any]) -> list[dict[str, Any]]:
        author = str(post.get("author") or "").lower()
        channel = str(post.get("channel") or "main").lower()
        mentions = [str(m).lower() for m in (post.get("mentions") or [])]
        live = self._hub.list_swarm_members(room_id, include_killed=False, ensure=False)
        targets: list[dict[str, Any]] = []
        seen: set[str] = set()

        def _add(m: dict[str, Any]) -> None:
            if m["name"] == author or m["name"] in seen:
                return
            seen.add(m["name"])
            targets.append(m)

        has_all = "all" in mentions
        chan_mentions = {tok[1:] for tok in mentions if tok.startswith("#") and tok != "#main"}
        name_mentions = {tok for tok in mentions if not tok.startswith("#") and tok != "all"}

        for m in live:
            nm = m["name"]
            if nm == author:
                continue
            if m["role"] == "narrator":
                _add(m)
                continue
            if has_all and m["role"] in ("worker", "verifier"):
                _add(m)
                continue
            if nm in name_mentions or (m["groupName"] and m["groupName"] in name_mentions):
                _add(m)
                continue
            if chan_mentions and any(c in chan_mentions for c in m["channels"]):
                _add(m)
                continue
            if (not m["parkedMentionsOnly"]) and m["role"] in ("worker", "verifier") and (channel in m["channels"] or channel == "main"):
                _add(m)
        return targets

    def _dispatch_wakes_for_post(self, room_id: str, post: dict[str, Any]) -> list[str]:
        targets = self._resolve_wake_targets(room_id, post)
        woken: list[str] = []
        room_obj = self._hub.get_room(room_id) or {}
        for m in targets:
            nm = m["name"]
            if nm == "coordinator":
                # Wake whichever vendor currently serves as Swarm coordinator (Antigravity / Claude / Codex)
                coord_vendor = str(m.get("vendor") or room_roles(room_obj)[0] or "antigravity").strip().lower()
                if coord_vendor not in ("antigravity", "claude", "codex"):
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
                if self._wake_narrator_async(room_id, nm):
                    woken.append(nm)
                continue
            if m["role"] == "monitor":
                if self._wake_monitor_async(room_id, nm):
                    woken.append(nm)
                continue
            if m["state"] in ("waiting", "stopped") and int(post["seq"]) > int(m["parkedSinceSeq"]):
                if not self._launch_member_turn(room_id, nm, startup=False):
                    continue
                woken.append(nm)
        return woken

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

    def _live_working_keys(self) -> set[tuple[str, str]]:
        keys: set[tuple[str, str]] = set()
        with self._lock:
            keys.update(self._procs.keys())
        try:
            with self._codex_cli._lock:
                for k, st in self._codex_cli._states.items():
                    with st.lock:
                        if st.run is not None:
                            keys.add(k)
        except Exception:
            pass
        return keys

    def _reconcile_stuck_members(self) -> None:
        now_m = time.monotonic()
        # 1) Watchdog: interrupt monitor / narrator subprocesses stuck > 5 minutes
        stale_helpers: list[tuple[str, str]] = []
        with self._lock:
            for (rid, mname), handle in list(self._procs.items()):
                if handle.role in ("monitor", "narrator") and (now_m - handle.started_mono) > 300.0:
                    stale_helpers.append((rid, mname))
        for rid, mname in stale_helpers:
            _log(f"Watchdog interrupting stuck {mname} in {rid} (>300s)")
            self._interrupt_member(rid, mname)
        # 2) Clear orphaned DB 'working' rows whose owning subprocess no longer exists
        try:
            self._hub.reset_orphaned_working_members(self._live_working_keys(), min_age_ms=45_000)
        except Exception:
            pass

    def _scheduler_tick(self) -> None:
        with self._command_lock:
            if self._has_remote_ui_host():
                return
            self._reconcile_stuck_members()
            self._drain_swarm_commands()
            for room in self._hub.list_rooms():
                if not room.get("swarmEnabled"):
                    continue
                rid = room["id"]
                head = self._hub.get_swarm_board_head(rid)
                members = self._hub.list_swarm_members(rid, include_killed=False, ensure=False)
                for member in members:
                    # Catch new posts accumulated while Narrator was busy or cooling down.
                    if member["role"] == "narrator" and head > int(member["lastReadSeq"]):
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
    ) -> bool:
        key = (room_id, member_name)
        with self._lock:
            if key in self._procs:
                return False
        room = self._hub.get_or_create_room(room_id)
        mem = self._hub.get_swarm_member(room_id, member_name)
        if mem is None or mem["state"] in ("killed", "working") or mem["retryAfterMs"] > now_ms():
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

        primary_ch = next((c for c in mem["channels"] if c != "main"), "main")
        head_before = self._hub.get_swarm_board_head(room_id)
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
            )
        else:
            delta = self._hub.read_swarm_board(
                room_id,
                since=mem["lastReadSeq"],
                channel="*",
                limit=30,
            )
            posts = delta["posts"]
            if not posts:
                return False
            read_seq = max(int(p["seq"]) for p in posts)
            prompt = build_worker_wake_prompt(
                room_id=room_id,
                member_name=mem["name"],
                primary_channel=primary_ch,
                posts=posts,
            )

        vendor = mem["vendor"]
        prev_read_seq = int(mem["lastReadSeq"] or 0)
        handle = _WorkerProcHandle(member_name, vendor)
        if not self._hub.start_swarm_member_turn(room_id, member_name, handle.started_ms, read_seq):
            return False
        with self._lock:
            self._procs[key] = handle
        last_post_before = int(mem["lastPostSeq"] or 0)

        def _finish(res: dict[str, Any]) -> None:
            is_quota = bool(res.get("isQuotaError"))
            err_msg = str(res.get("error") or "").strip()
            final_txt = str(res.get("text") or "").strip()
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
                helper = cur["role"] in ("narrator", "monitor")
                patch: dict[str, Any] = {
                    "state": "waiting",
                    "activeStartedMs": 0,
                    "lastError": failure[:2000],
                    "retryAfterMs": now_ms() + _HELPER_FAILURE_BACKOFF_MS if helper and failure else 0,
                }
                if helper and failure:
                    patch["lastReadSeq"] = prev_read_seq
                elif not helper:
                    patch["lastReadSeq"] = max(int(cur["lastReadSeq"]), self._hub.get_swarm_board_head(room_id))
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

            if is_quota and not interrupted and cur["role"] != "narrator":
                # Zero silent downgrade: explicitly report quota exhaustion to coordinator!
                self.post_message(
                    room_id=room_id,
                    author=member_name,
                    channel=primary_ch,
                    text=f"@coordinator [quota] 成员 `{member_name}`（{cur['vendor']}/{cur['model']}）额度不足：{err_msg[:300]}。请确认是否通过 hub_swarm(action='model') 切换模型。",
                )
                return

            # Auto-mirror worker output onto board if it forgot to call hub_post_message
            cur_after = self._hub.get_swarm_member(room_id, member_name)
            did_post = bool(cur_after and int(cur_after["lastPostSeq"] or 0) > last_post_before)
            if (
                not did_post
                and not interrupted
                and cur["role"] in ("worker", "verifier")
                and (final_txt or failure)
            ):
                body = f"@coordinator [error] 执行异常：{failure[:600]}" if failure else final_txt
                if not parse_board_mentions(body):
                    body = f"@coordinator {body}"
                self.post_message(room_id=room_id, author=member_name, channel=primary_ch, text=body)

        cwd = mem["workspacePath"] or str(room.get("cwd") or DEFAULT_CWD)
        mcp_cmd = self._mcp_cmd_for_member(room_id, member_name)

        try:
            if vendor == "codex":
                res = self._codex_cli.send_prompt(
                    room_id=room_id,
                    prompt=prompt,
                    kind="review" if mem["role"] in ("verifier", "monitor") else "implement",
                    member_name=member_name,
                    session_id=mem["sessionRef"] or "",
                    fork_from_session=fork_from_session,
                    cwd=cwd,
                    model=mem["model"] or "gpt-6.3-astra",
                    effort=mem["effort"] or str(room.get("codexEffort") or ""),
                    sandbox="read-only" if mem["role"] in ("verifier", "monitor") else (str(room.get("codexSandbox") or "danger-full-access")),
                    approval="never",
                    mcp_server_cmd=mcp_cmd,
                    swarm_mode=True,
                    on_complete=_finish,
                )
                if not res.get("ok"):
                    raise RuntimeError(res.get("error") or "Codex CLI launch failed")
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
                }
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
                "cwd": cwd if Path(cwd).is_dir() else DEFAULT_CWD,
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
        final_txt = "\n\n".join(p.strip() for p in final_parts if p.strip()).strip()
        on_done(
            {
                "ok": not handle.interrupted and not err_text,
                "interrupted": handle.interrupted,
                "isQuotaError": bool(err_text and _QUOTA_ERR_RE.search(err_text)),
                "error": err_text,
                "text": final_txt,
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
                "cwd": cwd if Path(cwd).is_dir() else DEFAULT_CWD,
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
                u_in = int(result_usage.get("input_tokens") or 0)
                u_cache = int(result_usage.get("cache_read_tokens") or 0)
                u_out = int(result_usage.get("output_tokens") or 0)
                rid_val = str(mem.get("roomId") or DEFAULT_ROOM_ID)
                gross_in, d_cache, d_out = self._hub.consume_ag_usage_delta(
                    cid,
                    room_id=rid_val,
                    model=eff_model,
                    cum_uncached_in=u_in,
                    cum_cache_read=u_cache,
                    cum_out=u_out,
                )
                if gross_in + d_out > 0:
                    eff_sec = result_duration_sec if result_duration_sec > 0.05 else (time.monotonic() - started_mono)
                    dur_ms = max(250, int(eff_sec * 1000))
                    self._hub.record_token_ledger(
                        room_id=rid_val,
                        task_id=f"swarm:{mem['name']}:{handle.started_ms}",
                        provider="antigravity",
                        model=eff_model,
                        input_tokens=gross_in,
                        cached_input_tokens=d_cache,
                        output_tokens=d_out,
                        duration_ms=dur_ms,
                        session_id=cid,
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
