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

from agy_bridge import FALLBACK_AG_MODELS, get_agy_quota_cached, resolve_agy_binary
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


def _log(msg: str) -> None:
    sys.stderr.write(f"[swarm-engine] {msg}\n")
    sys.stderr.flush()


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

    def __init__(self, hub: HubStore, codex_cli: CodexCliBridge) -> None:
        self._hub = hub
        self._codex_cli = codex_cli
        self._base_dir = hub.db_path.parent
        self._lock = threading.RLock()
        self._procs: dict[tuple[str, str], _WorkerProcHandle] = {}
        # Track last board seq already scanned by the background doorbell loop
        self._dispatched_seq: dict[str, int] = {}
        # Track monitor timer state per room: (last_tick_mono, last_seen_head, idle_ticks)
        self._monitor_state: dict[str, list[Any]] = {}
        self._stop = threading.Event()
        self._loop_thread: threading.Thread | None = None

    def start_background_loop(self) -> None:
        with self._lock:
            if self._loop_thread is not None and self._loop_thread.is_alive():
                return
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
        d = self._base_dir / "swarm_views" / safe
        d.mkdir(parents=True, exist_ok=True)
        return d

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
                "codex": "gpt-6.2-sol",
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
        if not eff_model and str(slot_cfg.get("vendor") or "").lower() == clean_vendor:
            eff_model = str(slot_cfg.get("model") or "").strip()
        if clean_vendor == "antigravity":
            eff_model = eff_model or DEFAULT_AG_MODEL
            eff_engine = "agy_cli"
        elif clean_vendor == "claude":
            eff_model = eff_model or str(room.get("claudeModel") or "claude-opus-5-5")
            eff_engine = "cli"
        else:
            assert_codex_non_fast_config()
            eff_model = eff_model or str(room.get("codexModel") or "gpt-6.2-sol")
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
            ws_path = repo_cwd
            ws_branch = ""
            base_commit = ""
            if clean_ws in ("share", "branch") and clean_role in ("worker", "verifier"):
                wt = ensure_worktree(repo_cwd, room_id, wname, self._base_dir)
                ws_path = wt["workspacePath"]
                ws_branch = wt["workspaceBranch"]
                base_commit = wt["baseCommit"]

            mem = self._hub.upsert_swarm_member(
                room_id,
                wname,
                role=clean_role,
                vendor=clean_vendor,
                engine=eff_engine,
                model=eff_model,
                effort=(effort or "").strip(),
                perm_mode="readonly_plan" if clean_role in ("verifier", "monitor") else perm_mode,
                workspace_mode="share" if clean_ws in ("share", "branch") else "inherit",
                workspace_path=ws_path,
                workspace_branch=ws_branch,
                base_commit=base_commit,
                state="waiting",
                brief=wbrief,
                group_name=group_name,
                channels=chan_list,
                parked_since_seq=head_before,
                parked_mentions_only=(clean_role != "narrator"),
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
                    author_vendor="antigravity",
                )
                posts_created.append(post)
                # Update cursor past startup brief & launch worker immediately
                self._hub.update_swarm_member(
                    room_id, wname, parkedSinceSeq=post["seq"], lastReadSeq=post["seq"],
                )
                self._launch_member_turn(
                    room_id,
                    wname,
                    startup=True,
                    fork_from_session=fork_sid,
                )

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
                )
                auto_attached.append(n_name)
                self._wake_narrator_async(room_id, n_name)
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
                self._monitor_state[room_id] = [time.monotonic(), cur_head, 0]

        if clean_role == "narrator":
            self._wake_narrator_async(room_id, base_name)
        elif clean_role == "monitor":
            self._monitor_state[room_id] = [time.monotonic(), self._hub.get_swarm_board_head(room_id), 0]

        return {
            "ok": True,
            "roomId": room_id,
            "added": created_members,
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
        # Coordinator posting `[done]` with no `@mention` marks the Swarm finished (monitor goes dormant!)
        if clean_author == "coordinator" and is_done and not mentions:
            self._hub.update_room(room_id, swarmDone=True)
        elif clean_author in ("coordinator", "user") and mentions:
            self._hub.update_room(room_id, swarmDone=False)

        woken = self._dispatch_wakes_for_post(room_id, post)
        with self._lock:
            self._dispatched_seq[room_id] = max(self._dispatched_seq.get(room_id, 0), post["seq"])
        return {"ok": True, "post": post, "woken": woken}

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
        room = self._hub.get_or_create_room(room_id)
        repo_cwd = str(room.get("cwd") or DEFAULT_CWD)
        clean = (name or "").strip().lower()
        if not clean or clean == "coordinator":
            raise ValueError("Cannot kill coordinator")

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
            self.interrupt_member(room_id, m["name"])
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

    def interrupt_member(self, room_id: str, name: str) -> bool:
        clean = (name or "").strip().lower()
        interrupted = self._codex_cli.interrupt(room_id, clean)
        key = (room_id, clean)
        with self._lock:
            handle = self._procs.get(key)
        if handle is not None:
            with handle.lock:
                handle.interrupted = True
                proc = handle.proc
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            interrupted = True
        mem = self._hub.get_swarm_member(room_id, clean)
        if mem and mem["state"] == "working":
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

    # ===== Doorbell Routing & Background Scheduler =====

    def _resolve_wake_targets(self, room_id: str, post: dict[str, Any]) -> list[dict[str, Any]]:
        author = str(post.get("author") or "").lower()
        channel = str(post.get("channel") or "main").lower()
        mentions = [str(m).lower() for m in (post.get("mentions") or [])]
        live = self._hub.list_swarm_members(room_id, include_killed=False)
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
        room = self._hub.get_or_create_room(room_id)
        for m in targets:
            nm = m["name"]
            if nm == "coordinator":
                # Wake Antigravity IDE coordinator via existing wake_events pipeline!
                self._hub.enqueue_wake_event(
                    room_id=room_id,
                    source_agent=str(post["author"]),
                    target_agent="antigravity",
                    reason="swarm_board_mention",
                    dedup_key=f"swarm:{room_id}:{post['seq']}:coord",
                    summary_text=f"[Swarm 留言板 #{post['seq']} · {post['author']}]\n{post['text'][:1800]}",
                    target_ide_conversation_id=str(room.get("agIdeConversationId") or ""),
                )
                woken.append(nm)
                continue
            if m["role"] == "narrator":
                if m["state"] != "working":
                    self._wake_narrator_async(room_id, nm)
                    woken.append(nm)
                continue
            if m["role"] == "monitor":
                if m["state"] != "working":
                    self._wake_monitor_async(room_id, nm)
                    woken.append(nm)
                continue
            if m["state"] in ("waiting", "stopped"):
                self._launch_member_turn(room_id, nm, startup=False)
                woken.append(nm)
        return woken

    def _scheduler_loop(self) -> None:
        while not self._stop.wait(1.5):
            try:
                rooms = self._hub.list_rooms()
                for rm in rooms:
                    if not rm.get("swarmEnabled"):
                        continue
                    rid = rm["id"]
                    # 1) Catch any board posts written externally via hub_swarm_mcp.py (Claude/Codex CLI workers)
                    head = self._hub.get_swarm_board_head(rid)
                    last_disp = self._dispatched_seq.get(rid)
                    if last_disp is None:
                        self._dispatched_seq[rid] = head
                    elif head > last_disp:
                        delta = self._hub.read_swarm_board(rid, since=last_disp, channel="*", limit=50)
                        for p in delta["posts"]:
                            self._dispatch_wakes_for_post(rid, p)
                            last_disp = max(last_disp, int(p["seq"]))
                        self._dispatched_seq[rid] = last_disp

                    # 2) Drive Monitor 3-minute timer tick (with auto-dormancy on [done] or 5 idle ticks)
                    self._maybe_tick_monitor(rm, head)
            except Exception as exc:
                _log(f"scheduler tick error: {exc}")

    def _maybe_tick_monitor(self, room: dict[str, Any], head: int) -> None:
        rid = room["id"]
        if room.get("swarmDone") or not room.get("swarmAutoMonitor", True):
            return
        members = self._hub.list_swarm_members(rid, include_killed=False)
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
        self._wake_monitor_async(rid, mon["name"])

    # ===== Multi-Vendor Subprocess Launchers =====

    def _launch_member_turn(
        self,
        room_id: str,
        member_name: str,
        *,
        startup: bool,
        fork_from_session: str = "",
        custom_prompt: str = "",
    ) -> None:
        room = self._hub.get_or_create_room(room_id)
        mem = self._hub.get_swarm_member(room_id, member_name)
        if mem is None or mem["state"] in ("killed", "working"):
            return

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
                return
            mx = max(int(p["seq"]) for p in posts)
            self._hub.update_swarm_member(room_id, member_name, lastReadSeq=mx)
            prompt = build_worker_wake_prompt(
                room_id=room_id,
                member_name=mem["name"],
                primary_channel=primary_ch,
                posts=posts,
            )

        self._hub.update_swarm_member(room_id, member_name, state="working", activeStartedMs=now_ms(), quotaError="")
        last_post_before = int(mem["lastPostSeq"] or 0)

        def _finish(res: dict[str, Any]) -> None:
            cur = self._hub.get_swarm_member(room_id, member_name)
            if cur is None or cur["state"] == "killed":
                return
            new_sid = str(res.get("sessionId") or cur.get("sessionRef") or "").strip()
            is_quota = bool(res.get("isQuotaError"))
            err_msg = str(res.get("error") or "").strip()
            final_txt = str(res.get("text") or "").strip()

            patch: dict[str, Any] = {
                "state": "waiting",
                "activeStartedMs": 0,
                "lastReadSeq": max(int(cur["lastReadSeq"]), self._hub.get_swarm_board_head(room_id)),
            }
            if new_sid:
                patch["sessionRef"] = new_sid
            if is_quota:
                patch["quotaError"] = err_msg or "Model quota exhausted"
            self._hub.update_swarm_member(room_id, member_name, **patch)

            if is_quota and cur["role"] != "narrator":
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
                and not res.get("interrupted")
                and cur["role"] in ("worker", "verifier")
                and (final_txt or err_msg)
            ):
                body = final_txt if final_txt else f"@coordinator [error] 执行异常：{err_msg[:600]}"
                if not parse_board_mentions(body):
                    body = f"@coordinator {body}"
                self.post_message(room_id=room_id, author=member_name, channel=primary_ch, text=body)

        vendor = mem["vendor"]
        cwd = mem["workspacePath"] or str(room.get("cwd") or DEFAULT_CWD)
        mcp_cmd = self._mcp_cmd_for_member(room_id, member_name)

        if vendor == "codex":
            res = self._codex_cli.send_prompt(
                room_id=room_id,
                prompt=prompt,
                kind="review" if mem["role"] in ("verifier", "monitor") else "implement",
                member_name=member_name,
                session_id=mem["sessionRef"] or "",
                fork_from_session=fork_from_session,
                cwd=cwd,
                model=mem["model"] or "gpt-6.2-sol",
                effort=mem["effort"] or str(room.get("codexEffort") or ""),
                sandbox="read-only" if mem["role"] in ("verifier", "monitor") else (str(room.get("codexSandbox") or "danger-full-access")),
                approval="never",
                mcp_server_cmd=mcp_cmd,
                swarm_mode=True,
                on_complete=_finish,
            )
            if not res.get("ok"):
                _finish({"ok": False, "error": res.get("error") or "Codex CLI launch failed", "isQuotaError": False})
            return

        if vendor == "claude":
            threading.Thread(
                target=self._run_claude_worker,
                args=(room_id, mem, cwd, prompt, mcp_cmd, _finish),
                daemon=True,
                name=f"swarm-cl-{room_id}-{member_name}",
            ).start()
            return

        # Default: Antigravity (`agy.exe` CLI)
        threading.Thread(
            target=self._run_agy_worker,
            args=(room_id, mem, cwd, prompt, _finish),
            daemon=True,
            name=f"swarm-ag-{room_id}-{member_name}",
        ).start()

    def _wake_narrator_async(self, room_id: str, narrator_name: str) -> None:
        room = self._hub.get_or_create_room(room_id)
        board = self._hub.read_swarm_board(room_id, since=0, channel="*", limit=100)
        prompt = build_narrator_startup_prompt(
            room_id=room_id,
            room_name=str(room.get("name") or room_id),
            swarm_view_dir=self._swarm_view_dir(room_id),
            default_prefs_path=self._default_narrator_prefs_path(),
            posts=board["posts"],
            members_summary=_format_status_table(self._hub, room_id),
        )
        self._launch_member_turn(room_id, narrator_name, startup=False, custom_prompt=prompt)

    def _wake_monitor_async(self, room_id: str, monitor_name: str) -> None:
        room = self._hub.get_or_create_room(room_id)
        board = self._hub.read_swarm_board(room_id, since=0, channel="*", limit=40)
        prompt = build_monitor_tick_prompt(
            room_id=room_id,
            room_name=str(room.get("name") or room_id),
            status_table=_format_status_table(self._hub, room_id),
            recent_posts=board["posts"],
        )
        self._launch_member_turn(room_id, monitor_name, startup=False, custom_prompt=prompt)

    def _run_claude_worker(
        self,
        room_id: str,
        mem: dict[str, Any],
        cwd: str,
        prompt: str,
        mcp_cmd: list[str],
        on_done: Any,
    ) -> None:
        key = (room_id, mem["name"])
        handle = _WorkerProcHandle(mem["name"], "claude")
        with self._lock:
            self._procs[key] = handle

        mcp_tmp: Path | None = None
        final_parts: list[str] = []
        stderr_lines: list[str] = []
        err_text = ""
        sid = mem.get("sessionRef") or ""

        try:
            binary = resolve_claude_cli_binary()
            if not binary:
                raise RuntimeError("未检测到 claude.exe，无法启动 Claude CLI Swarm Worker。")
            guard = check_cli_network_guard(wait_sec=4.5, claude_exe=binary)
            if not guard.get("ready"):
                raise RuntimeError(f"Fail-Closed 隔离拦截：{guard.get('reason') or '安全网关未放行'}")
            iso = CliIsolationContext.from_guard(guard)
            env = build_isolated_cli_env(iso)

            mcp_cfg = {
                "mcpServers": {
                    "hub-swarm": {
                        "command": mcp_cmd[0],
                        "args": mcp_cmd[1:],
                    }
                }
            }
            fd, tmp_name = tempfile.mkstemp(prefix=f"swarm_mcp_{mem['name']}_", suffix=".json")
            os.close(fd)
            mcp_tmp = Path(tmp_name)
            mcp_tmp.write_text(json.dumps(mcp_cfg, ensure_ascii=False), encoding="utf-8")

            cmd = [
                binary,
                "-p",
                "--output-format",
                "stream-json",
                "--verbose",
                "--mcp-config",
                str(mcp_tmp),
            ]
            if sid:
                cmd.extend(["--resume", sid])
            if mem["model"]:
                cmd.extend(["--model", mem["model"]])
            if mem["permMode"] == "full_access" and mem["role"] not in ("verifier", "monitor"):
                cmd.append("--dangerously-skip-permissions")
            else:
                cmd.extend(["--permission-mode", "plan"])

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
            proc = subprocess.Popen(cmd, **kwargs)
            with handle.lock:
                handle.proc = proc

            def _drain() -> None:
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
                    if ev.get("is_error"):
                        err_text = str(ev.get("result") or "Claude CLI error")
                    elif ev.get("result"):
                        final_parts.append(str(ev["result"]))

            rc = proc.wait()
            et.join(timeout=1.5)
            if rc != 0 and not err_text and not handle.interrupted:
                err_text = "\n".join(stderr_lines[-8:]) or f"claude exited with code {rc}"
        except Exception as exc:
            err_text = str(exc)
        finally:
            if mcp_tmp is not None:
                try:
                    mcp_tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            with self._lock:
                if self._procs.get(key) is handle:
                    self._procs.pop(key, None)

        final_txt = "\n\n".join(p.strip() for p in final_parts if p.strip()).strip()
        on_done(
            {
                "ok": (not handle.interrupted) and (not err_text or bool(final_txt)),
                "interrupted": handle.interrupted,
                "isQuotaError": bool(err_text and _QUOTA_ERR_RE.search(err_text)),
                "error": err_text,
                "text": final_txt,
                "sessionId": sid,
            }
        )

    def _run_agy_worker(
        self,
        room_id: str,
        mem: dict[str, Any],
        cwd: str,
        prompt: str,
        on_done: Any,
    ) -> None:
        key = (room_id, mem["name"])
        handle = _WorkerProcHandle(mem["name"], "antigravity")
        with self._lock:
            self._procs[key] = handle

        final_parts: list[str] = []
        stderr_lines: list[str] = []
        err_text = ""
        cid = mem.get("sessionRef") or ""

        try:
            binary = resolve_agy_binary()
            model = (mem.get("model") or DEFAULT_AG_MODEL).strip() or DEFAULT_AG_MODEL
            mode_arg = "plan" if mem["role"] in ("verifier", "monitor") else "auto"
            cmd = [
                binary,
                "-p",
                "--output-format",
                "stream-json",
                "--model",
                model,
                "--mode",
                mode_arg,
            ]
            if cid:
                cmd.extend(["--conversation", cid])
            if mem.get("effort"):
                cmd.extend(["--effort", str(mem["effort"])])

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
            proc = subprocess.Popen(cmd, **kwargs)
            with handle.lock:
                handle.proc = proc

            def _drain() -> None:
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
                ev_cid = ev.get("conversation_id") or ev.get("conversationId")
                if ev_cid:
                    cid = str(ev_cid).strip()
                etype = str(ev.get("type") or "")
                if etype in ("assistant", "message", "delta", "text"):
                    txt = str(ev.get("text") or ev.get("content") or "")
                    if txt:
                        final_parts.append(txt)
                        with handle.lock:
                            handle.live_items = [
                                {
                                    "key": f"swag:{mem['name']}:msg",
                                    "kind": "assistant",
                                    "sender": "antigravity",
                                    "senderName": mem["name"],
                                    "title": mem["name"],
                                    "memberName": mem["name"],
                                    "text": "".join(final_parts)[-4000:],
                                    "tsMs": now_ms(),
                                    "running": True,
                                }
                            ]
                elif etype == "result":
                    if ev.get("is_error") or ev.get("error"):
                        err_text = str(ev.get("error") or ev.get("result") or "agy error")
                    elif ev.get("result") and not final_parts:
                        final_parts.append(str(ev["result"]))
                elif etype == "error":
                    err_text = str(ev.get("message") or ev.get("error") or "agy error")

            rc = proc.wait()
            et.join(timeout=1.5)
            if rc != 0 and not err_text and not handle.interrupted:
                err_text = "\n".join(stderr_lines[-8:]) or f"agy exited with code {rc}"
        except Exception as exc:
            err_text = str(exc)
        finally:
            with self._lock:
                if self._procs.get(key) is handle:
                    self._procs.pop(key, None)

        final_txt = "".join(final_parts).strip()
        on_done(
            {
                "ok": (not handle.interrupted) and (not err_text or bool(final_txt)),
                "interrupted": handle.interrupted,
                "isQuotaError": bool(err_text and _QUOTA_ERR_RE.search(err_text)),
                "error": err_text,
                "text": final_txt,
                "sessionId": cid,
            }
        )
