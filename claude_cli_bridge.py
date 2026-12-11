#!/usr/bin/env python3
"""Background isolated Claude Code CLI (`claude.exe`) bridge for the 3-AI Collaboration Hub.

Runs `claude.exe -p ... --output-format stream-json --verbose` strictly inside the
fail-closed `127.0.0.1:27894` network guard environment when `~/.claude-network-guard`
is present, streaming steps/progress/usage back into SQLite and auto-waking
`@Antigravity` upon task completion.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

from claude_cli_guard import (
    CliIsolationContext,
    build_isolated_cli_env,
    check_cli_network_guard,
    refresh_claude_oauth_quota_async,
    resolve_claude_cli_binary,
)
from hub_store import DEFAULT_CWD, DEFAULT_ROOM_ID, HubStore, estimate_text_tokens, extract_mentions, now_ms, room_roles
from ide_bridge import IdeConversationBridge


def _clip_ctx(text: str, max_chars: int) -> str:
    clean = " ".join((text or "").split())
    if len(clean) <= max_chars:
        return clean
    return clean[: max(0, max_chars - 1)].rstrip() + "…"


class _ClaudeSessionOutputTracker:
    """Incrementally reads finalized per-message `output_tokens` from Claude CLI's own session JSONL.

    Claude Code CLI's stdout `--output-format stream-json` emits early `message_start` placeholder
    `output_tokens` (often 1~9) on intermediate `assistant` frames, while the session `.jsonl` file
    under `~/.claude/projects/*/<session_id>.jsonl` carries the true finalized `output_tokens`
    (including thinking + text + tool_use).
    """

    def __init__(self) -> None:
        self._sid = ""
        self._path: Path | None = None
        self._last_probe_mono = 0.0
        self._mtime_ns = 0
        self._size = 0
        self._outputs: dict[str, int] = {}

    def _locate(self, session_id: str) -> Path | None:
        if not session_id:
            return None
        if self._sid == session_id and self._path is not None and self._path.is_file():
            return self._path
        now_m = time.monotonic()
        if self._sid == session_id and (now_m - self._last_probe_mono) < 2.0:
            return self._path
        self._sid = session_id
        self._last_probe_mono = now_m
        self._path = None
        self._mtime_ns = 0
        self._size = 0
        self._outputs = {}
        proj_root = Path.home() / ".claude" / "projects"
        if not proj_root.is_dir():
            return None
        fname = f"{session_id}.jsonl"
        try:
            for d in proj_root.iterdir():
                if not d.is_dir():
                    continue
                cand = d / fname
                if cand.is_file():
                    self._path = cand
                    return cand
        except OSError:
            pass
        return None

    def get_outputs(self, session_id: str) -> dict[str, int]:
        p = self._locate(session_id)
        if p is None:
            return self._outputs
        try:
            st = p.stat()
        except OSError:
            return self._outputs
        if st.st_mtime_ns == self._mtime_ns and st.st_size == self._size:
            return self._outputs
        self._mtime_ns = st.st_mtime_ns
        self._size = st.st_size
        out_map: dict[str, int] = {}
        try:
            with p.open("rb") as fh:
                if st.st_size > 2_500_000:
                    fh.seek(st.st_size - 2_500_000)
                    fh.readline()
                raw = fh.read().decode("utf-8", errors="replace")
            for ln in raw.splitlines():
                if '"assistant"' not in ln or '"output_tokens"' not in ln:
                    continue
                try:
                    obj = json.loads(ln)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict) or obj.get("type") != "assistant":
                    continue
                msg = obj.get("message")
                if not isinstance(msg, dict):
                    continue
                mid = str(msg.get("id") or "").strip()
                u = msg.get("usage")
                if not mid or not isinstance(u, dict):
                    continue
                ot = int(u.get("output_tokens") or 0)
                if ot > out_map.get(mid, 0):
                    out_map[mid] = ot
        except OSError:
            return self._outputs
        self._outputs = out_map
        return self._outputs


def _log(msg: str) -> None:
    sys.stderr.write(f"[claude-cli-bridge] {msg}\n")
    sys.stderr.flush()


def _map_claude_cli_model(raw: str) -> str:
    """Map UI friendly Claude model names to valid Claude Code CLI --model aliases."""
    s = (raw or "").strip()
    if not s:
        return ""
    low = s.lower()
    if low.startswith("claude-"):
        return s
    if "opus" in low:
        return "opus"
    if "haiku" in low:
        return "haiku"
    if "sonnet" in low:
        return "sonnet"
    return s


def _map_claude_cli_effort(raw: str) -> str:
    """Map UI effort level to valid Claude Code CLI --effort values (low/medium/high/xhigh/max)."""
    low = (raw or "").strip().lower()
    if low in ("low", "medium", "high", "xhigh", "max"):
        return low
    return ""


def _parse_claude_rate_limit(rl: dict[str, Any]) -> dict[str, Any] | None:
    """Parse Anthropic Claude Code CLI stream-json rate_limit_event into normalized quota info."""
    if not isinstance(rl, dict):
        return None
    status = str(rl.get("status") or "").strip().lower()
    rl_type = str(rl.get("rateLimitType") or rl.get("rate_limit_type") or "").strip().lower()
    raw_util = rl.get("utilization")
    if raw_util is None:
        raw_util = rl.get("usedPercent")
    if raw_util is None:
        raw_util = rl.get("used_percent")
    used_pct: float | None = None
    if raw_util is not None:
        try:
            val = float(raw_util)
            if 0.0 <= val <= 1.0:
                val *= 100.0
            used_pct = round(max(0.0, min(100.0, val)), 1)
        except (ValueError, TypeError):
            used_pct = None
    resets_at = 0
    raw_reset = rl.get("resetsAt") or rl.get("resets_at") or 0
    try:
        resets_at = int(float(raw_reset))
    except (ValueError, TypeError):
        resets_at = 0
    if used_pct is None and not status and not resets_at:
        return None
    out: dict[str, Any] = {
        "source": "cli_rate_limit",
        "sampledAtMs": now_ms(),
        "status": status or "allowed",
        "rateLimitType": rl_type or "five_hour",
        "resetsAt": resets_at,
    }
    overage_status = str(rl.get("overageStatus") or rl.get("overage_status") or "").strip().lower()
    if overage_status:
        out["overageStatus"] = overage_status
    is_seven_day = "seven" in rl_type or "7d" in rl_type or "week" in rl_type
    if resets_at > 0:
        if is_seven_day:
            out["sevenDayResetsAt"] = resets_at
        else:
            out["fiveHourResetsAt"] = resets_at
    if used_pct is not None:
        out["usedPct"] = used_pct
        out["remainingPct"] = round(max(0.0, 100.0 - used_pct), 1)
        if is_seven_day:
            out["sevenDayUsedPct"] = used_pct
            out["sevenDayRemainingPct"] = round(max(0.0, 100.0 - used_pct), 1)
        else:
            out["fiveHourUsedPct"] = used_pct
            out["fiveHourRemainingPct"] = round(max(0.0, 100.0 - used_pct), 1)
    return out


def _format_tool_step(name: str, inp: dict[str, Any]) -> tuple[str, str]:
    n = (name or "tool").strip()
    low = n.lower()
    if low in ("bash", "powershell", "shell", "command"):
        cmd = str(inp.get("command") or inp.get("cmd") or "").strip()
        one = " ".join(cmd.split())
        if len(one) > 130:
            one = one[:127] + "..."
        return (f"命令: {one}" if one else f"命令: {n}", cmd)
    if low in ("write", "write_file", "create_file"):
        p = str(inp.get("file_path") or inp.get("path") or "")
        return (f"文件写入: {Path(p).name if p else n}", p)
    if low in ("edit", "multiedit", "edit_file", "str_replace"):
        p = str(inp.get("file_path") or inp.get("path") or "")
        return (f"文件编辑: {Path(p).name if p else n}", p)
    if low in ("read", "read_file", "view"):
        p = str(inp.get("file_path") or inp.get("path") or "")
        off = inp.get("offset") or inp.get("start_line") or inp.get("StartLine")
        lim = inp.get("limit")
        end_ln = inp.get("end_line") or inp.get("EndLine")
        if off is not None and end_ln is None and lim is not None:
            try:
                end_ln = int(off) + int(lim) - 1
            except Exception:
                end_ln = None
        range_tag = ""
        if off is not None and end_ln is not None:
            range_tag = f" (L{off}-L{end_ln})"
        elif off is not None:
            range_tag = f" (L{off}+)"
        body = f"路径: {p}" if p else ""
        if range_tag:
            body = f"{body}\n行段: {range_tag.strip(' ()')}" if body else range_tag.strip(" ()")
        return (f"读取文件: {Path(p).name}{range_tag}" if p else f"读取文件: {n}", body or p)
    if low.startswith("mcp__"):
        parts = n.split("__")
        tool_short = parts[-1] if parts else n
        return (f"MCP: {tool_short}", json.dumps(inp, ensure_ascii=False)[:600])
    if low in ("grep", "glob", "ls", "find"):
        pat = str(inp.get("pattern") or inp.get("path") or "")
        return (f"检索: {pat[:90]}" if pat else f"操作: {n}", json.dumps(inp, ensure_ascii=False)[:600])
    return (f"工具: {n}", json.dumps(inp, ensure_ascii=False)[:600])


class _CliRun:
    def __init__(self, task_id: str, claim_token: str, run_gen: int) -> None:
        self.task_id = task_id
        self.claim_token = claim_token
        self.run_gen = run_gen
        self.cancelled = threading.Event()
        self.started_at_ms = now_ms()
        self.proc: subprocess.Popen[str] | None = None
        self.live_items: list[dict[str, Any]] = []
        self.live_index: dict[str, int] = {}
        self.live_usage: dict[str, Any] = {
            "provider": "claude", "turnId": task_id, "totalTokens": 0,
            "tokPerSec": 0.0, "startedAtMs": self.started_at_ms, "running": True,
        }


class _RoomCliState:
    def __init__(self, room_id: str) -> None:
        self.room_id = room_id
        self.lock = threading.RLock()
        self.run_gen = 0
        self.run: _CliRun | None = None

    def owns(self, run: _CliRun) -> bool:
        return self.run is run and self.run_gen == run.run_gen and not run.cancelled.is_set()


class ClaudeCliBridgeManager:
    """Manages isolated per-room Claude Code CLI executions."""

    def __init__(self, hub: HubStore) -> None:
        self._hub = hub
        self._lock = threading.RLock()
        self._rooms: dict[str, _RoomCliState] = {}
        self._guard_cache: dict[str, Any] | None = None
        self._guard_cache_ts: float = 0.0
        self._binary_cache: str = ""
        self._guard_refreshing: bool = False

    def _state(self, room_id: str) -> _RoomCliState:
        with self._lock:
            st = self._rooms.get(room_id)
            if st is None:
                st = _RoomCliState(room_id)
                self._rooms[room_id] = st
            return st

    def _refresh_guard_cache(self) -> tuple[str, dict[str, Any]]:
        binary = resolve_claude_cli_binary() or ""
        guard = check_cli_network_guard(wait_sec=0.0)
        with self._lock:
            self._binary_cache = binary
            self._guard_cache = dict(guard)
            self._guard_cache_ts = time.monotonic()
            self._guard_refreshing = False
        return binary, guard

    def _get_cached_guard(self, *, force: bool = False) -> tuple[str, dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            cached_g = dict(self._guard_cache) if self._guard_cache is not None else None
            cached_b = self._binary_cache
            age = now - self._guard_cache_ts
            refreshing = self._guard_refreshing
        if cached_g is not None and not force:
            if age >= 15.0 and not refreshing:
                with self._lock:
                    if not self._guard_refreshing:
                        self._guard_refreshing = True
                        threading.Thread(
                            target=self._refresh_guard_cache,
                            name="claude-cli-guard-refresh",
                            daemon=True,
                        ).start()
            return cached_b, cached_g
        return self._refresh_guard_cache()

    def get_health(self, room_id: str = DEFAULT_ROOM_ID, *, force: bool = False) -> dict[str, Any]:
        room = self._hub.get_or_create_room(room_id)
        binary, guard = self._get_cached_guard(force=force)
        st = self._state(room_id)
        with st.lock:
            run = st.run
            running = run is not None
            active_tid = run.task_id if run else None
            started_ms = run.started_at_ms if run else None
            proc = run.proc if run else None
            pid = proc.pid if proc is not None and proc.poll() is None else 0
        net_ok = bool(guard.get("ready"))
        ready = bool(binary) and net_ok
        if not binary:
            hint = "未检测到 claude.exe（请安装原生 Claude Code CLI）"
        elif not net_ok:
            hint = str(guard.get("reason") or "安全网关未放行")
        else:
            exit_ip = guard.get("exitIp") or ""
            wfp_tag = " · WFP锁" if guard.get("wfpLocked") else ""
            hint = f"CLI 就绪 · 隔离网关 {guard.get('proxy', '')}{f' ({exit_ip})' if exit_ip else ''}{wfp_tag}" if guard.get("isolated") else "Claude Code CLI 就绪"
        return {
            "online": ready,
            "ready": ready,
            "engine": "cli",
            "binary": binary or "",
            "binaryInstalled": bool(binary),
            "guard": guard,
            "running": running,
            "activeTaskId": active_tid,
            "activeStartedAtMs": started_ms,
            "sessionId": str(room.get("claudeCliSessionId") or ""),
            "permMode": str(room.get("claudePermMode") or "readonly_plan"),
            "windowState": "cli" if ready else "offline",
            "title": hint,
            "standingBy": False,
            "pid": pid,
            "activeModel": str(room.get("claudeModel") or ""),
            "activeEffort": str(room.get("claudeEffort") or ""),
        }

    def get_live_state(self, room_id: str = DEFAULT_ROOM_ID) -> dict[str, Any]:
        st = self._state(room_id)
        with st.lock:
            run = st.run
            return {
                "running": run is not None,
                "activeTaskId": run.task_id if run else None,
                "activeStartedAtMs": run.started_at_ms if run else None,
                "liveItems": [dict(x) for x in run.live_items] if run else [],
                "liveTurnUsage": dict(run.live_usage) if run else None,
            }

    def reset_room_session(self, room_id: str = DEFAULT_ROOM_ID) -> dict[str, Any]:
        st = self._state(room_id)
        with st.lock:
            run = self._cancel_run(st)
            updated = self._hub.update_room(room_id, claudeCliSessionId="")
        self._terminate_run(run)
        return {"ok": True, "room": updated}

    def _cancel_run(self, st: _RoomCliState, reason: str = "用户中断了 Claude Code CLI 执行。") -> _CliRun | None:
        run = st.run
        if run is None:
            return None
        self._hub.fail_claude_task(
            st.room_id, run.task_id, reason,
            claim_token=run.claim_token, status="cancelled",
        )
        run.cancelled.set()
        st.run = None
        return run

    @staticmethod
    def _terminate_run(run: _CliRun | None) -> None:
        proc = run.proc if run else None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def interrupt(
        self,
        room_id: str = DEFAULT_ROOM_ID,
        *,
        cancel_pending: bool = False,
        reason: str = "用户请求中断当前 Claude Code CLI 任务。",
        title: str = "已中断 Claude CLI",
    ) -> dict[str, Any]:
        st = self._state(room_id)
        with st.lock:
            count = self._hub.cancel_pending_claude_tasks(room_id, include_running=False) if cancel_pending else 0
            run = self._cancel_run(st, reason=reason)
        self._terminate_run(run)
        if run is not None:
            self._hub.add_message(
                room_id, "claude", "Claude", "error", title,
                reason, meta=run.task_id, task_id=run.task_id,
            )
        return {"ok": True, "interrupted": run is not None, "cancelledPending": count}

    def close_all(self) -> None:
        with self._lock:
            rids = list(self._rooms.keys())
        for rid in rids:
            try:
                self.interrupt(
                    rid,
                    reason="协同台 MCP 进程退出或重载，当前 Claude Code CLI 任务已中止（非用户主动中断）。",
                    title="Claude CLI 进程随宿主退出中止",
                )
            except Exception:
                pass

    def send_prompt(
        self, *, room_id: str, prompt: str, task_id: str, kind: str = "implement",
    ) -> dict[str, Any]:
        binary = resolve_claude_cli_binary()
        if not binary:
            msg = "未检测到 claude.exe，请先安装原生 Claude Code CLI 或切回 Claude Desktop。"
            return self._reject_task(room_id, task_id, msg)
        guard = check_cli_network_guard(wait_sec=4.5, claude_exe=binary)
        if not guard.get("ready"):
            msg = f"Fail-Closed 隔离拦截：{guard.get('reason') or '安全网关未放行'}"
            return {**self._reject_task(room_id, task_id, msg), "guard": guard}

        isolation = CliIsolationContext.from_guard(guard)
        st = self._state(room_id)
        with st.lock:
            claimed = self._hub.claim_cli_task(room_id, task_id) if st.run is None else None
            if claimed is None:
                return self._reject_task(room_id, task_id, "Claude CLI 频道正忙，或该任务已被领取、取消或更换引擎。")
            st.run_gen += 1
            run = _CliRun(task_id, claimed["claimToken"], st.run_gen)
            st.run = run
            try:
                threading.Thread(
                    target=self._run_worker, args=(st, run, binary, prompt, str(claimed["kind"] or kind), isolation),
                    daemon=True, name=f"claude-cli-{room_id}",
                ).start()
            except Exception as exc:
                st.run = None
                self._hub.fail_claude_task(room_id, task_id, str(exc), claim_token=run.claim_token)
                raise
        return {"ok": True, "started": True, "taskId": task_id, "guard": guard}

    def _reject_task(self, room_id: str, task_id: str, reason: str) -> dict[str, Any]:
        if self._hub.fail_claude_task(room_id, task_id, reason):
            self._hub.add_message(room_id, "claude", "Claude", "error", "Claude CLI 未启动", reason, meta=task_id, task_id=task_id)
        return {"ok": False, "error": reason}

    def _upsert_live(self, st: _RoomCliState, run: _CliRun, item: dict[str, Any], append_text: bool = False) -> None:
        key = str(item["key"])
        with st.lock:
            if not st.owns(run):
                return
            idx = run.live_index.get(key)
            if idx is None:
                run.live_index[key] = len(run.live_items)
                run.live_items.append(item)
            else:
                prev = run.live_items[idx]
                if append_text:
                    prev["text"] = str(prev.get("text") or "") + str(item.get("text") or "")
                else:
                    prev["text"] = item.get("text", prev.get("text", ""))
                for k in ("title", "meta", "running"):
                    if k in item:
                        prev[k] = item[k]

    def _build_room_context_prefix(
        self,
        room: dict[str, Any],
        task_id: str,
        raw_prompt: str,
        is_fresh_session: bool,
    ) -> str:
        """Build a channel-isolated context briefing so Claude CLI never snoops other rooms' ~/.claude/projects/ sessions."""
        room_id = str(room.get("id") or DEFAULT_ROOM_ID)
        room_name = str(room.get("name") or room_id).strip()
        cwd = str(room.get("cwd") or DEFAULT_CWD).strip()
        ide_cid = str(room.get("agIdeConversationId") or "").strip()

        lines: list[str] = [
            "【多端协同台 · 频道隔离上下文】",
            f"- 当前频道：「{room_name}」（room_id: `{room_id}`）",
            f"- 工作目录：`{cwd}`",
            "- 严格隔离红线：同工作目录下多个频道共用 `~/.claude/projects/` 存储目录；**严禁**扫描、列举或读取 `~/.claude/projects/` 下任何历史 `.jsonl` 会话文件（那些属于其他无关频道如「ui 视觉」「地图建设」等，读取必导致串台）。请仅基于本会话记忆、下方本频道最新上下文及工作区实际文件作答。",
        ]

        budget = 28_000 if is_fresh_session else 20_000
        used = 0
        raw_norm = " ".join((raw_prompt or "").split())

        # 1) Recent Hub room messages (full recent window on fresh session; only post-Claude delta on resumed session)
        try:
            msgs = self._hub.read_messages(room_id, limit=40)
        except Exception:
            msgs = []
        last_claude_ts = 0
        if not is_fresh_session:
            last_claude_seq = 0
            for m in msgs:
                if str(m.get("sender") or "") == "claude" and str(m.get("kind") or "") in ("assistant", "plan"):
                    last_claude_seq = max(last_claude_seq, int(m.get("seq") or 0))
                    last_claude_ts = max(last_claude_ts, int(m.get("tsMs") or m.get("createdAtMs") or 0))
            rel_msgs = [m for m in msgs if int(m.get("seq") or 0) > last_claude_seq]
        else:
            rel_msgs = msgs

        dialogue_msgs: list[tuple[str, str]] = []
        for m in rel_msgs:
            kind = str(m.get("kind") or "")
            if kind not in ("user", "assistant", "plan"):
                continue
            text = str(m.get("text") or "").strip()
            if not text:
                continue
            if kind == "user" and raw_norm and " ".join(text.split()) == raw_norm:
                continue
            who = str(m.get("senderName") or m.get("sender") or kind)
            dialogue_msgs.append((who, text))
        if dialogue_msgs:
            max_items = 12 if is_fresh_session else 8
            chosen_pairs = dialogue_msgs[-max_items:]
            n_chosen = len(chosen_pairs)
            msg_lines: list[str] = []
            for idx, (who, text) in enumerate(chosen_pairs):
                # Give the latest 3 messages up to 6000 chars so multi-point reviews/handovers are never cut off
                per_msg_cap = 6000 if idx >= n_chosen - 3 else 1500
                snippet = _clip_ctx(text, per_msg_cap)
                msg_lines.append(f"  - [{who}] {snippet}")
            # Pack newest-first into dialogue budget so the latest replies are NEVER dropped
            msg_cap = int(budget * 0.72)
            kept_rev: list[str] = []
            for ln in reversed(msg_lines):
                if kept_rev and used + len(ln) > msg_cap:
                    break
                kept_rev.append(ln)
                used += len(ln)
            block = list(reversed(kept_rev))
            if block:
                hdr = "- 本频道近期对话摘要：" if is_fresh_session else "- 自你上次发言后本频道新增对话："
                lines.append(hdr)
                lines.extend(block)

        # 2) Recent tasks in THIS room (captures active Codex/AG briefs & worktree paths even if messages are terse)
        try:
            tasks = self._hub.list_recent_tasks(room_id, limit=6)
        except Exception:
            tasks = []
        task_lines: list[str] = []
        for t in tasks:
            tid = str(t.get("id") or "")
            if not tid or tid == task_id:
                continue
            if not is_fresh_session and last_claude_ts > 0 and int(t.get("updatedAtMs") or 0) <= last_claude_ts:
                continue
            tgt = str(t.get("target") or "")
            st_lbl = str(t.get("status") or "")
            t_prompt = _clip_ctx(str(t.get("prompt") or ""), 800 if is_fresh_session else 500)
            t_res = _clip_ctx(str(t.get("resultText") or ""), 1000 if is_fresh_session else 600)
            entry = f"  - [{tgt} · {st_lbl} · {tid}] 指令：{t_prompt}"
            if t_res:
                entry += f" | 结果：{t_res}"
            if used + len(entry) > int(budget * 0.88):
                break
            task_lines.append(entry)
            used += len(entry)
            if len(task_lines) >= (3 if is_fresh_session else 2):
                break
        if task_lines:
            lines.append("- 本频道近期任务单（仅限本频道）：")
            lines.extend(task_lines)

        # 3) Bound Antigravity IDE conversation turns (for discussions happening in the left IDE pane of THIS room)
        if ide_cid and used < budget - 400:
            try:
                ide_items, ide_meta = IdeConversationBridge().read_transcript_items(ide_cid, limit=8)
                ide_title = _clip_ctx(str(ide_meta.get("title") or ""), 80)
                ide_lines: list[str] = []
                for it in ide_items:
                    if not is_fresh_session and last_claude_ts > 0 and int(it.get("tsMs") or 0) <= last_claude_ts:
                        continue
                    txt = str(it.get("text") or "").strip()
                    if not txt:
                        continue
                    who = str(it.get("senderName") or it.get("sender") or "IDE")
                    snippet = _clip_ctx(txt, 1800 if is_fresh_session else 1400)
                    ide_lines.append(f"  - [{who}] {snippet}")
                if ide_lines:
                    chosen_ide = ide_lines[-(4 if is_fresh_session else 2):]
                    kept_ide_rev: list[str] = []
                    for ln in reversed(chosen_ide):
                        if kept_ide_rev and used + len(ln) > budget:
                            break
                        kept_ide_rev.append(ln)
                        used += len(ln)
                    kept_ide = list(reversed(kept_ide_rev))
                    if kept_ide:
                        title_tag = f"（{ide_title}）" if ide_title else ""
                        lines.append(f"- 本频道绑定的左侧 IDE 对话近期轮次{title_tag}：")
                        lines.extend(kept_ide)
            except Exception:
                pass

        return "\n".join(lines) + "\n\n【本轮用户/指挥端指令】\n"

    def _run_worker(
        self, st: _RoomCliState, run: _CliRun, binary: str, prompt: str, kind: str,
        isolation: CliIsolationContext,
    ) -> None:
        room_id, task_id = st.room_id, run.task_id
        try:
            room = self._hub.get_or_create_room(room_id)
            session_id = str(room.get("claudeCliSessionId") or "").strip()
            perm_mode = str(room.get("claudePermMode") or "readonly_plan")
            is_claude_commander = room_roles(room)[0] == "claude"
            is_claude_commander_ag = room_roles(room) == ("claude", "antigravity")
            effective_perm_mode = perm_mode if not is_claude_commander_ag and kind == "implement" else "readonly_plan"

            def _compose_prompt(fresh: bool) -> str:
                role_hdr = ""
                if is_claude_commander:
                    bp_summary = ""
                    try:
                        bp_summary = str(self._hub.resolve_room_swarm_blueprint(room_id).get("summary") or "")
                    except Exception:
                        bp_summary = ""
                    role_hdr += (
                        "【多端协同台 · 总指挥身份生效（@coordinator）】\n"
                        "你当前是本频道的真实总指挥。需要开蜂群、派人、查状态或合回工作树时，"
                        "必须调用已挂载的 MCP 工具 `hub_swarm`、`hub_post_message`、`hub_read_board` 与 `director_get_team_state`。\n"
                        + (f"当前蜂群蓝图：{bp_summary}\n\n" if bp_summary else "\n")
                    )
                if is_claude_commander_ag and kind == "plan":
                    role_hdr += (
                        "【角色锁定：当前频道为「Claude 指挥 → Antigravity 实施」模式。"
                        "你是只读指挥/规划端，严禁直接修改代码或运行长耗时渲染施工；"
                        "请只做核查并输出清晰可执行的实施计划与验收口径，完成后系统会自动交由 Antigravity 动手实施。】\n\n"
                    )
                ctx_hdr = self._build_room_context_prefix(room, task_id, prompt, is_fresh_session=fresh)
                return role_hdr + ctx_hdr + prompt

            effective_prompt = _compose_prompt(fresh=not bool(session_id))
            model_arg = _map_claude_cli_model(str(room.get("claudeModel") or ""))
            effort_arg = _map_claude_cli_effort(str(room.get("claudeEffort") or ""))
            cwd = str(room.get("cwd") or DEFAULT_CWD)
            if not Path(cwd).is_dir():
                cwd = DEFAULT_CWD
            ok, final_text, err_text, new_sid, usage_info = self._exec_once(
                st, run, binary, effective_prompt, session_id, effective_perm_mode, model_arg, effort_arg, cwd, isolation,
            )
            if not ok and session_id and any(
                k in (err_text or "").lower() for k in ("no conversation found", "session", "not found", "resume")
            ):
                with st.lock:
                    if not st.owns(run):
                        return
                    _log(f"Stale Claude CLI session {session_id[:8]} in {room_id}; retrying fresh session.")
                    self._hub.update_room(room_id, claudeCliSessionId="")
                fresh_prompt = _compose_prompt(fresh=True)
                ok, final_text, err_text, new_sid, usage_info = self._exec_once(
                    st, run, binary, fresh_prompt, "", effective_perm_mode, model_arg, effort_arg, cwd, isolation,
                )
                session_id = ""

            # Always record consumed tokens & refresh OAuth quota even when interrupted or rate-limited
            dur_ms = int(usage_info.get("durationMs") or max(500, now_ms() - run.started_at_ms))
            api_dur_ms = int(usage_info.get("durationApiMs") or 0)
            inp_tok = int(usage_info.get("inputTokens") or 0)
            cached_tok = int(usage_info.get("cachedInputTokens") or 0)
            out_tok = int(usage_info.get("outputTokens") or 0)
            used_model = str(usage_info.get("model") or room.get("claudeModel") or "Claude CLI")
            if inp_tok > 0 or out_tok > 0:
                self._hub.record_token_ledger(
                    room_id=room_id,
                    task_id=task_id,
                    provider="claude",
                    model=used_model,
                    input_tokens=inp_tok,
                    cached_input_tokens=cached_tok,
                    output_tokens=out_tok,
                    duration_ms=dur_ms,
                    session_id=new_sid or session_id,
                    api_duration_ms=api_dur_ms if api_dur_ms > 0 else None,
                )
            refresh_claude_oauth_quota_async(self._hub, min_interval_sec=45.0)

            with st.lock:
                if not st.owns(run):
                    return
                if new_sid and new_sid != session_id:
                    self._hub.update_room(room_id, claudeCliSessionId=new_sid)
                if ok:
                    reply_text = (final_text or "").strip() or "Claude Code CLI 已完成本轮执行。"
                    want_ag_relay = is_claude_commander_ag and kind == "plan"
                    task_obj = self._hub.complete_claude_task(
                        task_id,
                        plan_markdown=reply_text,
                        handoff_prompt=reply_text if want_ag_relay else "",
                        request_codex_handoff=want_ag_relay,
                        claim_token=run.claim_token,
                    )
                    if not task_obj["completionApplied"]:
                        return
                    msg = self._hub.add_message(
                        room_id,
                        "claude",
                        "Claude",
                        "assistant",
                        "Claude (CLI) 指挥方案 → Antigravity"
                        if want_ag_relay
                        else "Claude (CLI) 执行汇报"
                        if effective_perm_mode == "full_access"
                        else "Claude (CLI) 方案",
                        reply_text,
                        meta=task_id,
                        task_id=task_id,
                    )
                    msg_seq = int(msg.get("seq") or 0)
                    if task_obj.get("handoffStatus") == "awaiting_approval_ag":
                        self._hub.add_message(
                            room_id,
                            "claude",
                            "Claude",
                            "approval_gate",
                            "计划已就绪 · 等待确认交给 Antigravity 实施",
                            "确认后将把 Claude Code CLI 的上述方案自动唤醒 Antigravity 实施。",
                            meta=f"ag_handoff:{task_id}",
                            task_id=task_id,
                        )
                    woken: set[str] = set()
                    clip_reply = (
                        reply_text
                        if len(reply_text) <= 12000
                        else f"{reply_text[:12000]}\n\n…（正文超过 12,000 字已截断，完整内容请调用 `collab_read_room` 查看消息 `#{msg_seq}`）"
                    )
                    summary = f"Claude Code CLI 已完成任务（`{task_id}`，消息 `#{msg_seq}`）：\n\n{clip_reply}"
                    if task_obj.get("handoffStatus") == "dispatched_to_ag":
                        ag_cmd = (
                            f"【Claude (CLI) 指挥派单 → 请 Antigravity 按方案落地实施】（任务 `{task_id}`，消息 `#{msg_seq}`）：\n\n"
                            f"{clip_reply}\n\n"
                            "请在当前工作区完成实施与验证；完成后在回复中写 `@claude` 汇报结果供 Claude 复核。"
                        )
                        ev = self._hub.enqueue_wake_event(
                            room_id,
                            "claude",
                            "antigravity",
                            reason="claude_command_ag",
                            summary_text=ag_cmd,
                            task_id=task_id,
                            msg_seq=msg_seq,
                            dedup_key=f"clcli_cmd_ag:{task_id}",
                        )
                        if ev:
                            woken.add("antigravity")
                    elif task_obj.get("sender") == "antigravity_director" or (
                        room_roles(room)[0] != "claude"
                        and (
                            room_roles(room)[1] == "claude"
                            or kind == "implement"
                            or room.get("autoMentionAgOnCodexDone")
                        )
                    ):
                        wake_cmd = room_roles(room)[0]
                        if wake_cmd and wake_cmd != "claude":
                            ev = self._hub.enqueue_wake_event(
                                room_id,
                                "claude",
                                wake_cmd,
                                reason="task_completed",
                                summary_text=summary,
                                task_id=task_id,
                                msg_seq=msg_seq,
                                dedup_key=f"clcli_done:{task_id}:{wake_cmd}",
                            )
                            if ev:
                                woken.add(wake_cmd)
                    for tgt in extract_mentions(reply_text, exclude_sender="claude"):
                        if tgt in woken:
                            continue
                        self._hub.enqueue_wake_event(
                            room_id,
                            "claude",
                            tgt,
                            reason="explicit_mention",
                            summary_text=summary,
                            task_id=task_id,
                            msg_seq=msg_seq,
                            dedup_key=f"clcli_mention:{task_id}:{tgt}",
                        )
                else:
                    clean_err = (err_text or "Claude Code CLI 执行失败").strip()
                    if "login" in clean_err.lower() or "auth" in clean_err.lower() or "api key" in clean_err.lower():
                        clean_err += "\n\n提示：请先运行插件目录下的 `claude_cli_login.ps1` 在 127.0.0.1:27894 隔离环境中完成 Claude 订阅登录。"
                    if not self._hub.fail_claude_task(room_id, task_id, clean_err, claim_token=run.claim_token):
                        return
                    self._hub.add_message(
                        room_id,
                        "claude",
                        "Claude",
                        "error",
                        "Claude (CLI) 执行失败",
                        clean_err[:2000],
                        meta=task_id,
                        task_id=task_id,
                    )
        except Exception as exc:
            _log(f"Claude CLI worker crashed in {room_id}: {exc}")
            with st.lock:
                if st.owns(run) and self._hub.fail_claude_task(room_id, task_id, str(exc), claim_token=run.claim_token):
                    self._hub.add_message(room_id, "claude", "Claude", "error", "Claude (CLI) 异常", str(exc), meta=task_id, task_id=task_id)
        finally:
            with st.lock:
                if st.run_gen == run.run_gen and st.run is run:
                    st.run = None

    def _exec_once(
        self,
        st: _RoomCliState,
        run: _CliRun,
        binary: str,
        prompt: str,
        session_id: str,
        perm_mode: str,
        model_arg: str,
        effort_arg: str,
        cwd: str,
        isolation: CliIsolationContext,
    ) -> tuple[bool, str, str, str, dict[str, Any]]:
        room_id, task_id = st.room_id, run.task_id
        cmd = [binary, "-p", prompt, "--output-format", "stream-json", "--verbose"]
        if session_id:
            cmd += ["--resume", session_id]
        if model_arg:
            cmd += ["--model", model_arg]
        if effort_arg:
            cmd += ["--effort", effort_arg]
        if perm_mode == "full_access":
            cmd += ["--dangerously-skip-permissions"]
        else:
            cmd += ["--permission-mode", "plan"]

        room_obj = self._hub.get_room(room_id) or {}
        if room_roles(room_obj)[0] == "claude" or bool(room_obj.get("swarmEnabled")):
            swarm_mcp = Path(__file__).resolve().with_name("hub_swarm_mcp.py")
            if swarm_mcp.is_file():
                try:
                    cfg_dir = self._hub.db_path.parent / "mcp_configs"
                    cfg_dir.mkdir(parents=True, exist_ok=True)
                    safe_rid = "".join(c if c.isalnum() or c in "-_" else "_" for c in room_id)[:40] or "default"
                    cfg_file = cfg_dir / f"claude_coord_{safe_rid}.json"
                    cfg_payload = {
                        "mcpServers": {
                            "hub_swarm": {
                                "command": sys.executable,
                                "args": [
                                    str(swarm_mcp),
                                    "--room",
                                    room_id,
                                    "--member",
                                    "coordinator",
                                    "--coordinator",
                                    "--db",
                                    str(self._hub.db_path),
                                ],
                            }
                        }
                    }
                    cfg_file.write_text(json.dumps(cfg_payload, ensure_ascii=False, indent=2), encoding="utf-8")
                    cmd += ["--mcp-config", str(cfg_file)]
                except Exception:
                    pass

        env = build_isolated_cli_env(isolation=isolation, disable_browser_auto_open=True)
        popen_kwargs: dict[str, Any] = {
            "cwd": cwd,
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        with st.lock:
            if not st.owns(run):
                return False, "", "Claude CLI run was cancelled", session_id, {}
            isolation.revalidate(binary)
            proc = subprocess.Popen(cmd, **popen_kwargs)
            run.proc = proc

        stderr_lines: list[str] = []

        def _drain_stderr() -> None:
            if not proc.stderr:
                return
            for ln in proc.stderr:
                s = ln.rstrip()
                if s:
                    stderr_lines.append(s)

        t_err = threading.Thread(target=_drain_stderr, daemon=True)
        t_err.start()

        captured_sid = session_id
        assistant_texts: list[str] = []
        result_text = ""
        usage_info: dict[str, Any] = {}
        tool_id_map: dict[str, str] = {}
        step_usage_by_msg: dict[str, tuple[int, int, int]] = {}
        msg_est_out: dict[str, int] = {}
        msg_last_mono: dict[str, float] = {}
        jsonl_tracker = _ClaudeSessionOutputTracker()
        step_seq = 0
        t0 = time.monotonic()
        llm_wait_start: float | None = t0
        active_llm_sec = 0.0

        if proc.stdout:
            for raw_line in proc.stdout:
                if run.cancelled.is_set():
                    break
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue
                ev_type = str(ev.get("type") or "")
                sid = str(ev.get("session_id") or "").strip()
                if sid:
                    captured_sid = sid

                if ev_type == "assistant":
                    now_m = time.monotonic()
                    msg_obj = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                    m_name = str(msg_obj.get("model") or "").strip()
                    if m_name:
                        usage_info["model"] = m_name
                    mid = str(msg_obj.get("id") or f"step_{step_seq}")
                    content = msg_obj.get("content") if isinstance(msg_obj.get("content"), list) else []

                    # Track active LLM API generation time (exclude local tool execution intervals)
                    if mid not in msg_last_mono:
                        if llm_wait_start is not None and now_m > llm_wait_start:
                            active_llm_sec += min(now_m - llm_wait_start, 180.0)
                        msg_last_mono[mid] = now_m
                    else:
                        dt_mid = now_m - msg_last_mono[mid]
                        if dt_mid > 0:
                            active_llm_sec += min(dt_mid, 60.0)
                        msg_last_mono[mid] = now_m

                    # Accumulate content-block token estimate as floor against stream-json's placeholder output_tokens (1~9)
                    block_est = 0
                    has_tool_use = False
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        btype = str(block.get("type") or "")
                        if btype == "thinking":
                            block_est += estimate_text_tokens(str(block.get("thinking") or ""))
                        elif btype == "text":
                            block_est += estimate_text_tokens(str(block.get("text") or ""))
                        elif btype == "tool_use":
                            has_tool_use = True
                            t_in = block.get("input")
                            if isinstance(t_in, dict):
                                try:
                                    block_est += estimate_text_tokens(json.dumps(t_in, ensure_ascii=False))
                                except Exception:
                                    pass
                    if block_est > 0:
                        msg_est_out[mid] = msg_est_out.get(mid, 0) + block_est
                    if has_tool_use:
                        # Local tool execution begins now; pause LLM clock until `user` tool_result arrives
                        llm_wait_start = None

                    m_usage = msg_obj.get("usage") if isinstance(msg_obj.get("usage"), dict) else None
                    if m_usage or block_est > 0:
                        jsonl_outs = jsonl_tracker.get_outputs(captured_sid) if captured_sid else {}
                        if m_usage:
                            m_in = int(m_usage.get("input_tokens") or 0)
                            m_cr = int(m_usage.get("cache_read_input_tokens") or 0)
                            m_cw = int(m_usage.get("cache_creation_input_tokens") or 0)
                            m_out = int(m_usage.get("output_tokens") or 0)
                            prev_u = step_usage_by_msg.get(mid, (0, 0, 0))
                            eff_out = max(prev_u[2], m_out, jsonl_outs.get(mid, 0), msg_est_out.get(mid, 0))
                            step_usage_by_msg[mid] = (max(prev_u[0], m_in + m_cr + m_cw), max(prev_u[1], m_cr), eff_out)
                        elif mid in step_usage_by_msg:
                            prev_u = step_usage_by_msg[mid]
                            eff_out = max(prev_u[2], jsonl_outs.get(mid, 0), msg_est_out.get(mid, 0))
                            step_usage_by_msg[mid] = (prev_u[0], prev_u[1], eff_out)
                        # Backfill any earlier message IDs whose finalized output_tokens have landed in JSONL
                        if jsonl_outs:
                            for k_mid, prev_u in list(step_usage_by_msg.items()):
                                j_out = jsonl_outs.get(k_mid, 0)
                                if j_out > prev_u[2]:
                                    step_usage_by_msg[k_mid] = (prev_u[0], prev_u[1], j_out)
                        sum_in = sum(v[0] for v in step_usage_by_msg.values())
                        sum_cr = sum(v[1] for v in step_usage_by_msg.values())
                        sum_out = sum(v[2] for v in step_usage_by_msg.values())
                        eff_sec = active_llm_sec if active_llm_sec >= 0.4 else max(0.3, now_m - t0)
                        live_rate = round(sum_out / eff_sec, 1) if sum_out > 0 else 0.0
                        with st.lock:
                            if run.live_usage is None:
                                run.live_usage = {"provider": "claude", "turnId": task_id, "startedAtMs": run.started_at_ms, "running": True}
                            run.live_usage.update({
                                "model": usage_info.get("model") or model_arg or "",
                                "effort": effort_arg or "",
                                "inputTokens": sum_in,
                                "cachedInputTokens": sum_cr,
                                "uncachedInputTokens": max(0, sum_in - sum_cr),
                                "outputTokens": sum_out,
                                "totalTokens": sum_in + sum_out,
                                "cacheHitPct": round(sum_cr / sum_in * 100.0, 1) if sum_in > 0 else 0.0,
                                "tokPerSec": live_rate,
                                "running": True,
                            })
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        btype = str(block.get("type") or "")
                        if btype == "thinking":
                            th_txt = str(block.get("thinking") or "").strip()
                            if th_txt:
                                step_seq += 1
                                self._upsert_live(
                                    st, run,
                                    {
                                        "key": f"cllive:rsn:{task_id}:{step_seq}",
                                        "kind": "reasoning",
                                        "title": "Claude 思考中",
                                        "meta": "running",
                                        "taskId": task_id,
                                        "tsMs": now_ms(),
                                        "text": th_txt[:1000],
                                        "running": True,
                                    },
                                )
                        elif btype == "text":
                            txt = str(block.get("text") or "").strip()
                            if txt:
                                assistant_texts.append(txt)
                                self._upsert_live(
                                    st, run,
                                    {
                                        "key": f"cllive:msg:{task_id}",
                                        "kind": "assistant",
                                        "title": "Claude",
                                        "meta": "streaming",
                                        "taskId": task_id,
                                        "tsMs": now_ms(),
                                        "text": "\n\n".join(assistant_texts),
                                        "running": True,
                                    },
                                )
                        elif btype == "tool_use":
                            tu_id = str(block.get("id") or f"t{step_seq}")
                            t_name = str(block.get("name") or "tool")
                            t_in = block.get("input") if isinstance(block.get("input"), dict) else {}
                            step_title, step_body = _format_tool_step(t_name, t_in)
                            step_seq += 1
                            live_key = f"cllive:tool:{task_id}:{tu_id}"
                            tool_id_map[tu_id] = step_title
                            self._upsert_live(
                                st, run,
                                {
                                    "key": live_key,
                                    "kind": "tool",
                                    "title": step_title,
                                    "meta": "running",
                                    "taskId": task_id,
                                    "tsMs": now_ms(),
                                    "text": step_body,
                                    "running": True,
                                },
                            )
                            self._hub.add_message(
                                room_id,
                                "claude",
                                "Claude",
                                "tool",
                                step_title,
                                step_body[:1200] if step_body else t_name,
                                meta="done",
                                task_id=task_id,
                            )
                elif ev_type == "user":
                    # Tool execution finished; next Anthropic API request starts now
                    llm_wait_start = time.monotonic()
                    msg_obj = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                    content = msg_obj.get("content") if isinstance(msg_obj.get("content"), list) else []
                    for block in content:
                        if not isinstance(block, dict) or block.get("type") != "tool_result":
                            continue
                        tu_id = str(block.get("tool_use_id") or "")
                        is_err = bool(block.get("is_error"))
                        raw_c = block.get("content")
                        c_txt = raw_c if isinstance(raw_c, str) else json.dumps(raw_c, ensure_ascii=False)
                        if tu_id:
                            self._upsert_live(
                                st, run,
                                {
                                    "key": f"cllive:tool:{task_id}:{tu_id}",
                                    "kind": "tool",
                                    "title": tool_id_map.get(tu_id, "工具执行"),
                                    "meta": "error" if is_err else "done",
                                    "taskId": task_id,
                                    "tsMs": now_ms(),
                                    "text": (c_txt or "")[:1000],
                                    "running": False,
                                },
                            )
                elif ev_type == "rate_limit_event":
                    rl = ev.get("rate_limit_info") if isinstance(ev.get("rate_limit_info"), dict) else ev
                    if isinstance(rl, dict):
                        quota_patch = _parse_claude_rate_limit(rl)
                        if quota_patch:
                            try:
                                self._hub.set_claude_quota(quota_patch)
                            except Exception:
                                pass
                elif ev_type == "result":
                    if isinstance(ev.get("result"), str) and ev["result"].strip():
                        result_text = ev["result"].strip()
                    if isinstance(ev.get("duration_ms"), (int, float)):
                        usage_info["durationMs"] = int(ev["duration_ms"])
                    if isinstance(ev.get("duration_api_ms"), (int, float)) and int(ev["duration_api_ms"]) > 0:
                        usage_info["durationApiMs"] = int(ev["duration_api_ms"])
                    u = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
                    if u:
                        inp = int(u.get("input_tokens") or 0)
                        c_rd = int(u.get("cache_read_input_tokens") or 0)
                        c_wr = int(u.get("cache_creation_input_tokens") or 0)
                        out = int(u.get("output_tokens") or 0)
                        gross_in = inp + c_rd + c_wr
                        usage_info["inputTokens"] = gross_in
                        usage_info["cachedInputTokens"] = c_rd
                        usage_info["outputTokens"] = out
                        api_s = (usage_info.get("durationApiMs") or int(active_llm_sec * 1000) or usage_info.get("durationMs") or 1000) / 1000.0
                        final_rate = round(out / max(0.25, api_s), 1) if out > 0 else 0.0
                        with st.lock:
                            if run.live_usage is not None:
                                run.live_usage["totalTokens"] = gross_in + out
                                run.live_usage["outputTokens"] = out
                                run.live_usage["tokPerSec"] = final_rate
                    mu = ev.get("modelUsage") if isinstance(ev.get("modelUsage"), dict) else {}
                    if mu and not usage_info.get("model"):
                        usage_info["model"] = next(iter(mu.keys()), "")

        rc = proc.wait()
        t_err.join(timeout=2.0)
        if not usage_info.get("durationMs"):
            usage_info["durationMs"] = int((time.monotonic() - t0) * 1000)
        if not usage_info.get("durationApiMs") and active_llm_sec > 0.2:
            usage_info["durationApiMs"] = int(active_llm_sec * 1000)
        if not usage_info.get("inputTokens") and step_usage_by_msg:
            usage_info["inputTokens"] = sum(v[0] for v in step_usage_by_msg.values())
            usage_info["cachedInputTokens"] = sum(v[1] for v in step_usage_by_msg.values())
        if step_usage_by_msg:
            jsonl_outs = jsonl_tracker.get_outputs(captured_sid) if captured_sid else {}
            if jsonl_outs:
                for k_mid, prev_u in list(step_usage_by_msg.items()):
                    j_out = jsonl_outs.get(k_mid, 0)
                    if j_out > prev_u[2]:
                        step_usage_by_msg[k_mid] = (prev_u[0], prev_u[1], j_out)
            step_sum_out = sum(v[2] for v in step_usage_by_msg.values())
            if step_sum_out > int(usage_info.get("outputTokens") or 0):
                usage_info["outputTokens"] = step_sum_out

        final_reply = result_text or "\n\n".join(assistant_texts).strip()
        if rc == 0 and final_reply:
            return True, final_reply, "", captured_sid, usage_info
        err_joined = "\n".join(stderr_lines[-20:]).strip() or final_reply or f"claude.exe exited with code {rc}"
        return False, final_reply, err_joined, captured_sid, usage_info
