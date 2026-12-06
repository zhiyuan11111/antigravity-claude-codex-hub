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
    build_isolated_cli_env,
    check_cli_network_guard,
    refresh_claude_oauth_quota_async,
    resolve_claude_cli_binary,
)
from hub_store import DEFAULT_CWD, DEFAULT_ROOM_ID, HubStore, estimate_text_tokens, extract_mentions, now_ms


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
        return (f"读取文件: {Path(p).name if p else n}", p)
    if low in ("grep", "glob", "ls", "find"):
        pat = str(inp.get("pattern") or inp.get("path") or "")
        return (f"检索: {pat[:90]}" if pat else f"操作: {n}", json.dumps(inp, ensure_ascii=False)[:600])
    return (f"工具: {n}", json.dumps(inp, ensure_ascii=False)[:600])


class _RoomCliState:
    def __init__(self, room_id: str) -> None:
        self.room_id = room_id
        self.lock = threading.RLock()
        self.running = False
        self.active_task_id: str | None = None
        self.started_at_ms: int | None = None
        self.proc: subprocess.Popen[str] | None = None
        self.interrupted = False
        self.live_items: list[dict[str, Any]] = []
        self.live_index: dict[str, int] = {}
        self.live_usage: dict[str, Any] | None = None


class ClaudeCliBridgeManager:
    """Manages isolated per-room Claude Code CLI executions."""

    def __init__(self, hub: HubStore) -> None:
        self._hub = hub
        self._lock = threading.RLock()
        self._rooms: dict[str, _RoomCliState] = {}

    def _state(self, room_id: str) -> _RoomCliState:
        with self._lock:
            st = self._rooms.get(room_id)
            if st is None:
                st = _RoomCliState(room_id)
                self._rooms[room_id] = st
            return st

    def get_health(self, room_id: str = DEFAULT_ROOM_ID) -> dict[str, Any]:
        room = self._hub.get_or_create_room(room_id)
        binary = resolve_claude_cli_binary()
        guard = check_cli_network_guard(wait_sec=0.0)
        st = self._state(room_id)
        with st.lock:
            running = st.running
            active_tid = st.active_task_id
            started_ms = st.started_at_ms
            pid = st.proc.pid if (st.proc is not None and st.proc.poll() is None) else 0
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
            return {
                "running": st.running,
                "activeTaskId": st.active_task_id,
                "activeStartedAtMs": st.started_at_ms,
                "liveItems": [dict(x) for x in st.live_items],
                "liveTurnUsage": dict(st.live_usage) if st.live_usage else None,
            }

    def reset_room_session(self, room_id: str = DEFAULT_ROOM_ID) -> dict[str, Any]:
        self.interrupt(room_id)
        updated = self._hub.update_room(room_id, claudeCliSessionId="")
        return {"ok": True, "room": updated}

    def interrupt(self, room_id: str = DEFAULT_ROOM_ID) -> dict[str, Any]:
        st = self._state(room_id)
        proc_to_kill: subprocess.Popen[str] | None = None
        tid_cancelled: str | None = None
        with st.lock:
            st.interrupted = True
            proc_to_kill = st.proc
            tid_cancelled = st.active_task_id
            st.running = False
            st.active_task_id = None
            st.started_at_ms = None
            st.live_items = []
            st.live_index = {}
            st.live_usage = None
        if proc_to_kill is not None and proc_to_kill.poll() is None:
            try:
                proc_to_kill.terminate()
                proc_to_kill.wait(timeout=3)
            except Exception:
                try:
                    proc_to_kill.kill()
                except Exception:
                    pass
        if tid_cancelled:
            self._hub.fail_task(tid_cancelled, "用户中断了 Claude Code CLI 执行。", status="cancelled")
            self._hub.add_message(
                room_id,
                "claude",
                "Claude",
                "error",
                "已中断 Claude CLI",
                "用户请求中断当前 Claude Code CLI 任务。",
                meta=tid_cancelled,
                task_id=tid_cancelled,
            )
        return {"ok": True, "interrupted": bool(proc_to_kill or tid_cancelled)}

    def close_all(self) -> None:
        with self._lock:
            rids = list(self._rooms.keys())
        for rid in rids:
            try:
                self.interrupt(rid)
            except Exception:
                pass

    def send_prompt(
        self,
        *,
        room_id: str,
        prompt: str,
        task_id: str,
        kind: str = "implement",
    ) -> dict[str, Any]:
        binary = resolve_claude_cli_binary()
        if not binary:
            msg = "未检测到 claude.exe，请先安装原生 Claude Code CLI 或在设置中切回「Claude Desktop (App)」。"
            self._hub.fail_task(task_id, msg)
            self._hub.add_message(room_id, "claude", "Claude", "error", "Claude CLI 未安装", msg, meta=task_id, task_id=task_id)
            return {"ok": False, "error": msg}

        guard = check_cli_network_guard(wait_sec=4.5)
        if guard.get("isolated") and not guard.get("ready"):
            msg = f"Fail-Closed 隔离拦截：{guard.get('reason') or '安全网关 127.0.0.1:27894 未放行'}（已拒绝直连启动 claude.exe）。"
            self._hub.fail_task(task_id, msg)
            self._hub.add_message(room_id, "claude", "Claude", "error", "Claude CLI 隔离拦截", msg, meta=task_id, task_id=task_id)
            return {"ok": False, "error": msg, "guard": guard}

        st = self._state(room_id)
        with st.lock:
            if st.running:
                return {"ok": False, "error": "当前频道的 Claude Code CLI 正在执行中，请等待完成或先点击中断。"}
            st.running = True
            st.interrupted = False
            st.active_task_id = task_id
            st.started_at_ms = now_ms()
            st.live_items = []
            st.live_index = {}
            st.live_usage = {"provider": "claude", "turnId": task_id, "totalTokens": 0, "tokPerSec": 0.0, "startedAtMs": st.started_at_ms, "running": True}

        self._hub.mark_task_in_progress(task_id)
        threading.Thread(
            target=self._run_worker,
            args=(room_id, binary, prompt, task_id, kind),
            daemon=True,
            name=f"claude-cli-{room_id}",
        ).start()
        return {"ok": True, "started": True, "taskId": task_id, "guard": guard}

    def _upsert_live(self, st: _RoomCliState, item: dict[str, Any], append_text: bool = False) -> None:
        key = str(item["key"])
        with st.lock:
            idx = st.live_index.get(key)
            if idx is None:
                st.live_index[key] = len(st.live_items)
                st.live_items.append(item)
            else:
                prev = st.live_items[idx]
                if append_text:
                    prev["text"] = str(prev.get("text") or "") + str(item.get("text") or "")
                else:
                    prev["text"] = item.get("text", prev.get("text", ""))
                for k in ("title", "meta", "running"):
                    if k in item:
                        prev[k] = item[k]

    def _run_worker(self, room_id: str, binary: str, prompt: str, task_id: str, kind: str) -> None:
        st = self._state(room_id)
        room = self._hub.get_or_create_room(room_id)
        session_id = str(room.get("claudeCliSessionId") or "").strip()
        perm_mode = str(room.get("claudePermMode") or "readonly_plan")
        is_claude_commander_ag = (
            room.get("defaultTarget") == "claude"
            and str(room.get("pipelineMode") or "") in ("plan_then_ag", "auto_relay_ag")
        )
        effective_perm_mode = "readonly_plan" if (is_claude_commander_ag or kind in ("plan", "review")) else perm_mode
        effective_prompt = prompt
        if is_claude_commander_ag:
            effective_prompt = (
                "【角色锁定：当前频道为「Claude 指挥 → Antigravity 实施」模式。"
                "你是只读指挥/规划端，严禁直接修改代码或运行长耗时渲染施工；"
                "请只做核查并输出清晰可执行的实施计划与验收口径，完成后系统会自动交由 Antigravity 动手实施。】\n\n"
                + prompt
            )
        model_arg = _map_claude_cli_model(str(room.get("claudeModel") or ""))
        effort_arg = _map_claude_cli_effort(str(room.get("claudeEffort") or ""))
        cwd = str(room.get("cwd") or DEFAULT_CWD)
        if not Path(cwd).is_dir():
            cwd = DEFAULT_CWD

        try:
            ok, final_text, err_text, new_sid, usage_info = self._exec_once(
                st, room_id, binary, effective_prompt, task_id, session_id, effective_perm_mode, model_arg, effort_arg, cwd
            )
            # Auto-recover once if a stale --resume session ID failed
            if not ok and session_id and not st.interrupted and any(
                k in (err_text or "").lower() for k in ("no conversation found", "session", "not found", "resume")
            ):
                _log(f"Stale Claude CLI session {session_id[:8]} in {room_id}; retrying fresh session.")
                self._hub.update_room(room_id, claudeCliSessionId="")
                ok, final_text, err_text, new_sid, usage_info = self._exec_once(
                    st, room_id, binary, effective_prompt, task_id, "", effective_perm_mode, model_arg, effort_arg, cwd
                )

            if new_sid and new_sid != session_id:
                self._hub.update_room(room_id, claudeCliSessionId=new_sid)

            # Always record consumed tokens & refresh OAuth quota even when interrupted or rate-limited
            dur_ms = int(usage_info.get("durationMs") or max(500, now_ms() - int(st.started_at_ms or now_ms())))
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
                )
            refresh_claude_oauth_quota_async(self._hub, min_interval_sec=45.0)

            if st.interrupted:
                return

            if ok:
                reply_text = (final_text or "").strip() or "Claude Code CLI 已完成本轮执行。"
                pipeline_mode = str(room.get("pipelineMode") or "")
                want_ag_relay = (
                    room.get("defaultTarget") == "claude"
                    and pipeline_mode in ("plan_then_ag", "auto_relay_ag")
                )
                task_obj = self._hub.complete_claude_task(
                    task_id,
                    plan_markdown=reply_text,
                    handoff_prompt=reply_text if want_ag_relay else "",
                    request_codex_handoff=want_ag_relay,
                )
                msg = self._hub.add_message(
                    room_id,
                    "claude",
                    "Claude",
                    "assistant",
                    "Claude (CLI) 指挥方案 → Antigravity"
                    if want_ag_relay
                    else "Claude (CLI) 执行汇报"
                    if perm_mode == "full_access"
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
                    room.get("defaultTarget") == "antigravity" and (room.get("agExecutor") == "claude" or kind == "implement")
                ):
                    ev = self._hub.enqueue_wake_event(
                        room_id,
                        "claude",
                        "antigravity",
                        reason="task_completed",
                        summary_text=summary,
                        task_id=task_id,
                        msg_seq=msg_seq,
                        dedup_key=f"clcli_done:{task_id}",
                    )
                    if ev:
                        woken.add("antigravity")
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
                self._hub.fail_task(task_id, clean_err)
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
            if not st.interrupted:
                self._hub.fail_task(task_id, str(exc))
                self._hub.add_message(room_id, "claude", "Claude", "error", "Claude (CLI) 异常", str(exc), meta=task_id, task_id=task_id)
        finally:
            with st.lock:
                st.running = False
                st.active_task_id = None
                st.started_at_ms = None
                st.proc = None
                st.live_items = []
                st.live_index = {}
                st.live_usage = None

    def _exec_once(
        self,
        st: _RoomCliState,
        room_id: str,
        binary: str,
        prompt: str,
        task_id: str,
        session_id: str,
        perm_mode: str,
        model_arg: str,
        effort_arg: str,
        cwd: str,
    ) -> tuple[bool, str, str, str, dict[str, Any]]:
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

        env = build_isolated_cli_env(disable_browser_auto_open=True)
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

        proc = subprocess.Popen(cmd, **popen_kwargs)
        with st.lock:
            st.proc = proc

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
        step_seq = 0
        t0 = time.monotonic()

        if proc.stdout:
            for raw_line in proc.stdout:
                if st.interrupted:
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
                    msg_obj = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                    m_name = str(msg_obj.get("model") or "").strip()
                    if m_name:
                        usage_info["model"] = m_name
                    m_usage = msg_obj.get("usage") if isinstance(msg_obj.get("usage"), dict) else None
                    if m_usage:
                        mid = str(msg_obj.get("id") or f"step_{step_seq}")
                        m_in = int(m_usage.get("input_tokens") or 0)
                        m_cr = int(m_usage.get("cache_read_input_tokens") or 0)
                        m_cw = int(m_usage.get("cache_creation_input_tokens") or 0)
                        m_out = int(m_usage.get("output_tokens") or 0)
                        step_usage_by_msg[mid] = (m_in + m_cr + m_cw, m_cr, m_out)
                        sum_in = sum(v[0] for v in step_usage_by_msg.values())
                        sum_cr = sum(v[1] for v in step_usage_by_msg.values())
                        sum_out = sum(v[2] for v in step_usage_by_msg.values())
                        elapsed_s = max(0.2, time.monotonic() - t0)
                        live_rate = round(sum_out / elapsed_s, 1) if sum_out > 0 else 0.0
                        with st.lock:
                            if st.live_usage is None:
                                st.live_usage = {"provider": "claude", "turnId": task_id, "startedAtMs": st.started_at_ms, "running": True}
                            st.live_usage.update({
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
                    content = msg_obj.get("content") if isinstance(msg_obj.get("content"), list) else []
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        btype = str(block.get("type") or "")
                        if btype == "thinking":
                            th_txt = str(block.get("thinking") or "").strip()
                            if th_txt:
                                step_seq += 1
                                self._upsert_live(
                                    st,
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
                                    st,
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
                                st,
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
                                st,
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
                        with st.lock:
                            if st.live_usage is not None:
                                st.live_usage["totalTokens"] = gross_in + out
                    mu = ev.get("modelUsage") if isinstance(ev.get("modelUsage"), dict) else {}
                    if mu and not usage_info.get("model"):
                        usage_info["model"] = next(iter(mu.keys()), "")

        rc = proc.wait()
        t_err.join(timeout=2.0)
        if not usage_info.get("durationMs"):
            usage_info["durationMs"] = int((time.monotonic() - t0) * 1000)

        final_reply = result_text or "\n\n".join(assistant_texts).strip()
        if rc == 0 and final_reply:
            return True, final_reply, "", captured_sid, usage_info
        err_joined = "\n".join(stderr_lines[-20:]).strip() or final_reply or f"claude.exe exited with code {rc}"
        return False, final_reply, err_joined, captured_sid, usage_info
