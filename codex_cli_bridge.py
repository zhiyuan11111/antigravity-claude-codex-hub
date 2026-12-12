#!/usr/bin/env python3
"""Background Codex CLI (`codex exec --json`) bridge for the 3-AI Collaboration Hub & Swarm v3.0.

Key guarantees:
1. Multi-instance concurrency keyed by `(room_id, member_name)` so both standard rooms
   and heterogeneous Swarm workers run independent `codex exec` / `codex exec resume`
   subprocesses without blocking each other.
2. Speed follows the user's explicit room tier, or the existing CLI default when unset.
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
import uuid
from typing import Any, Callable
from token_telemetry import TokenTelemetryCollector

try:
    import tomllib  # Python 3.11+
except Exception:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]

from hub_store import (
    DEFAULT_CWD, DEFAULT_ROOM_ID, VALID_CODEX_SERVICE_TIERS, HubStore,
    extract_mentions, now_ms, plan_handoff_status, room_roles,
)


_QUOTA_ERR_RE = re.compile(
    r"(quota|rate[ _-]?limit|usage[ _-]?limit|429|insufficient_quota|capacity|out of credits|limit reached)",
    re.IGNORECASE,
)


def _log(msg: str) -> None:
    sys.stderr.write(f"[codex-cli-bridge] {msg}\n")
    sys.stderr.flush()


_CODEX_BIN_CACHE_LOCK = threading.Lock()
_CODEX_BIN_CACHE: tuple[float, str] = (0.0, "")
_CODEX_VER_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:[-.+](\d+))?")


def _discover_windows_codex_desktop_binaries() -> list[str]:
    """Locate bundled codex.exe inside installed Windows Store Codex Desktop (0ms via winreg)."""
    if os.name != "nt":
        return []
    found: list[str] = []
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages",
        ) as key:
            idx = 0
            while True:
                try:
                    sub_name = winreg.EnumKey(key, idx)
                    idx += 1
                except OSError:
                    break
                if not sub_name.startswith("OpenAI.Codex_"):
                    continue
                try:
                    with winreg.OpenKey(key, sub_name) as sk:
                        pkg_root, _ = winreg.QueryValueEx(sk, "PackageRootFolder")
                    exe = Path(str(pkg_root)) / "app" / "resources" / "codex.exe"
                    if exe.is_file():
                        found.append(str(exe))
                except Exception:
                    continue
    except Exception:
        pass
    return found


def _probe_codex_version_tuple(bin_path: str) -> tuple[int, ...]:
    try:
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": 2.5,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run([bin_path, "--version"], **kwargs)
        out = (res.stdout or res.stderr or "").strip()
        m = _CODEX_VER_RE.search(out)
        if m:
            return tuple(int(x or 0) for x in m.groups())
    except Exception:
        pass
    return (0, 0, 0, 0)


def resolve_codex_cli_binary(*, force_refresh: bool = False) -> str:
    """Locate the newest Codex CLI binary (auto-comparing Codex Desktop AppX vs PATH/npm)."""
    env_bin = os.environ.get("CODEX_CLI_PATH", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin

    now = time.monotonic()
    with _CODEX_BIN_CACHE_LOCK:
        if not force_refresh and _CODEX_BIN_CACHE[1] and (now - _CODEX_BIN_CACHE[0]) < 300.0:
            if Path(_CODEX_BIN_CACHE[1]).is_file():
                return _CODEX_BIN_CACHE[1]

    candidates: list[str] = []
    seen_norm: set[str] = set()

    def _add(p: str | Path | None) -> None:
        if not p:
            return
        ps = str(p).strip()
        if not ps:
            return
        try:
            po = Path(ps)
            if not po.is_file():
                return
            norm = os.path.normcase(str(po.resolve()))
        except Exception:
            norm = os.path.normcase(ps)
        if norm not in seen_norm:
            seen_norm.add(norm)
            candidates.append(ps)

    for app_exe in _discover_windows_codex_desktop_binaries():
        _add(app_exe)
    for name in ("codex.exe", "codex.cmd", "codex"):
        _add(shutil.which(name))
    _add(Path.home() / "AppData" / "Roaming" / "npm" / "codex.cmd")

    if not candidates:
        return ""
    if len(candidates) == 1:
        chosen = candidates[0]
    else:
        best = candidates[0]
        best_ver = _probe_codex_version_tuple(best)
        for cand in candidates[1:]:
            ver = _probe_codex_version_tuple(cand)
            if ver > best_ver:
                best = cand
                best_ver = ver
        chosen = best

    with _CODEX_BIN_CACHE_LOCK:
        globals()["_CODEX_BIN_CACHE"] = (time.monotonic(), chosen)
    return chosen


def codex_config_defaults(codex_home: Path) -> dict[str, str]:
    keys = {"model": "model", "effort": "model_reasoning_effort", "serviceTier": "service_tier",
            "approvalPolicy": "approval_policy", "sandbox": "sandbox_mode"}
    data: dict[str, Any] = {}
    config = codex_home / "config.toml"
    if tomllib is not None and config.is_file():
        try:
            with config.open("rb") as fh:
                data = tomllib.load(fh)
        except (OSError, ValueError) as exc:
            _log(f"Failed to read config defaults: {exc}")
    return {field: str(data.get(key) or "").strip() for field, key in keys.items()}


def codex_coordinator_prompt(hub: HubStore, room_id: str, prompt: str) -> str:
    try:
        summary = str(hub.resolve_room_swarm_blueprint(room_id).get("summary") or "")
    except Exception:
        summary = ""
    return (
        "【多端协同台 · 总指挥身份生效（@coordinator）】\n"
        f"当前频道为 {room_id}，每次调用蜂群工具必须显式传入 roomId={json.dumps(room_id, ensure_ascii=False)}。\n"
        "用户要求开蜂群、并行拆单、派人、查蜂群状态或合回工作树时，必须使用已挂载的 "
        "`hub_swarm`、`hub_post_message`、`hub_read_board` 与 `director_get_team_state`，不得以本地模拟代替。"
        "合入只走 hub_swarm，勿用 hub_swarm_manage 弹窗。使用 action='merge_preview' 和 expectedMembers 有序名单只读预览。"
        "用户要求合入时，用相同名单和 previewId 调 action='request_merge' 一次，交给频道顶部「待批」。"
        "只汇报申请结果，不要重复询问、模拟点击或直接写 Git。用 status 的 pendingMerges 和各席 reviewStatus 核对进度。"
        "结项等其他管理操作用 hub_swarm_manage。遵守用户指定的修改范围和频道确认策略。"
        "待确认时请汇报申请状态，不得宣称已开工或以点名代替派单。只转述独立验收员的结论，禁止自验。"
        "遇到 [handoff] 或 Git 索引写入受阻，先用 hub_swarm(action='local_commits')。"
        "有未提交改动时只报告频道顶部「待提交」入口和席位数，等用户确认。不要代提交、操作界面或反复唤醒。"
        "实际派单后可简明汇报并结束本轮，等待 @coordinator 唤醒。\n"
        + (f"当前蜂群蓝图：{summary}\n" if summary else "")
        + "\n" + prompt
    )


def swarm_tool_policy(*, coordinator: bool) -> list[str]:
    """Only for our local, identity-bound stdio server. No global MCP defaults."""
    names = ["hub_read_board", "hub_post_message", "hub_swarm_wait"]
    if coordinator:
        names += ["director_get_team_state", "hub_swarm"]
    options = []
    for name in names:
        options.extend(["-c", f'mcp_servers.hub_swarm.tools.{name}.approval_mode="approve"'])
    if coordinator:
        options.extend(["-c", 'mcp_servers.hub_swarm.tools.hub_swarm_manage.approval_mode="prompt"'])
    return options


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
        self.on_delivered: Callable[[], None] | None = None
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
        self.telemetry = TokenTelemetryCollector(self._codex_home)
        self._hub.codex_receipt_resolver = self.telemetry.resolve_cli_receipts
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

    def active_started_at_ms(self, room_id: str, member_name: str = "codex") -> int | None:
        with self._states_lock:
            st = self._states.get((room_id, member_name))
        if st is None:
            return None
        with st.lock:
            return st.run.started_ms if st.run else None

    def running_keys(self) -> set[tuple[str, str]]:
        with self._states_lock:
            states = list(self._states.items())
        active = set()
        for key, state in states:
            with state.lock:
                if state.run is not None:
                    active.add(key)
        return active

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
        service_tier: str = "",
        sandbox: str = "",
        approval: str = "",
        kind: str = "implement",
        images: list[str] | None = None,
        mcp_server_cmd: list[str] | None = None,
        mcp_server_name: str = "hub_swarm",
    ) -> list[str]:
        """Build a `codex exec` / `resume` / `fork` CLI argument list respecting user speed tier."""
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

        eff_tier = (service_tier or "").strip().lower()
        if eff_tier not in VALID_CODEX_SERVICE_TIERS:
            raise ValueError(f"Invalid service tier: {eff_tier!r}")
        if eff_tier == "fast":
            cmd.extend(["--enable", "fast_mode", "-c", f"service_tier={_toml_quote('fast')}"])
        elif eff_tier == "priority":
            cmd.extend(["-c", f"service_tier={_toml_quote('priority')}"])
        elif eff_tier == "flex":
            cmd.extend(["--disable", "fast_mode", "--disable", "ultrafast_mode", "-c", f"service_tier={_toml_quote('flex')}"])
        elif eff_tier == "default":
            cmd.extend(["--disable", "fast_mode", "--disable", "ultrafast_mode", "-c", f"service_tier={_toml_quote('default')}"])
        cmd.append("--json")
        cmd.append("--skip-git-repo-check")

        if model:
            cmd.extend(["-m", model.strip()])
        if effort and effort.strip():
            cmd.extend(["-c", f"model_reasoning_effort={_toml_quote(effort.strip())}"])
        if eff_approval == "never" and eff_sandbox == "danger-full-access":
            cmd.append("--dangerously-bypass-approvals-and-sandbox")
        else:
            if eff_sandbox in ("read-only", "workspace-write", "danger-full-access"):
                if is_subcmd:
                    cmd.extend(["-c", f"sandbox_mode={_toml_quote(eff_sandbox)}"])
                else:
                    cmd.extend(["-s", eff_sandbox])
            if eff_approval in ("never", "on-request", "untrusted", "on-failure"):
                cmd.extend(["-c", f"approval_policy={_toml_quote(eff_approval)}"])
        if not is_subcmd and cwd:
            cmd.extend(["-C", cwd])

        if mcp_server_cmd:
            cmd.extend(["-c", f"mcp_servers.{mcp_server_name}.command={_toml_quote(mcp_server_cmd[0])}"])
            args_toml = "[" + ", ".join(_toml_quote(a) for a in mcp_server_cmd[1:]) + "]"
            cmd.extend(["-c", f"mcp_servers.{mcp_server_name}.args={args_toml}"])
            cmd.extend(["-c", f"mcp_servers.{mcp_server_name}.enabled=true"])
            cmd.extend(["-c", f"mcp_servers.{mcp_server_name}.startup_timeout_sec=30"])
            if (mcp_server_name == "hub_swarm" and len(mcp_server_cmd) >= 2
                    and mcp_server_cmd[0] == sys.executable
                    and Path(mcp_server_cmd[1]).resolve() == Path(__file__).resolve().with_name("hub_swarm_mcp.py")):
                if "--dispatch-tools" in mcp_server_cmd and "--coordinator" in mcp_server_cmd:
                    cmd.extend(swarm_tool_policy(coordinator=True))
                elif "--member-started-ms" in mcp_server_cmd and "--coordinator" not in mcp_server_cmd:
                    cmd.extend(swarm_tool_policy(coordinator=False))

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
        service_tier: str | None = None,
        sandbox: str | None = None,
        approval: str | None = None,
        images: list[str] | None = None,
        mcp_server_cmd: list[str] | None = None,
        swarm_mode: bool = False,
        on_complete: Callable[[dict[str, Any]], None] | None = None,
        on_delivered: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        room = self._hub.get_or_create_room(room_id)
        binary = resolve_codex_cli_binary()
        if not binary:
            err = "未找到 `codex` CLI 可执行文件，请检查 PATH 或设置 CODEX_CLI_PATH。"
            if task_id:
                self._hub.fail_task(task_id, err)
            return {"ok": False, "error": err}

        eff_member = (member_name or "codex").strip().lower()
        is_default_codex = (eff_member == "codex") and not swarm_mode
        eff_cwd = (cwd or room.get("cwd") or DEFAULT_CWD).strip()
        eff_model = (model if model is not None else str(room.get("codexModel") or "")).strip()
        eff_effort = (effort if effort is not None else str(room.get("codexEffort") or "")).strip()
        eff_service_tier = (service_tier if service_tier is not None else str(room.get("codexServiceTier") or "")).strip().lower()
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
                return {"ok": False, "busy": True, "error": f"Codex CLI ({eff_member}) 正在执行上一轮任务，请等待完成或先中断。"}
            run = _CliRun(task_id=task_id or f"cxcli_{uuid.uuid4().hex}", member_name=eff_member, started_ms=now_ms())
            run.on_delivered = on_delivered
            run.session_id = eff_sid
            run.model = eff_model
            st.run = run

        if task_id:
            try:
                self._hub.mark_task_in_progress(task_id)
            except Exception:
                pass

        eff_prompt = prompt
        eff_mcp_cmd = mcp_server_cmd
        is_codex_commander = (not swarm_mode) and (room_roles(room)[0] == "codex")
        if not swarm_mode and eff_mcp_cmd is None and is_codex_commander and kind in ("coordinate", "orchestrate"):
            swarm_mcp = Path(__file__).resolve().with_name("hub_swarm_mcp.py")
            if swarm_mcp.is_file():
                eff_mcp_cmd = [
                    sys.executable,
                    str(swarm_mcp),
                    "--room",
                    room_id,
                    "--member",
                    "coordinator",
                    "--coordinator",
                    "--dispatch-tools",
                    "--commander-vendor", "codex",
                    "--commander-generation", str(room["commanderGeneration"]),
                    "--db",
                    str(self._hub.db_path),
                ]
        if not swarm_mode and kind in ("plan", "review"):
            prefix = (
                "请在只读权限下审阅并提供复核结论，保持工作区原样。\n\n"
                if kind == "review"
                else "请在只读权限下给出可执行方案及验收方法，保持工作区原样。\n\n"
            )
            eff_prompt = prefix + prompt
        elif is_codex_commander:
            eff_prompt = codex_coordinator_prompt(self._hub, room_id, prompt)
            # Resume can inherit the preceding plan's read-only policy. Reapply
            # configured defaults only for fields the room left unset.
            if kind in ("coordinate", "orchestrate") and eff_sid and not (eff_sandbox and eff_approval):
                defaults = codex_config_defaults(self._codex_home)
                eff_sandbox = eff_sandbox or defaults["sandbox"]
                eff_approval = eff_approval or defaults["approvalPolicy"]

        try:
            cmd = self.build_exec_command(
                binary=binary,
                session_id="" if fork_from_session else eff_sid,
                fork_from_session=fork_from_session,
                cwd=eff_cwd,
                model=eff_model,
                effort=eff_effort,
                service_tier=eff_service_tier,
                sandbox=eff_sandbox,
                approval=eff_approval,
                kind=kind,
                images=images,
                mcp_server_cmd=eff_mcp_cmd,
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
        try:
            t.start()
        except Exception as exc:
            with st.lock:
                if st.owns(run):
                    st.run = None
            if task_id:
                self._hub.fail_task(task_id, str(exc))
            return {"ok": False, "error": str(exc)}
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
        resumed_sid = discovered_sid
        explicit_turn_usage = False
        discovered_turn_id = ""
        discovered_model = run.model or "codex-cli"

        try:
            kwargs: dict[str, Any] = {
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "cwd": cwd or DEFAULT_CWD,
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
                if run.on_delivered:
                    run.on_delivered()
            except Exception as exc:
                if run.on_delivered:
                    error_text = f"Codex CLI 指令未送达或未确认：{exc}"
                    turn_failed = True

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

                if etype in ("turn.started", "turn.completed", "turn.failed"):
                    turn = ev.get("turn") if isinstance(ev.get("turn"), dict) else {}
                    turn_id = ev.get("turn_id") or ev.get("turnId") or turn.get("id")
                    if turn_id:
                        discovered_turn_id = str(turn_id).strip()
                    # One exec invocation is one turn. Failed turns can report real usage too.
                    # Final snapshots replace, rather than add to, repeated partial totals.
                    direct = ev.get("turn_token_usage") or turn.get("turn_token_usage")
                    usage = direct or ev.get("usage") or turn.get("usage")
                    if etype != "turn.started" and isinstance(usage, dict):
                        explicit_turn_usage = bool(direct)
                        for key in usage_totals:
                            if usage.get(key) is not None:
                                try:
                                    usage_totals[key] = max(0, int(usage[key]))
                                except (ValueError, TypeError, OverflowError):
                                    continue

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
                        tool_exit = item.get("exit_code")
                        meta = f"exit={tool_exit}" if tool_exit is not None else ("done" if done else "running")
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
                    # A completed turn supersedes any preceding transient retry/reconnect error events.
                    error_text = ""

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
        is_ok = not run.interrupted and turn_completed and not turn_failed and exit_code == 0 and not error_text
        effective_error = "" if is_ok else (error_text or (
            "已手动中断 Codex CLI" if run.interrupted else "Codex CLI 未正常完成本轮执行。"
        ))
        is_quota_err = bool(effective_error and _QUOTA_ERR_RE.search(effective_error))

        # Record token ledger for non-empty usage
        tot_tok = usage_totals["input_tokens"] + usage_totals["output_tokens"]
        if tot_tok > 0:
            # Some CLI versions report lifetime usage for exec resume. An
            # unverified snapshot stays pending until local turn details arrive.
            pending = bool(resumed_sid and resumed_sid == discovered_sid and not explicit_turn_usage)
            receipt = dict(provider="codex", sessionId=discovered_sid, turnId=discovered_turn_id,
                           inputTokens=usage_totals["input_tokens"], outputTokens=usage_totals["output_tokens"],
                           cachedInputTokens=usage_totals["cached_input_tokens"], pending=pending,
                           durationMs=dur_ms, tsMs=now_ms())
            if discovered_sid and not explicit_turn_usage:
                try:
                    self.telemetry.resolve_cli_receipts([receipt])
                except Exception as exc:
                    _log(f"turn usage lookup failed for {run.task_id}: {exc}")
            try:
                self._hub.record_token_ledger(
                    room_id=room_id,
                    task_id=run.task_id,
                    provider="codex",
                    model=discovered_model,
                    input_tokens=receipt["inputTokens"],
                    cached_input_tokens=receipt["cachedInputTokens"],
                    output_tokens=receipt["outputTokens"],
                    duration_ms=dur_ms,
                    session_id=discovered_sid,
                    turn_id=receipt["turnId"],
                    ts_ms=receipt["tsMs"],
                    pending_codex_snapshot=receipt["pending"],
                )
            except Exception as exc:
                _log(f"token ledger write failed for {run.task_id}: {exc}")

        if not swarm_mode:
            if run.interrupted:
                if run.task_id:
                    try:
                        self._hub.fail_task(run.task_id, "已手动中断 Codex CLI", status="cancelled")
                    except Exception as exc:
                        _log(f"could not record failure for {run.task_id}: {exc}")
                self._hub.add_message(
                    room_id, "codex", sender_name, "error", "Codex CLI 已中断", "任务已被用户中断。",
                    meta=run.task_id, task_id=run.task_id,
                )
            elif not is_ok:
                failure_body = effective_error + (f"\n\n[失败前的部分输出]\n{final_text}" if final_text else "")
                if run.task_id:
                    try:
                        self._hub.fail_task(run.task_id, failure_body)
                    except Exception as exc:
                        _log(f"could not record failure for {run.task_id}: {exc}")
                self._hub.add_message(
                    room_id, "codex", sender_name, "error",
                    "Codex CLI 额度不足" if is_quota_err else "Codex CLI 执行失败",
                    failure_body, meta=run.task_id, task_id=run.task_id,
                )
            else:
                out_body = final_text or "(Codex CLI 已完成，无文本输出)"
                if run.task_id:
                    try:
                        self._hub.complete_task(run.task_id, out_body)
                    except Exception as exc:
                        _log(f"could not record completion for {run.task_id}: {exc}")
                posted = self._hub.add_message(
                    room_id, "codex", sender_name, "assistant", sender_name, out_body,
                    meta=run.task_id, task_id=run.task_id,
                )
                # Respect room mention/auto-wake policy just like app-server Codex
                try:
                    room_now = self._hub.get_or_create_room(room_id)
                    commander, _ = room_roles(room_now)
                    linked = self._hub.get_task(run.task_id) or {}
                    handoff = plan_handoff_status(room_now, "codex") if kind == "plan" else "none"
                    if handoff != "none":
                        self._hub.prepare_codex_ag_handoff(
                            room_id, run.task_id, run.task_id, out_body,
                            int(linked.get("relayRound", room_now["relayRound"])),
                            auto=handoff == "dispatched_to_ag",
                        )
                    targets = dict.fromkeys(extract_mentions(out_body, exclude_sender="codex"), "explicit_mention")
                    if handoff != "none":
                        targets.pop("antigravity", None)
                    if commander != "codex":
                        if linked.get("sender") in ("antigravity_director", "claude", "antigravity"):
                            targets[commander] = "task_completed"
                        elif room_now.get("autoMentionAgOnCodexDone"):
                            targets[commander] = "auto_review"
                    for target, reason in targets.items():
                        self._hub.enqueue_wake_event(
                            room_id=room_id, source_agent="codex", target_agent=target,
                            reason=reason, dedup_key=f"cxcli:{run.task_id}:{target}",
                            task_id=run.task_id, summary_text=out_body[:3600], msg_seq=int(posted["seq"]),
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
                        # Keep the transcript for chat and the last message for structured Swarm replies.
                        "finalMessage": next((p.strip() for p in reversed(final_parts) if p.strip()), ""),
                        "sessionId": discovered_sid,
                        "taskId": run.task_id,
                        "memberName": run.member_name,
                        "durationMs": dur_ms,
                    }
                )
            except Exception as exc:
                _log(f"on_complete callback error: {exc}")
