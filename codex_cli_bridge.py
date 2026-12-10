#!/usr/bin/env python3
"""Background Codex CLI (`codex exec --json`) bridge for the 3-AI Collaboration Hub & Swarm v3.0.

Key guarantees:
1. Multi-instance concurrency keyed by `(room_id, member_name)` so both standard rooms
   and heterogeneous Swarm workers run independent `codex exec` / `codex exec resume`
   subprocesses without blocking each other.
2. Permanent Non-Fast Iron Rule enforcement:
   - Preflight validates `~/.codex/config.toml` contains NO `service_tier = "fast" | "priority"`
     and NO `fast_mode = true` / `ultrafast_mode = true`.
   - Every CLI invocation explicitly passes `--disable fast_mode --disable ultrafast_mode`.
3. Native `--json` streaming (reasoning, commands, file changes, MCP tool calls, final text,
   token usage & TPS), `-i <image>` multimodal attachments, `-C <cwd>` worktree support,
   and optional per-process `hub_swarm` MCP injection without mutating user config.toml.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable

try:
    import tomllib  # Python 3.11+
except Exception:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]

from hub_store import DEFAULT_CWD, DEFAULT_ROOM_ID, HubStore, extract_mentions, now_ms, room_roles


_FORBIDDEN_TIERS = {"fast", "priority"}
_QUOTA_ERR_RE = re.compile(
    r"(quota|rate[ _-]?limit|usage[ _-]?limit|429|insufficient_quota|capacity|out of credits|limit reached)",
    re.IGNORECASE,
)


def _log(msg: str) -> None:
    sys.stderr.write(f"[codex-cli-bridge] {msg}\n")
    sys.stderr.flush()


def resolve_codex_cli_binary() -> str:
    """Locate the Codex CLI binary safely on Windows/POSIX."""
    env_bin = os.environ.get("CODEX_CLI_PATH", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    for name in ("codex.cmd", "codex.exe", "codex"):
        found = shutil.which(name)
        if found:
            return found
    npm_cmd = Path.home() / "AppData" / "Roaming" / "npm" / "codex.cmd"
    if npm_cmd.is_file():
        return str(npm_cmd)
    return ""


def assert_codex_non_fast_config(codex_home: Path | None = None) -> None:
    """Hard preflight guard: refuse to launch Codex CLI if config.toml enables fast/priority tier."""
    home = codex_home or Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    cfg_path = home / "config.toml"
    if not cfg_path.is_file():
        return
    try:
        raw = cfg_path.read_text(encoding="utf-8-sig")
    except OSError:
        return

    if tomllib is not None:
        try:
            data = tomllib.loads(raw)
        except Exception:
            data = {}
        if isinstance(data, dict):
            tier = str(data.get("service_tier") or "").strip().lower()
            if tier in _FORBIDDEN_TIERS:
                raise RuntimeError(
                    f"安全拦截：{cfg_path} 中存在禁止的 service_tier = {tier!r}（严禁开启 Fast/Priority 模式），已拒绝启动 Codex CLI。"
                )
            feats = data.get("features") if isinstance(data.get("features"), dict) else {}
            if feats.get("fast_mode") is True or feats.get("ultrafast_mode") is True:
                raise RuntimeError(
                    f"安全拦截：{cfg_path} 的 [features] 中开启了 fast_mode / ultrafast_mode，已拒绝启动 Codex CLI。"
                )
            return

    # Fallback regex check if tomllib unavailable
    for line in raw.splitlines():
        clean = line.split("#", 1)[0].strip()
        m_tier = re.match(r'^service_tier\s*=\s*["\']?([A-Za-z0-9_-]+)["\']?$', clean, re.IGNORECASE)
        if m_tier and m_tier.group(1).lower() in _FORBIDDEN_TIERS:
            raise RuntimeError(
                f"安全拦截：{cfg_path} 中存在禁止的 service_tier = {m_tier.group(1)!r}，已拒绝启动 Codex CLI。"
            )
        if re.match(r"^(?:ultra)?fast_mode\s*=\s*true$", clean, re.IGNORECASE):
            raise RuntimeError(
                f"安全拦截：{cfg_path} 中开启了 fast_mode / ultrafast_mode，已拒绝启动 Codex CLI。"
            )


def _toml_quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


class _CliRun:
    def __init__(self, task_id: str, member_name: str, started_ms: int) -> None:
        self.task_id = task_id
        self.member_name = member_name
        self.started_ms = started_ms
        self.started_mono = time.monotonic()
        self.proc: subprocess.Popen[str] | None = None
        self.interrupted = False
        self.live_items: list[dict[str, Any]] = []
        self.live_index: dict[str, int] = {}
        self.session_id: str = ""
        self.model: str = ""


class _MemberState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.run: _CliRun | None = None

    def owns(self, run: _CliRun) -> bool:
        return self.run is run


class CodexCliBridge:
    """Multi-instance `codex exec --json` process manager."""

    def __init__(self, hub: HubStore, codex_home: Path | None = None) -> None:
        self._hub = hub
        self._codex_home = codex_home or Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
        self._states_lock = threading.Lock()
        self._states: dict[tuple[str, str], _MemberState] = {}

    def _get_state(self, room_id: str, member_name: str = "codex") -> _MemberState:
        key = (room_id or DEFAULT_ROOM_ID, (member_name or "codex").strip().lower())
        with self._states_lock:
            st = self._states.get(key)
            if st is None:
                st = _MemberState()
                self._states[key] = st
            return st

    def is_running(self, room_id: str, member_name: str = "codex") -> bool:
        st = self._get_state(room_id, member_name)
        with st.lock:
            return st.run is not None

    def get_health(self, room_id: str = DEFAULT_ROOM_ID, member_name: str = "codex") -> dict[str, Any]:
        room = self._hub.get_or_create_room(room_id)
        binary = resolve_codex_cli_binary()
        st = self._get_state(room_id, member_name)
        with st.lock:
            run = st.run
            running = run is not None
            active_task = run.task_id if run else None
            started_ms = run.started_ms if run else None
            live_sid = run.session_id if run else ""
        return {
            "ready": bool(binary),
            "connected": bool(binary),
            "binaryInstalled": bool(binary),
            "binaryPath": binary,
            "engine": "cli",
            "running": running,
            "activeTurns": 1 if running else 0,
            "activeTaskId": active_task,
            "activeStartedAtMs": started_ms,
            "sessionId": live_sid or str(room.get("codexCliSessionId") or ""),
            "model": str(room.get("codexModel") or ""),
            "effort": str(room.get("codexEffort") or ""),
        }

    def get_live_items(self, room_id: str, member_name: str = "codex") -> list[dict[str, Any]]:
        st = self._get_state(room_id, member_name)
        with st.lock:
            if st.run is None:
                return []
            return [dict(it) for it in st.run.live_items]

    def get_all_live_items(self, room_id: str) -> list[dict[str, Any]]:
        rid = room_id or DEFAULT_ROOM_ID
        with self._states_lock:
            targets = [st for (r, _), st in self._states.items() if r == rid]
        out: list[dict[str, Any]] = []
        for st in targets:
            with st.lock:
                if st.run is not None:
                    out.extend(dict(it) for it in st.run.live_items)
        return out

    def interrupt(self, room_id: str, member_name: str = "codex") -> bool:
        st = self._get_state(room_id, member_name)
        with st.lock:
            run = st.run
            if run is None:
                return False
            run.interrupted = True
            proc = run.proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=2.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        return True

    def reset_session(self, room_id: str, member_name: str = "codex") -> None:
        self.interrupt(room_id, member_name)
        if (member_name or "codex").strip().lower() == "codex":
            self._hub.update_room(room_id, codexCliSessionId="")

    def _upsert_live(self, st: _MemberState, run: _CliRun, item: dict[str, Any], append_text: bool = False) -> None:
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

    def build_exec_command(
        self,
        *,
        binary: str,
        session_id: str = "",
        fork_from_session: str = "",
        cwd: str = "",
        model: str = "",
        effort: str = "",
        sandbox: str = "",
        approval: str = "",
        kind: str = "implement",
        images: list[str] | None = None,
        mcp_server_cmd: list[str] | None = None,
        mcp_server_name: str = "hub_swarm",
    ) -> list[str]:
        """Build a strictly non-Fast `codex exec` / `resume` / `fork` CLI argument list."""
        assert_codex_non_fast_config(self._codex_home)
        if not binary:
            raise FileNotFoundError("未找到 `codex` CLI 可执行文件，请先确认已安装 Codex CLI。")

        eff_sandbox = (sandbox or "").strip().lower()
        eff_approval = (approval or "").strip().lower()
        if kind in ("plan", "review"):
            eff_sandbox = "read-only"
            eff_approval = "never"

        cmd: list[str] = [binary, "exec"]
        is_subcmd = False
        if fork_from_session:
            cmd.append("fork")
            is_subcmd = True
        elif session_id:
            cmd.append("resume")
            is_subcmd = True

        # Non-Fast Iron Rule: ALWAYS disable fast_mode & ultrafast_mode explicitly
        cmd.extend(["--disable", "fast_mode", "--disable", "ultrafast_mode"])
        cmd.append("--json")
        cmd.append("--skip-git-repo-check")

        if model:
            cmd.extend(["-m", model.strip()])
        if effort and effort.strip():
            cmd.extend(["-c", f"model_reasoning_effort={_toml_quote(effort.strip())}"])
        if eff_approval == "never" and eff_sandbox == "danger-full-access":
            cmd.append("--dangerously-bypass-approvals-and-sandbox")
        elif not is_subcmd:
            if eff_sandbox in ("read-only", "workspace-write", "danger-full-access"):
                cmd.extend(["-s", eff_sandbox])
            if cwd:
                cmd.extend(["-C", cwd])
        else:
            if eff_sandbox in ("read-only", "workspace-write", "danger-full-access"):
                cmd.extend(["-c", f"sandbox_mode={_toml_quote(eff_sandbox)}"])
            if eff_approval in ("never", "on-request", "untrusted", "on-failure"):
                cmd.extend(["-c", f"approval_policy={_toml_quote(eff_approval)}"])

        if mcp_server_cmd:
            cmd.extend(["-c", f"mcp_servers.{mcp_server_name}.command={_toml_quote(mcp_server_cmd[0])}"])
            args_toml = "[" + ", ".join(_toml_quote(a) for a in mcp_server_cmd[1:]) + "]"
            cmd.extend(["-c", f"mcp_servers.{mcp_server_name}.args={args_toml}"])
            cmd.extend(["-c", f"mcp_servers.{mcp_server_name}.enabled=true"])
            cmd.extend(["-c", f"mcp_servers.{mcp_server_name}.startup_timeout_sec=30"])

        for img in (images or [])[:8]:
            if img and Path(img).is_file():
                cmd.extend(["-i", str(img)])

        if fork_from_session:
            cmd.append(fork_from_session.strip())
        elif session_id:
            cmd.append(session_id.strip())
        # Read prompt from stdin (`-`) so arbitrary multiline / Chinese text never hits Windows arg limits
        cmd.append("-")
        return cmd

    def send_prompt(
        self,
        *,
        room_id: str,
        prompt: str,
        task_id: str = "",
        kind: str = "implement",
        member_name: str = "codex",
        session_id: str | None = None,
        fork_from_session: str = "",
        cwd: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        sandbox: str | None = None,
        approval: str | None = None,
        images: list[str] | None = None,
        mcp_server_cmd: list[str] | None = None,
        swarm_mode: bool = False,
        on_complete: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        room = self._hub.get_or_create_room(room_id)
        binary = resolve_codex_cli_binary()
        if not binary:
            err = "未找到 `codex` CLI 可执行文件，请检查 PATH 或设置 CODEX_CLI_PATH。"
            if task_id:
                self._hub.fail_task(task_id, err)
            return {"ok": False, "error": err}

        try:
            assert_codex_non_fast_config(self._codex_home)
        except RuntimeError as exc:
            err = str(exc)
            if task_id:
                self._hub.fail_task(task_id, err)
            return {"ok": False, "error": err}

        eff_member = (member_name or "codex").strip().lower()
        is_default_codex = (eff_member == "codex") and not swarm_mode
        eff_cwd = (cwd or room.get("cwd") or DEFAULT_CWD).strip()
        eff_model = (model if model is not None else str(room.get("codexModel") or "")).strip()
        eff_effort = (effort if effort is not None else str(room.get("codexEffort") or "")).strip()
        eff_sandbox = (sandbox if sandbox is not None else str(room.get("codexSandbox") or "")).strip()
        eff_approval = (approval if approval is not None else str(room.get("codexApprovalPolicy") or "")).strip()
        eff_sid = (
            session_id
            if session_id is not None
            else (str(room.get("codexCliSessionId") or "").strip() if is_default_codex else "")
        )

        st = self._get_state(room_id, eff_member)
        with st.lock:
            if st.run is not None:
                return {"ok": False, "error": f"Codex CLI ({eff_member}) 正在执行上一轮任务，请等待完成或先中断。"}
            run = _CliRun(task_id=task_id or f"cxcli_{now_ms()}", member_name=eff_member, started_ms=now_ms())
            run.session_id = eff_sid
            run.model = eff_model
            st.run = run

        if task_id:
            try:
                self._hub.mark_task_in_progress(task_id)
            except Exception:
                pass

        eff_prompt = prompt
        if not swarm_mode and kind in ("plan", "review"):
            prefix = (
                "请在只读权限下审阅并提供复核结论，保持工作区原样。\n\n"
                if kind == "review"
                else "请在只读权限下给出可执行方案及验收方法，保持工作区原样。\n\n"
            )
            eff_prompt = prefix + prompt

        try:
            cmd = self.build_exec_command(
                binary=binary,
                session_id="" if fork_from_session else eff_sid,
                fork_from_session=fork_from_session,
                cwd=eff_cwd,
                model=eff_model,
                effort=eff_effort,
                sandbox=eff_sandbox,
                approval=eff_approval,
                kind=kind,
                images=images,
                mcp_server_cmd=mcp_server_cmd,
            )
        except Exception as exc:
            with st.lock:
                if st.owns(run):
                    st.run = None
            err = str(exc)
            if task_id:
                self._hub.fail_task(task_id, err)
            return {"ok": False, "error": err}

        t = threading.Thread(
            target=self._run_worker,
            args=(st, run, room_id, eff_cwd, cmd, eff_prompt, kind, is_default_codex, swarm_mode, on_complete),
            daemon=True,
            name=f"codex-cli-{room_id}-{eff_member}",
        )
        t.start()
        return {"ok": True, "started": True, "taskId": run.task_id, "member": eff_member, "engine": "cli"}

    def _run_worker(
        self,
        st: _MemberState,
        run: _CliRun,
        room_id: str,
        cwd: str,
        cmd: list[str],
        prompt: str,
        kind: str,
        is_default_codex: bool,
        swarm_mode: bool,
        on_complete: Callable[[dict[str, Any]], None] | None,
    ) -> None:
        sender_name = "Codex" if run.member_name == "codex" else f"Codex ({run.member_name})"
        final_parts: list[str] = []
        stderr_lines: list[str] = []
        error_text = ""
        turn_completed = False
        turn_failed = False
        exit_code: int | None = None
        usage_totals = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}
        discovered_sid = run.session_id
        discovered_model = run.model or "codex-cli"

        try:
            kwargs: dict[str, Any] = {
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "cwd": cwd if cwd and Path(cwd).is_dir() else DEFAULT_CWD,
                "bufsize": 1,
            }
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            with st.lock:
                if not st.owns(run):
                    return
                if run.interrupted:
                    raise InterruptedError("Codex CLI worker interrupted before launch")
                proc = subprocess.Popen(cmd, **kwargs)
                run.proc = proc

            def _drain_stderr() -> None:
                assert proc.stderr is not None
                for ln in proc.stderr:
                    s = ln.strip()
                    if s:
                        stderr_lines.append(s)

            err_thread = threading.Thread(target=_drain_stderr, daemon=True)
            err_thread.start()

            assert proc.stdin is not None
            try:
                proc.stdin.write(prompt)
                proc.stdin.close()
            except Exception:
                pass

            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue
                etype = str(ev.get("type") or "")

                if etype == "thread.started":
                    tid = str(ev.get("thread_id") or "").strip()
                    if tid:
                        discovered_sid = tid
                        with st.lock:
                            run.session_id = tid
                        if is_default_codex:
                            try:
                                self._hub.update_room(room_id, codexCliSessionId=tid)
                            except Exception:
                                pass

                elif etype in ("item.started", "item.updated", "item.completed"):
                    item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
                    iid = str(item.get("id") or f"it_{len(run.live_items)}")
                    itype = str(item.get("type") or "")
                    done = etype == "item.completed"

                    if itype == "agent_message":
                        txt = str(item.get("text") or "")
                        if txt:
                            if done:
                                final_parts.append(txt)
                            self._upsert_live(
                                st,
                                run,
                                {
                                    "key": f"cxcli:{run.task_id}:msg:{iid}",
                                    "kind": "assistant",
                                    "sender": "codex",
                                    "senderName": sender_name,
                                    "title": sender_name,
                                    "meta": run.task_id,
                                    "taskId": run.task_id,
                                    "memberName": run.member_name,
                                    "text": txt,
                                    "tsMs": now_ms(),
                                    "running": not done,
                                },
                            )
                    elif itype == "reasoning":
                        rtxt = str(item.get("text") or "")
                        if rtxt:
                            self._upsert_live(
                                st,
                                run,
                                {
                                    "key": f"cxcli:{run.task_id}:rsn:{iid}",
                                    "kind": "reasoning",
                                    "sender": "codex",
                                    "senderName": sender_name,
                                    "title": "思考过程",
                                    "meta": run.task_id,
                                    "taskId": run.task_id,
                                    "memberName": run.member_name,
                                    "text": rtxt,
                                    "tsMs": now_ms(),
                                    "running": not done,
                                },
                            )
                    elif itype == "command_execution":
                        cmd_str = str(item.get("command") or "")
                        out_str = str(item.get("aggregated_output") or "")
                        exit_code = item.get("exit_code")
                        meta = f"exit={exit_code}" if exit_code is not None else ("done" if done else "running")
                        self._upsert_live(
                            st,
                            run,
                            {
                                "key": f"cxcli:{run.task_id}:cmd:{iid}",
                                "kind": "tool",
                                "sender": "codex",
                                "senderName": sender_name,
                                "title": f"命令: {' '.join(cmd_str.split())[:120]}" if cmd_str else "终端命令",
                                "meta": meta,
                                "taskId": run.task_id,
                                "memberName": run.member_name,
                                "text": out_str[:4000],
                                "tsMs": now_ms(),
                                "running": not done,
                            },
                        )
                    elif itype == "file_change":
                        changes = item.get("changes") if isinstance(item.get("changes"), list) else []
                        lines = [
                            f"{c.get('kind', 'edit')}: {c.get('path', '')}"
                            for c in changes
                            if isinstance(c, dict)
                        ]
                        self._upsert_live(
                            st,
                            run,
                            {
                                "key": f"cxcli:{run.task_id}:fc:{iid}",
                                "kind": "tool",
                                "sender": "codex",
                                "senderName": sender_name,
                                "title": f"文件变更 ({len(lines)})",
                                "meta": str(item.get("status") or ("done" if done else "running")),
                                "taskId": run.task_id,
                                "memberName": run.member_name,
                                "text": "\n".join(lines)[:4000],
                                "tsMs": now_ms(),
                                "running": not done,
                            },
                        )
                    elif itype == "mcp_tool_call":
                        srv = str(item.get("server") or "")
                        tname = str(item.get("tool") or "")
                        self._upsert_live(
                            st,
                            run,
                            {
                                "key": f"cxcli:{run.task_id}:mcp:{iid}",
                                "kind": "tool",
                                "sender": "codex",
                                "senderName": sender_name,
                                "title": f"MCP: {srv}.{tname}".strip("."),
                                "meta": str(item.get("status") or ("done" if done else "running")),
                                "taskId": run.task_id,
                                "memberName": run.member_name,
                                "text": json.dumps(item.get("arguments") or {}, ensure_ascii=False)[:2000],
                                "tsMs": now_ms(),
                                "running": not done,
                            },
                        )

                elif etype == "turn.completed":
                    turn_completed = True
                    turn_failed = False
                    # A completed turn supersedes any preceding transient retry/reconnect error events.
                    error_text = ""
                    u = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
                    if u:
                        usage_totals["input_tokens"] += int(u.get("input_tokens") or 0)
                        usage_totals["cached_input_tokens"] += int(u.get("cached_input_tokens") or 0)
                        usage_totals["output_tokens"] += int(u.get("output_tokens") or 0)

                elif etype in ("turn.failed", "error"):
                    if etype == "turn.failed":
                        turn_failed = True
                    err_obj = ev.get("error")
                    if isinstance(err_obj, dict):
                        error_text = str(err_obj.get("message") or err_obj)
                    else:
                        error_text = str(ev.get("message") or err_obj or "Codex CLI turn failed")

            rc = proc.wait()
            exit_code = rc
            err_thread.join(timeout=1.5)
            if rc != 0 and not error_text and not run.interrupted:
                error_text = "\n".join(stderr_lines[-8:]) or f"codex exec exited with code {rc}"
        except Exception as exc:
            error_text = str(exc)
        finally:
            dur_ms = max(1, int((time.monotonic() - run.started_mono) * 1000))
            with st.lock:
                if st.owns(run):
                    st.run = None

        final_text = "\n\n".join(p.strip() for p in final_parts if p and p.strip()).strip()
        is_ok = (
            (not run.interrupted)
            and (not turn_failed)
            and (exit_code is None or exit_code == 0)
            and (turn_completed or not error_text or bool(final_text))
        )
        effective_error = "" if is_ok else error_text
        is_quota_err = bool(effective_error and _QUOTA_ERR_RE.search(effective_error))

        # Record token ledger for non-empty usage
        tot_tok = usage_totals["input_tokens"] + usage_totals["output_tokens"]
        if tot_tok > 0:
            tps = round(usage_totals["output_tokens"] / max(0.5, dur_ms / 1000.0), 1)
            try:
                self._hub.add_token_usage(
                    room_id=room_id,
                    task_id=run.task_id,
                    provider="codex",
                    model=discovered_model,
                    input_tokens=usage_totals["input_tokens"],
                    cached_input_tokens=usage_totals["cached_input_tokens"],
                    output_tokens=usage_totals["output_tokens"],
                    total_tokens=tot_tok,
                    duration_ms=dur_ms,
                    tok_per_sec=tps,
                    session_id=discovered_sid,
                )
            except Exception:
                pass

        if not swarm_mode:
            if run.interrupted:
                if run.task_id:
                    try:
                        self._hub.fail_task(run.task_id, "已手动中断 Codex CLI")
                    except Exception:
                        pass
                self._hub.add_message(
                    room_id, "codex", sender_name, "error", "Codex CLI 已中断", "任务已被用户中断。",
                    meta=run.task_id, task_id=run.task_id,
                )
            elif effective_error and not final_text:
                if run.task_id:
                    try:
                        self._hub.fail_task(run.task_id, effective_error)
                    except Exception:
                        pass
                self._hub.add_message(
                    room_id, "codex", sender_name, "error",
                    "Codex CLI 额度不足" if is_quota_err else "Codex CLI 执行失败",
                    effective_error, meta=run.task_id, task_id=run.task_id,
                )
            else:
                out_body = final_text or "(Codex CLI 已完成，无文本输出)"
                if run.task_id:
                    try:
                        self._hub.complete_task(run.task_id, out_body)
                    except Exception:
                        pass
                posted = self._hub.add_message(
                    room_id, "codex", sender_name, "assistant", sender_name, out_body,
                    meta=run.task_id, task_id=run.task_id,
                )
                # Respect room mention/auto-wake policy just like app-server Codex
                try:
                    room_now = self._hub.get_or_create_room(room_id)
                    commander, _ = room_roles(room_now)
                    mentions = extract_mentions(out_body, exclude_sender="codex")
                    should_wake_ag = ("antigravity" in mentions) or (
                        commander == "antigravity" and bool(room_now.get("autoMentionAgOnCodexDone"))
                    )
                    if should_wake_ag:
                        self._hub.enqueue_wake_event(
                            room_id=room_id,
                            source_agent="codex",
                            target_agent="antigravity",
                            reason="codex_cli_completed",
                            dedup_key=f"cxcli:{run.task_id}",
                            task_id=run.task_id,
                            summary_text=out_body[:3600],
                            msg_seq=int(posted["seq"]),
                        )
                except Exception as exc:
                    _log(f"post-complete wake error: {exc}")

        if on_complete is not None:
            try:
                on_complete(
                    {
                        "ok": is_ok,
                        "interrupted": run.interrupted,
                        "isQuotaError": is_quota_err,
                        "error": effective_error,
                        "text": final_text,
                        "sessionId": discovered_sid,
                        "taskId": run.task_id,
                        "memberName": run.member_name,
                        "durationMs": dur_ms,
                    }
                )
            except Exception as exc:
                _log(f"on_complete callback error: {exc}")
