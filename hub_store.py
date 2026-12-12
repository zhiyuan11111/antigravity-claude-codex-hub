#!/usr/bin/env python3
"""Shared SQLite WAL store for Antigravity + Claude Desktop + Codex collaboration."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, nullcontext
import datetime as _dt
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
from threading import Event
import time
from typing import Any
import uuid
try:
    from zoneinfo import ZoneInfo as _ZoneInfo
except Exception:
    _ZoneInfo = None  # type: ignore[assignment]


PLUGIN_DB_PATH = (
    Path.home()
    / ".gemini"
    / "antigravity"
    / "plugin_data"
    / "codex-app-bridge"
    / "hub.sqlite3"
)
DESKTOP_HOME = os.environ.get("COLLAB_DESKTOP_HOME", "").strip()


def resolve_hub_database(plugin_db: Path, desktop_home: str = "", override: str = "") -> Path:
    """A paired plugin follows the desktop database. The desktop never needs the plugin."""
    if desktop_home:
        return Path(override) if override else Path(desktop_home) / "hub.sqlite3"
    if override and Path(override).resolve() != plugin_db.resolve():
        return Path(override)
    link = plugin_db.with_name("desktop-link.json")
    if not link.is_file():
        return plugin_db
    # Refuse to start a second empty database when the shared location is moved.
    try:
        config = json.loads(link.read_text(encoding="utf-8"))
        target = Path(config["database"])
        if not target.is_absolute() or target.name != "hub.sqlite3" or not target.is_file():
            raise ValueError("共享数据库不可用")
        with closing(sqlite3.connect(target.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
            identity = conn.execute("SELECT store_id FROM shared_store_identity WHERE id=1").fetchone()
        if not identity or not identity[0] or identity[0] != config["storeId"]:
            raise ValueError("共享数据库标识不一致")
        return target.resolve()
    except (KeyError, OSError, TypeError, ValueError, sqlite3.Error) as exc:
        raise RuntimeError(f"无法连接已配对的多端协同台，请检查 {link} 和独立版数据目录。") from exc


DEFAULT_DB_PATH = resolve_hub_database(PLUGIN_DB_PATH, DESKTOP_HOME, os.environ.get("COLLAB_HUB_DB", ""))
PAIRED_PLUGIN = (not DESKTOP_HOME and DEFAULT_DB_PATH != PLUGIN_DB_PATH
                 and PLUGIN_DB_PATH.with_name("desktop-link.json").is_file()
                 and (not os.environ.get("COLLAB_HUB_DB") or
                      Path(os.environ["COLLAB_HUB_DB"]).resolve() == PLUGIN_DB_PATH.resolve()))
DESKTOP_DEFAULTS = bool(DESKTOP_HOME or PAIRED_PLUGIN)
DEFAULT_ROOM_ID = "default"
IDE_WAKE_CLAIM_MS = 45_000
IDE_WAKE_RETRY_MS = 5_000
SWARM_WAKE_RETRY_MS = 2_000
SWARM_COMMAND_STALE_MS = 300_000
SWARM_DEFAULT_MAX_WORKERS = 32
SWARM_MAX_WORKERS = 64
PENDING_WAKE_STATUSES = (
    "queued", "paused_hop_limit", "dispatching_ide", "awaiting_ide_host", "claimed", "deferred_ag", "failed",
)
DEFAULT_CWD = os.environ.get("CODEX_HUB_DEFAULT_CWD", "").strip() or os.getcwd()
DEFAULT_AG_MODEL = "gemini-4-neon-high"
VALID_PIPELINE_MODES = {"free", "plan_then_exec", "auto_relay", "plan_then_ag", "auto_relay_ag"}
VALID_TARGETS = {"antigravity", "claude", "codex", "dot", "gemini"}
VALID_COMMANDERS = {"antigravity", "claude", "codex"}
VALID_AG_ORCH_MODES = {"auto_orchestrate", "confirm_before_dispatch"}
VALID_AG_PERM_MODES = {"readonly_commander", "full_access"}
VALID_AG_ENGINES = {"ide_chat", "agy_cli"}
VALID_AG_EXECUTORS = {"codex", "claude", "antigravity", "auto"}
VALID_CLAUDE_ENGINES = {"desktop", "cli"}
VALID_CLAUDE_PERM_MODES = {"readonly_plan", "full_access"}
VALID_CODEX_ENGINES = {"app_server", "cli"}
VALID_CODEX_SERVICE_TIERS = ("", "default", "flex", "fast", "priority")
SWARM_COORDINATION_RULE = (
    "派单者、规划员和执行员均不得验收本次任务。总指挥只拆分、派单、跟进和转述结论，"
    "禁止自行判定通过、驳回或代替验收员发帖。[done] 仅表示交付。"
    "仅由指定的独立只读验收员按交验编号给出通过或返工结论。未获结论时如实报告待验收。"
    "遇到工作树交接时用 hub_swarm(action='local_commits') 核对。自动提交仅处理新一轮有效的交付清单，"
    "以宿主返回的真实提交号和独立交验编号为准。仍待本地提交时提示用户点击频道顶部「待提交」，"
    "用户可选择保留未提交。结束本轮，不重复留言、代点界面、代提交或用旧版本交验。"
)
VALID_SWARM_ROLES = {"coordinator", "worker", "verifier", "narrator", "monitor"}

_WARN_MONTH_MAP = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3, "apr": 4, "april": 4,
    "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7, "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9, "oct": 10, "october": 10, "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}
_WARN_RESET_RE = re.compile(
    r"\bresets?\s+(?:at\s+)?(?:([A-Za-z]{3,9})\s+(\d{1,2})(?:,|\s+at)?\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?(?:\s*\(([^)]+)\))?",
    re.IGNORECASE,
)
_WARN_REL_RE = re.compile(
    r"\b(?:resets?|try again|retry|wait)\s+in\s+(?:(\d+)\s*h(?:ours?|rs?)?\s*)?(?:(\d+)\s*m(?:in(?:ute)?s?)?\s*)?(?:(\d+)\s*s(?:ec(?:ond)?s?)?)?",
    re.IGNORECASE,
)
_WARN_QUOTA_RE = re.compile(r"5-hour limit|rate[\s_-]?limit|quota|429|too many requests|usage limit", re.IGNORECASE)
_WARN_FALLBACK_TZ_HOURS = {
    "utc": 0, "gmt": 0, "etc/utc": 0, "etc/gmt": 0,
    "asia/shanghai": 8, "asia/hong_kong": 8, "asia/taipei": 8, "asia/singapore": 8, "asia/tokyo": 9, "asia/seoul": 9,
}


def _resolve_warn_tz(tz_name: str | None) -> _dt.tzinfo:
    name = str(tz_name or "").strip()
    if name and _ZoneInfo is not None:
        try:
            return _ZoneInfo(name)
        except Exception:
            pass
    low = name.lower()
    if low in _WARN_FALLBACK_TZ_HOURS:
        return _dt.timezone(_dt.timedelta(hours=_WARN_FALLBACK_TZ_HOURS[low]))
    return _dt.datetime.now().astimezone().tzinfo or _dt.timezone.utc


def is_swarm_warning_expired(msg: str, updated_at_ms: int, now_ts_ms: int | None = None) -> bool:
    text = str(msg or "").strip()
    if not text:
        return True
    cur_ms = now_ms() if now_ts_ms is None else int(now_ts_ms)
    anchor_ms = int(updated_at_ms or 0)

    m = _WARN_RESET_RE.search(text)
    if m:
        mon_raw = (m.group(1) or "").lower()
        day_raw = int(m.group(2)) if m.group(2) else 0
        hour = int(m.group(3))
        minute = int(m.group(4)) if m.group(4) else 0
        ampm = (m.group(5) or "").lower()
        tz_raw = (m.group(6) or "").strip()
        if ampm == "pm" and hour < 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            tz = _resolve_warn_tz(tz_raw)
            base_dt = _dt.datetime.fromtimestamp((anchor_ms or cur_ms) / 1000.0, tz=tz)
            try:
                if mon_raw and mon_raw in _WARN_MONTH_MAP and 1 <= day_raw <= 31:
                    t_month = _WARN_MONTH_MAP[mon_raw]
                    t_year = base_dt.year + (1 if t_month < base_dt.month - 6 else 0)
                    reset_dt = _dt.datetime(t_year, t_month, day_raw, hour, minute, tzinfo=tz)
                else:
                    reset_dt = base_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
                    if anchor_ms > 0 and reset_dt <= base_dt:
                        reset_dt = reset_dt + _dt.timedelta(days=1)
                reset_ms = int(reset_dt.timestamp() * 1000)
                if cur_ms >= reset_ms + 60_000:
                    return True
            except Exception:
                pass

    if anchor_ms > 0:
        rel = _WARN_REL_RE.search(text)
        if rel and (rel.group(1) or rel.group(2) or rel.group(3)):
            dur_ms = (
                int(rel.group(1) or 0) * 3600
                + int(rel.group(2) or 0) * 60
                + int(rel.group(3) or 0)
            ) * 1000
            if dur_ms > 0 and cur_ms >= anchor_ms + dur_ms + 60_000:
                return True
        if _WARN_QUOTA_RE.search(text) and (cur_ms - anchor_ms) >= 5 * 3600 * 1000:
            return True
    return False
VALID_SWARM_STATES = {"waiting", "working", "stopped", "killed"}
VALID_SWARM_WORKSPACES = {"inherit", "share", "branch"}
SWARM_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")

SWARM_BLUEPRINT_PRESETS: dict[str, dict[str, Any]] = {
    "trio_classic": {
        "preset": "trio_classic",
        "label": "三端经典",
        "desc": "Claude 会前规划 + 2×Codex 独立 worktree 并发实施 + Claude 只读验收 + AG 辅助",
        "kickoffMode": "meeting_then_spawn",
        "planner": {
            "enabled": True,
            "vendor": "claude",
            "model": "claude-opus-5-5",
            "workspace": "inherit",
        },
        "implementer": {
            "vendor": "codex",
            "model": "gpt-6.3-astra",
            "count": 2,
            "workspace": "share",
            "permMode": "full_access",
        },
        "verifier": {
            "enabled": True,
            "vendor": "claude",
            "model": "claude-opus-5-5",
            "workspace": "inherit",
        },
        "helpers": {
            "autoNarrator": True,
            "autoMonitor": True,
            "vendor": "antigravity",
            "model": DEFAULT_AG_MODEL,
        },
    },
    "codex_parallel": {
        "preset": "codex_parallel",
        "label": "Codex 集群",
        "desc": "直接拆分开工 · 3×Codex 独立 worktree 并发 + Codex 验收 + AG 辅助",
        "kickoffMode": "direct_spawn",
        "planner": {
            "enabled": False,
            "vendor": "claude",
            "model": "claude-opus-5-5",
            "workspace": "inherit",
        },
        "implementer": {
            "vendor": "codex",
            "model": "gpt-6.3-astra",
            "count": 3,
            "workspace": "share",
            "permMode": "full_access",
        },
        "verifier": {
            "enabled": True,
            "vendor": "codex",
            "model": "gpt-6.3-astra",
            "workspace": "inherit",
        },
        "helpers": {
            "autoNarrator": True,
            "autoMonitor": True,
            "vendor": "antigravity",
            "model": DEFAULT_AG_MODEL,
        },
    },
    "claude_review_heavy": {
        "preset": "claude_review_heavy",
        "label": "深度双审",
        "desc": "Claude 深度架构会前对齐 + Codex 单线精工 + Claude 严格验收",
        "kickoffMode": "meeting_then_spawn",
        "planner": {
            "enabled": True,
            "vendor": "claude",
            "model": "claude-opus-5-5",
            "workspace": "inherit",
        },
        "implementer": {
            "vendor": "codex",
            "model": "gpt-6.3-astra",
            "count": 1,
            "workspace": "share",
            "permMode": "full_access",
        },
        "verifier": {
            "enabled": True,
            "vendor": "claude",
            "model": "claude-opus-5-5",
            "workspace": "inherit",
        },
        "helpers": {
            "autoNarrator": True,
            "autoMonitor": True,
            "vendor": "antigravity",
            "model": DEFAULT_AG_MODEL,
        },
    },
    "ag_native_swarm": {
        "preset": "ag_native_swarm",
        "label": "纯 AG 蜂群",
        "desc": "全员 Antigravity Gemini 4 Neon (High) 编队（规划 + 双 worktree 实施 + 验收）",
        "kickoffMode": "meeting_then_spawn",
        "planner": {
            "enabled": True,
            "vendor": "antigravity",
            "model": DEFAULT_AG_MODEL,
            "workspace": "inherit",
        },
        "implementer": {
            "vendor": "antigravity",
            "model": DEFAULT_AG_MODEL,
            "count": 2,
            "workspace": "share",
            "permMode": "full_access",
        },
        "verifier": {
            "enabled": True,
            "vendor": "antigravity",
            "model": DEFAULT_AG_MODEL,
            "workspace": "inherit",
        },
        "helpers": {
            "autoNarrator": True,
            "autoMonitor": True,
            "vendor": "antigravity",
            "model": DEFAULT_AG_MODEL,
        },
    },
}


SWARM_BLUEPRINT_PRESETS["independent"] = {
    "preset":"independent","label":"独立团队","desc":"纯 Codex 规划、实施、验收与巡检，可按角色改用其他已配置模型。",
    "kickoffMode":"meeting_then_spawn",
    "planner":{"enabled":True,"vendor":"codex","model":"gpt-6.3-astra","workspace":"inherit"},
    "implementer":{"vendor":"codex","model":"gpt-6.3-astra","workspace":"share","permMode":"full_access","count":2},
    "verifier":{"enabled":True,"vendor":"codex","model":"gpt-6.3-astra","workspace":"inherit"},
    "helpers":{"autoNarrator":False,"autoMonitor":False,"vendor":"codex","model":"gpt-6.3-astra"},
}

def _default_vendor_model(vendor: str) -> str:
    if vendor == "api":
        return ""
    if vendor == "antigravity":
        return DEFAULT_AG_MODEL
    if vendor == "claude":
        return "claude-opus-5-5"
    return "gpt-6.2-sol"


def swarm_capacity(room: dict[str, Any], members: list[dict[str, Any]]) -> dict[str, int]:
    """Seated roles retain their slot while waiting or stopped, until explicitly retired."""
    limit = min(SWARM_MAX_WORKERS, max(1, int(room.get("swarmMaxWorkers") or SWARM_DEFAULT_MAX_WORKERS)))
    used = sum(m["state"] != "killed" and m["role"] in ("worker", "verifier") for m in members)
    return {"maxWorkers": limit, "usedWorkers": used, "availableWorkers": max(0, limit - used)}


def sanitize_swarm_blueprint(raw: Any, fallback: dict[str, Any] | None = None) -> dict[str, Any]:
    """Normalize and validate a role-based Swarm default blueprint."""
    base = json.loads(json.dumps(fallback or SWARM_BLUEPRINT_PRESETS["independent" if DESKTOP_DEFAULTS else "trio_classic"]))
    if not isinstance(raw, dict):
        return base

    preset_raw = str(raw.get("preset") or "").strip().lower()
    if preset_raw in SWARM_BLUEPRINT_PRESETS and len(raw) <= 2:
        # Apply a partial override (e.g. preset + implementer.count) on the requested preset.
        base = json.loads(json.dumps(SWARM_BLUEPRINT_PRESETS[preset_raw]))
    if preset_raw in SWARM_BLUEPRINT_PRESETS:
        base["preset"] = preset_raw
    elif preset_raw == "custom":
        base["preset"] = "custom"

    km = str(raw.get("kickoffMode") or base.get("kickoffMode") or "meeting_then_spawn").strip().lower()
    base["kickoffMode"] = km if km in ("meeting_then_spawn", "direct_spawn") else "meeting_then_spawn"

    def _clean_vendor(v: Any, default_v: str) -> str:
        s = str(v or "").strip().lower()
        return s if s in ("antigravity", "claude", "codex", "api") else default_v

    def _clean_ws(w: Any, default_w: str) -> str:
        s = str(w or "").strip().lower()
        return s if s in ("inherit", "share") else default_w

    def _clean_effort(e: Any) -> str:
        s = str(e or "").strip().lower()
        return s if s in VALID_EFFORTS else ""

    if isinstance(raw.get("planner"), dict):
        p = raw["planner"]
        pv = _clean_vendor(p.get("vendor"), base["planner"]["vendor"])
        pm = str(p.get("model") or "").strip() or _default_vendor_model(pv)
        base["planner"] = {
            "enabled": bool(p.get("enabled", base["planner"]["enabled"])),
            "vendor": pv,
            "model": pm,
            "effort": _clean_effort(p.get("effort", base["planner"].get("effort", ""))),
            "workspace": _clean_ws(p.get("workspace"), "inherit"),
        }

    if isinstance(raw.get("implementer"), dict):
        im = raw["implementer"]
        # A count-only edit must not reset the model, workspace or read-only permission.
        if set(im) == {"count"}:
            im = {**base["implementer"], **im}
        iv = _clean_vendor(im.get("vendor"), base["implementer"]["vendor"])
        imod = str(im.get("model") or "").strip() or _default_vendor_model(iv)
        try:
            cnt = max(1, min(SWARM_MAX_WORKERS, int(im.get("count", base["implementer"]["count"]))))
        except (TypeError, ValueError):
            cnt = int(base["implementer"]["count"])
        base["implementer"] = {
            "vendor": iv,
            "model": imod,
            "effort": _clean_effort(im.get("effort", base["implementer"].get("effort", ""))),
            "count": cnt,
            "workspace": _clean_ws(im.get("workspace"), "share"),
            "permMode": "readonly_plan" if str(im.get("permMode") or "") == "readonly_plan" else "full_access",
        }

    if isinstance(raw.get("verifier"), dict):
        vr = raw["verifier"]
        vv = _clean_vendor(vr.get("vendor"), base["verifier"]["vendor"])
        vm = str(vr.get("model") or "").strip() or _default_vendor_model(vv)
        base["verifier"] = {
            "enabled": bool(vr.get("enabled", base["verifier"]["enabled"])),
            "vendor": vv,
            "model": vm,
            "effort": _clean_effort(vr.get("effort", base["verifier"].get("effort", ""))),
            "workspace": _clean_ws(vr.get("workspace"), "inherit"),
        }

    if isinstance(raw.get("helpers"), dict):
        hp = raw["helpers"]
        hv = _clean_vendor(hp.get("vendor"), base["helpers"]["vendor"])
        hm = str(hp.get("model") or "").strip() or _default_vendor_model(hv)
        base["helpers"] = {
            "autoNarrator": bool(hp.get("autoNarrator", base["helpers"]["autoNarrator"])),
            "autoMonitor": bool(hp.get("autoMonitor", base["helpers"]["autoMonitor"])),
            "vendor": hv,
            "model": hm,
            "effort": _clean_effort(hp.get("effort", base["helpers"].get("effort", ""))),
        }

    base["label"] = SWARM_BLUEPRINT_PRESETS.get(base["preset"], {}).get("label", "自定义蓝图")
    base["desc"] = SWARM_BLUEPRINT_PRESETS.get(base["preset"], {}).get("desc", "")
    return base


def format_swarm_blueprint_summary(bp: dict[str, Any], orchestrate_mode: str = "auto_orchestrate") -> str:
    """Compact human/LLM-readable summary of a room's effective Swarm default blueprint."""
    km = "先开短会再派人（#main 对齐 1 轮边界后派单）" if bp.get("kickoffMode") == "meeting_then_spawn" else "直接拆分开工（跳过会前评审）"
    orch = "全自动总包（开会对齐后直接 hub_swarm 招人开跑）" if orchestrate_mode != "confirm_before_dispatch" else "确认后派发（列出拟派名单等用户确认再招人）"
    pl = bp.get("planner") or {}
    im = bp.get("implementer") or {}
    vr = bp.get("verifier") or {}
    hp = bp.get("helpers") or {}
    def _fmt_eff(slot: dict[str, Any]) -> str:
        e = str(slot.get("effort") or "").strip()
        return f"·{e}" if e else ""

    pl_s = f"{pl.get('vendor')}/{pl.get('model')}{_fmt_eff(pl)} ({pl.get('workspace')})" if pl.get("enabled") else "关闭"
    im_s = f"{im.get('count', 2)}× {im.get('vendor')}/{im.get('model')}{_fmt_eff(im)} (workspace={im.get('workspace', 'share')})"
    vr_s = f"{vr.get('vendor')}/{vr.get('model')} (只读验收)" if vr.get("enabled") else "关闭"
    hp_flags = [k for k, on in (("Narrator", hp.get("autoNarrator", True)), ("Monitor", hp.get("autoMonitor", True))) if on]
    hp_s = f"{'+'.join(hp_flags)} ({hp.get('vendor', 'antigravity')}/{hp.get('model', DEFAULT_AG_MODEL)})" if hp_flags else "关闭"
    return (
        f"预设={bp.get('label') or bp.get('preset', 'custom')} | 节奏={km} | 确认策略={orch}\n"
        f"  - 会前规划/调研端: {pl_s}\n"
        f"  - 主实施 Worker: {im_s}\n"
        f"  - 独立验收 Verifier: {vr_s}\n"
        f"  - 辅助员: {hp_s}\n{SWARM_COORDINATION_RULE}"
    )
SWARM_CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
VALID_WAKE_MODES = {"auto", "manual"}
VALID_VIEW_MODES = {"collab", "bridge", "claude", "rollout"}
VALID_LAYOUT_MODES = {"auto", "portrait", "landscape"}
VALID_EFFORTS = {"", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"}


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
    r"(?<![A-Za-z0-9_.-])@(antigravity|ag|总指挥|claude|codex|dot|gemini)(?![A-Za-z_])",
    re.IGNORECASE,
)


def extract_mentions(text: str, *, exclude_sender: str = "") -> list[str]:
    """Extract canonical agent targets ('antigravity'|'claude'|'codex'|'dot'|'gemini') mentioned via @tag outside code blocks."""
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
        elif raw == "dot":
            canon = "dot"
        elif raw == "gemini":
            canon = "gemini"
        else:
            continue
        if canon == ex or canon in seen:
            continue
        seen.add(canon)
        out.append(canon)
    return out


def room_roles(room: dict[str, Any]) -> tuple[str, str]:
    """Return the (commander, executor) pair for the room's configured roles."""
    explicit_cmd = str(room.get("commander") or "").strip().lower()
    if explicit_cmd in VALID_COMMANDERS:
        cmd = explicit_cmd
        exec_pref = str(room.get("agExecutor") or "").strip().lower()
        if exec_pref in ("antigravity", "claude", "codex") and exec_pref != cmd:
            return cmd, exec_pref
        if cmd == "antigravity":
            return "antigravity", "claude" if room.get("viewMode") == "claude" else "codex"
        if cmd == "codex":
            return "codex", "antigravity" if room.get("viewMode") == "bridge" else "claude"
        return "claude", "antigravity" if room.get("viewMode") == "claude" else "codex"
    target = room.get("defaultTarget")
    pipeline = room.get("pipelineMode")
    if target in ("claude", "codex") and pipeline in ("plan_then_ag", "auto_relay_ag"):
        return str(target), "antigravity"
    if target == "claude" and pipeline in ("plan_then_exec", "auto_relay"):
        return "claude", "codex"
    return "antigravity", "claude" if room.get("viewMode") == "claude" or room.get("agExecutor") == "claude" else "codex"


def default_task_kind(room: dict[str, Any], target: str, *, coordinator_turn: bool = False) -> str:
    commander, executor = room_roles(room)
    if target in ("dot", "gemini"):
        return "custom"
    if target == commander:
        # In free collaboration a direct message to the commander isn't a request
        # for a read-only plan. Keep delegated work and planning pipelines separate.
        if (target == "codex" and coordinator_turn and room.get("pipelineMode") == "free"
                and room.get("agExecutor") == "auto"):
            return "orchestrate"
        return "orchestrate" if target == "antigravity" else "plan"
    if target == "antigravity":
        return "implement" if executor == "antigravity" or room.get("agPermMode") == "full_access" else "orchestrate"
    if target == "claude" and room.get("claudePermMode") != "full_access":
        return "plan"
    return "implement"


def plan_handoff_status(room: dict[str, Any], source: str) -> str:
    """The pipeline and the current commander/executor must agree at every stage."""
    commander, executor = room_roles(room)
    if source != commander:
        return "none"
    mode = room.get("pipelineMode")
    if executor == "antigravity" and source in ("claude", "codex"):
        return {"plan_then_ag": "awaiting_approval_ag", "auto_relay_ag": "dispatched_to_ag"}.get(mode, "none")
    if (source, executor) == ("claude", "codex"):
        return {"plan_then_exec": "awaiting_approval", "auto_relay": "queued_for_codex"}.get(mode, "none")
    return "none"


def dispatch_role_error(room: dict[str, Any], target: str, kind: str) -> str:
    if kind == "coordinate":
        return "" if target == room_roles(room)[0] else "频道指挥已变更，原汇报失效。"
    if target in ("dot", "gemini"):
        return ""
    commander, executor = room_roles(room)
    if executor == "antigravity" and target != "antigravity" and room.get("agExecutor") != "auto" and kind not in ("plan", "review"):
        return (
            f"角色串台拦截：当前频道由 {commander.capitalize()} 指挥、Antigravity 实施。"
            "请求其他端协助时请指定 plan 或 review。"
        )
    if kind == "implement" and target == commander and target != "antigravity" and room.get("agExecutor") != "auto":
        return f"{target.capitalize()} 在当前流水线中负责规划，请将实施交给 {executor.capitalize()}。"
    if target == "antigravity" and kind == "implement" and executor != "antigravity" and room.get("agPermMode") != "full_access":
        return "当前 Antigravity 权限为只读；实施任务须使用频道配置的实施端。"
    if target == "claude" and kind == "implement" and room.get("claudePermMode") != "full_access":
        return "当前 Claude 权限为只读规划；请指定 plan 或 review。"
    return ""


def swarm_post_targets(member: dict[str, Any], author: str, channel: str, mentions: set[str]) -> bool:
    """Use the same targeting rules for durable delivery and immediate live dispatch."""
    if member["name"] == author:
        return False
    worker = member["role"] in ("worker", "verifier")
    return (
        member["role"] == "narrator" or (worker and "all" in mentions)
        or member["name"] in mentions
        or bool(member["groupName"] and member["groupName"] in mentions)
        or any(c != "main" and f"#{c}" in mentions for c in member["channels"])
        or (worker and not member["parkedMentionsOnly"] and channel in member["channels"])
    )


class HubStore:
    """Process-safe SQLite WAL backend shared by Antigravity and Claude Desktop MCPs."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.codex_receipt_resolver: Callable[[list[dict[str, Any]]], None] | None = None
        env_path = os.environ.get("COLLAB_HUB_DB")
        self.db_path = Path(db_path or env_path or DEFAULT_DB_PATH)
        if PAIRED_PLUGIN and self.db_path.resolve() == PLUGIN_DB_PATH.resolve():
            self.db_path = DEFAULT_DB_PATH
        self.shared_desktop = PAIRED_PLUGIN and self.db_path.resolve() == DEFAULT_DB_PATH.resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._poll = threading.local()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
        except BaseException:
            conn.close()
            raise
        return conn

    @contextmanager
    def poll_reads(self):
        """Reuse a read-only handle on this request thread. Never hold a transaction across calls."""
        if getattr(self._poll, "reader", None) is not None:
            yield
            return
        with closing(self._connect()) as reader:
            reader.execute("PRAGMA query_only=ON")
            self._poll.reader = reader
            try:
                yield
            finally:
                del self._poll.reader

    def _reading(self):
        reader = getattr(self._poll, "reader", None)
        return nullcontext(reader) if reader is not None else closing(self._connect())

    def _init_db(self) -> None:
        with closing(self._connect()) as conn, conn:
            conn.executescript(
                """
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS deleted_rooms (id TEXT PRIMARY KEY);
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
                CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
                CREATE INDEX IF NOT EXISTS idx_tasks_room_updated ON tasks(room_id, updated_at_ms DESC);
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

                CREATE TABLE IF NOT EXISTS ag_session_usage (
                    session_id TEXT PRIMARY KEY,
                    room_id TEXT NOT NULL DEFAULT 'default',
                    model TEXT NOT NULL DEFAULT '',
                    uncached_input_tokens INTEGER NOT NULL DEFAULT 0,
                    cached_input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    updated_at_ms INTEGER NOT NULL DEFAULT 0
                );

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

                CREATE TABLE IF NOT EXISTS checkpoints (
                    id TEXT PRIMARY KEY,
                    room_id TEXT NOT NULL,
                    msg_seq INTEGER NOT NULL DEFAULT 0,
                    task_id TEXT NOT NULL DEFAULT '',
                    label TEXT NOT NULL DEFAULT '',
                    sender TEXT NOT NULL DEFAULT '',
                    cwd TEXT NOT NULL DEFAULT '',
                    git_ref TEXT NOT NULL DEFAULT '',
                    commit_sha TEXT NOT NULL DEFAULT '',
                    head_sha TEXT NOT NULL DEFAULT '',
                    branch TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    created_at_ms INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_checkpoints_room ON checkpoints(room_id, created_at_ms DESC);
                """
            )
            for table, column, definition in (
                ("checkpoints", "workspace_cwd", "TEXT NOT NULL DEFAULT ''"),
                ("tasks", "claim_token", "TEXT NOT NULL DEFAULT ''"),
                ("tasks", "relay_round", "INTEGER NOT NULL DEFAULT 0"),
                ("wake_events", "target_ide_conversation_id", "TEXT NOT NULL DEFAULT ''"),
                ("wake_events", "ide_claim_token", "TEXT NOT NULL DEFAULT ''"),
                ("wake_events", "relay_round", "INTEGER NOT NULL DEFAULT 0"),
                ("token_ledger", "session_id", "TEXT NOT NULL DEFAULT ''"),
                ("token_ledger", "usage_kind", "TEXT NOT NULL DEFAULT 'legacy'"),
                ("token_ledger", "turn_id", "TEXT NOT NULL DEFAULT ''"),
                ("token_ledger", "source_ids", "TEXT NOT NULL DEFAULT '[]'"),
                ("codex_turn_owners", "relay_round", "INTEGER"),
                ("codex_turn_owners", "task_id", "TEXT NOT NULL DEFAULT ''"),
            ):
                if column not in {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_wake_dedup ON wake_events(room_id, target_agent, dedup_key)"
                " WHERE dedup_key <> ''"
            )
            existing_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(rooms)").fetchall()
            }
            migrations = [
                ("default_target", "TEXT NOT NULL DEFAULT 'antigravity'"),
                ("codex_model", "TEXT NOT NULL DEFAULT ''"),
                ("codex_effort", "TEXT NOT NULL DEFAULT ''"),
                ("codex_service_tier", "TEXT NOT NULL DEFAULT ''"),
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
                ("codex_engine", "TEXT NOT NULL DEFAULT 'app_server'"),
                ("codex_cli_session_id", "TEXT NOT NULL DEFAULT ''"),
                ("swarm_title", "TEXT NOT NULL DEFAULT ''"),
                ("swarm_enabled", "INTEGER NOT NULL DEFAULT 0"),
                ("swarm_max_workers", f"INTEGER NOT NULL DEFAULT {SWARM_DEFAULT_MAX_WORKERS}"),
                ("swarm_auto_monitor", "INTEGER NOT NULL DEFAULT 1"),
                ("swarm_auto_narrator", "INTEGER NOT NULL DEFAULT 1"),
                ("swarm_done", "INTEGER NOT NULL DEFAULT 0"),
                ("commander_generation", "INTEGER NOT NULL DEFAULT 0"),
                ("rewind_at_ms", "INTEGER NOT NULL DEFAULT 0"),
                ("maintenance_until_ms", "INTEGER NOT NULL DEFAULT 0"),
                ("swarm_step_confirm", "INTEGER NOT NULL DEFAULT 0"),
                ("swarm_commit_policy", "TEXT NOT NULL DEFAULT 'manual'"),
                ("swarm_commit_generation", "INTEGER NOT NULL DEFAULT 0"),
                ("maintenance_key", "TEXT NOT NULL DEFAULT ''"),
                ("swarm_blueprint_json", "TEXT NOT NULL DEFAULT ''"),
                ("tab_open", "INTEGER NOT NULL DEFAULT 1"),
                ("auto_mention_ag_on_codex_done", "INTEGER NOT NULL DEFAULT 0"),
                ("max_relay_hops", "INTEGER NOT NULL DEFAULT 8"),
                ("relay_hop_count", "INTEGER NOT NULL DEFAULT 0"),
                ("relay_round", "INTEGER NOT NULL DEFAULT 0"),
                ("worktree_base_repo", "TEXT NOT NULL DEFAULT ''"),
                ("worktree_branch", "TEXT NOT NULL DEFAULT ''"),
                ("commander", "TEXT NOT NULL DEFAULT ''"),
            ]
            for col_name, col_def in migrations:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE rooms ADD COLUMN {col_name} {col_def}")

            # The old schema did not distinguish an explicit 8 from the default 8.
            # Migrate once under BEGIN IMMEDIATE so that choosing 8 later stays sticky.
            if conn.execute("PRAGMA user_version").fetchone()[0] < 1:
                conn.execute(
                    "UPDATE rooms SET swarm_max_workers = ? WHERE swarm_max_workers = 8",
                    (SWARM_DEFAULT_MAX_WORKERS,),
                )
                conn.execute("PRAGMA user_version = 1")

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
                ("layout_mode", "TEXT NOT NULL DEFAULT 'auto'"),
                ("plan_expiry_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("swarm_global_blueprint_json", "TEXT NOT NULL DEFAULT ''"),
                ("dot_config_json", "TEXT NOT NULL DEFAULT ''"),
                ("gemini_config_json", "TEXT NOT NULL DEFAULT ''"),
                ("remote_mcp_config_json", "TEXT NOT NULL DEFAULT ''"),
            ):
                if col_name not in rt_cols:
                    conn.execute(f"ALTER TABLE runtime_state ADD COLUMN {col_name} {col_def}")
            conn.executescript(
                """
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS swarm_plans (
                    room_id TEXT NOT NULL, planner TEXT NOT NULL, plan_id TEXT NOT NULL UNIQUE,
                    request_json TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                    created_at_ms INTEGER NOT NULL, note TEXT NOT NULL DEFAULT '', PRIMARY KEY(room_id,planner)
                );
                CREATE TABLE IF NOT EXISTS swarm_work_sessions (
                    room_id TEXT NOT NULL, session_ref TEXT NOT NULL, PRIMARY KEY(room_id,session_ref)
                );
                CREATE TABLE IF NOT EXISTS swarm_reviews (
                    room_id TEXT NOT NULL, worker TEXT NOT NULL, verifier TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', head_sha TEXT NOT NULL DEFAULT '',
                    report_seq INTEGER NOT NULL DEFAULT 0, review_seq INTEGER NOT NULL DEFAULT 0,
                    attempt INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(room_id,worker)
                );
                CREATE TABLE IF NOT EXISTS terminal_leases (
                    room_id TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at_ms INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS swarm_approvals (
                    id TEXT PRIMARY KEY, room_id TEXT NOT NULL, action TEXT NOT NULL,
                    payload TEXT NOT NULL, binding TEXT NOT NULL, created_at_ms INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS swarm_approval_room ON swarm_approvals(room_id,created_at_ms);
                CREATE TABLE IF NOT EXISTS swarm_members (
                    room_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'worker',
                    vendor TEXT NOT NULL DEFAULT 'antigravity',
                    engine TEXT NOT NULL DEFAULT 'agy_cli',
                    model TEXT NOT NULL DEFAULT '',
                    effort TEXT NOT NULL DEFAULT '',
                    perm_mode TEXT NOT NULL DEFAULT 'full_access',
                    session_ref TEXT NOT NULL DEFAULT '',
                    workspace_mode TEXT NOT NULL DEFAULT 'inherit',
                    workspace_path TEXT NOT NULL DEFAULT '',
                    workspace_branch TEXT NOT NULL DEFAULT '',
                    base_commit TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL DEFAULT 'waiting',
                    brief TEXT NOT NULL DEFAULT '',
                    group_name TEXT NOT NULL DEFAULT '',
                    channels_json TEXT NOT NULL DEFAULT '["main"]',
                    parked_since_seq INTEGER NOT NULL DEFAULT 0,
                    parked_mentions_only INTEGER NOT NULL DEFAULT 1,
                    last_read_seq INTEGER NOT NULL DEFAULT 0,
                    last_post_seq INTEGER NOT NULL DEFAULT 0,
                    last_post_ms INTEGER NOT NULL DEFAULT 0,
                    active_started_ms INTEGER NOT NULL DEFAULT 0,
                    quota_error TEXT NOT NULL DEFAULT '',
                    last_error TEXT NOT NULL DEFAULT '',
                    retry_after_ms INTEGER NOT NULL DEFAULT 0,
                    created_at_ms INTEGER NOT NULL DEFAULT 0,
                    updated_at_ms INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (room_id, name)
                );
                CREATE INDEX IF NOT EXISTS idx_swarm_members_room_state
                    ON swarm_members(room_id, state);

                CREATE TABLE IF NOT EXISTS swarm_channels (
                    room_id TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    topic TEXT NOT NULL DEFAULT '',
                    creator TEXT NOT NULL DEFAULT 'coordinator',
                    archived INTEGER NOT NULL DEFAULT 0,
                    created_at_ms INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (room_id, channel)
                );

                CREATE TABLE IF NOT EXISTS swarm_board_posts (
                    room_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    channel TEXT NOT NULL DEFAULT 'main',
                    author TEXT NOT NULL,
                    mentions_json TEXT NOT NULL DEFAULT '[]',
                    text TEXT NOT NULL,
                    is_done INTEGER NOT NULL DEFAULT 0,
                    screenshots_json TEXT NOT NULL DEFAULT '[]',
                    ts_ms INTEGER NOT NULL,
                    PRIMARY KEY (room_id, seq)
                );
                CREATE INDEX IF NOT EXISTS idx_swarm_posts_room_chan
                    ON swarm_board_posts(room_id, channel, seq);

                CREATE TABLE IF NOT EXISTS swarm_pending_wakes (
                    room_id TEXT NOT NULL,
                    member_name TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    PRIMARY KEY (room_id, member_name, seq)
                );

                CREATE TABLE IF NOT EXISTS swarm_commands (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL,
                    member_name TEXT NOT NULL DEFAULT '',
                    action TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'running', 'done', 'failed')),
                    claimed_by INTEGER NOT NULL DEFAULT 0,
                    error TEXT NOT NULL DEFAULT '',
                    created_at_ms INTEGER NOT NULL,
                    updated_at_ms INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_swarm_commands_status_id ON swarm_commands(status, id);
                CREATE INDEX IF NOT EXISTS idx_swarm_commands_room_status ON swarm_commands(room_id, status);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_swarm_commands_dedup
                    ON swarm_commands(room_id, action, member_name, payload_json)
                    WHERE status IN ('pending', 'running') OR action = 'board_post';
                CREATE UNIQUE INDEX IF NOT EXISTS idx_swarm_commands_startup
                    ON swarm_commands(room_id, action, member_name)
                    WHERE action IN ('launch', 'wake_narrator');
                """
            )
            swarm_member_cols = {row["name"] for row in conn.execute("PRAGMA table_info(swarm_members)")}
            for col, definition in (
                ("last_error", "TEXT NOT NULL DEFAULT ''"),
                ("retry_after_ms", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if col not in swarm_member_cols:
                    conn.execute(f"ALTER TABLE swarm_members ADD COLUMN {col} {definition}")
            swarm_cmd_cols = {row["name"] for row in conn.execute("PRAGMA table_info(swarm_commands)")}
            if "result_json" not in swarm_cmd_cols:
                conn.execute("ALTER TABLE swarm_commands ADD COLUMN result_json TEXT NOT NULL DEFAULT ''")
            ts = now_ms()
            created_room = conn.execute(
                """
                INSERT OR IGNORE INTO rooms
                    (id, name, cwd, codex_thread_id, pipeline_mode, wake_mode,
                     default_target, ag_model, ag_orchestrate_mode, ag_perm_mode, ag_v2_migrated,
                     swarm_max_workers, claude_standby_until_ms, created_at_ms, updated_at_ms)
                VALUES (?, ?, ?, '', 'plan_then_exec', 'auto', 'antigravity', ?, 'auto_orchestrate', 'readonly_commander', 1, ?, 0, ?, ?)
                """,
                (DEFAULT_ROOM_ID, "默认协同频道", DEFAULT_CWD, DEFAULT_AG_MODEL, SWARM_DEFAULT_MAX_WORKERS, ts, ts),
            )
            if created_room.rowcount and DESKTOP_DEFAULTS:
                self._seed_global_helpers(conn, DEFAULT_ROOM_ID)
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
            "commander": (
                row["commander"]
                if "commander" in keys and row["commander"] in VALID_COMMANDERS
                else ""
            ),
            "codexModel": row["codex_model"] if "codex_model" in keys else "",
            "codexEffort": row["codex_effort"] if "codex_effort" in keys else "",
            "codexServiceTier": row["codex_service_tier"] if "codex_service_tier" in keys else "",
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
            "codexEngine": (
                row["codex_engine"]
                if "codex_engine" in keys and row["codex_engine"] in VALID_CODEX_ENGINES
                else "app_server"
            ),
            "codexCliSessionId": row["codex_cli_session_id"] if "codex_cli_session_id" in keys else "",
            "swarmTitle": row["swarm_title"] if "swarm_title" in keys else "",
            "commanderGeneration": row["commander_generation"],
            "rewindAtMs": row["rewind_at_ms"],
            "commitPolicy": row["swarm_commit_policy"] if "swarm_commit_policy" in keys else "manual",
            "commitGeneration": int(row["swarm_commit_generation"]) if "swarm_commit_generation" in keys else 0,
            "dispatchPolicy": ("step" if row["swarm_step_confirm"] else "critical" if row["ag_orchestrate_mode"]=="confirm_before_dispatch" else "auto"),
            "swarmEnabled": bool(row["swarm_enabled"]) if "swarm_enabled" in keys else False,
            "swarmMaxWorkers": (
                max(1, min(SWARM_MAX_WORKERS, int(row["swarm_max_workers"])))
                if "swarm_max_workers" in keys and row["swarm_max_workers"] else SWARM_DEFAULT_MAX_WORKERS
            ),
            "swarmAutoMonitor": bool(row["swarm_auto_monitor"]) if "swarm_auto_monitor" in keys else True,
            "swarmAutoNarrator": bool(row["swarm_auto_narrator"]) if "swarm_auto_narrator" in keys else True,
            "swarmDone": bool(row["swarm_done"]) if "swarm_done" in keys else False,
            "swarmBlueprintJson": row["swarm_blueprint_json"] if "swarm_blueprint_json" in keys else "",
            "tabOpen": bool(row["tab_open"]) if "tab_open" in keys else True,
            "autoMentionAgOnCodexDone": bool(row["auto_mention_ag_on_codex_done"]) if "auto_mention_ag_on_codex_done" in keys else False,
            "maxRelayHops": int(row["max_relay_hops"]) if "max_relay_hops" in keys else 8,
            "relayRound": int(row["relay_round"]),
            "relayHopCount": int(row["relay_hop_count"]) if "relay_hop_count" in keys else 0,
            "viewMode": row["view_mode"] if "view_mode" in keys else "collab",
            "timeZoneMode": row["time_zone_mode"] if "time_zone_mode" in keys and row["time_zone_mode"] else "utc8",
            "codexApprovalPolicy": row["codex_approval_policy"] if "codex_approval_policy" in keys else "",
            "codexSandbox": row["codex_sandbox"] if "codex_sandbox" in keys else "",
            "claudeStandbyUntilMs": row["claude_standby_until_ms"],
            "worktreeBaseRepo": row["worktree_base_repo"] if "worktree_base_repo" in keys else "",
            "worktreeBranch": row["worktree_branch"] if "worktree_branch" in keys else "",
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
            "relayRound": int(row["relay_round"]),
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

    @staticmethod
    def _seed_global_helpers(conn: sqlite3.Connection, room_id: str) -> None:
        if DESKTOP_DEFAULTS:
            conn.execute("""UPDATE rooms SET commander='codex',default_target='codex',pipeline_mode='free',ag_executor='auto',
                ag_engine='agy_cli',claude_engine='cli',codex_engine='cli',swarm_enabled=1,
                swarm_auto_narrator=0,swarm_auto_monitor=0,ag_orchestrate_mode='confirm_before_dispatch'
                WHERE id=?""",(room_id,))
        row = conn.execute("SELECT swarm_global_blueprint_json FROM runtime_state WHERE id=1").fetchone()
        if not row or not row[0]:
            return
        try:
            hp = sanitize_swarm_blueprint(json.loads(row[0]))["helpers"]
        except (ValueError, TypeError):
            return
        conn.execute("UPDATE rooms SET swarm_auto_monitor=?,swarm_auto_narrator=? WHERE id=?",
                     (int(hp.get("autoMonitor",True)),int(hp.get("autoNarrator",True)),room_id))

    def _get_or_create_room_row(
        self, conn: sqlite3.Connection, room_id: str, cwd: str | None = None,
    ) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
        if row is None:
            if conn.execute("SELECT 1 FROM deleted_rooms WHERE id = ?", (room_id,)).fetchone():
                raise ValueError(f"Room has been deleted: {room_id}")
            ts = now_ms()
            conn.execute(
                """
                INSERT INTO rooms
                    (id, name, cwd, codex_thread_id, pipeline_mode, wake_mode,
                     default_target, ag_model, ag_orchestrate_mode, ag_perm_mode, ag_v2_migrated,
                     swarm_max_workers, claude_standby_until_ms, created_at_ms, updated_at_ms)
                VALUES (?, ?, ?, '', 'plan_then_exec', 'auto', 'antigravity', ?, 'auto_orchestrate', 'readonly_commander', 1, ?, 0, ?, ?)
                """,
                (room_id, f"频道 {room_id}", cwd or DEFAULT_CWD, DEFAULT_AG_MODEL, SWARM_DEFAULT_MAX_WORKERS, ts, ts),
            )
            self._seed_global_helpers(conn,room_id)
            row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
        elif cwd and not row["cwd"]:
            conn.execute("UPDATE rooms SET cwd = ?, updated_at_ms = ? WHERE id = ?", (cwd, now_ms(), room_id))
            row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
        return row

    def get_or_create_room(self, room_id: str = DEFAULT_ROOM_ID, cwd: str | None = None) -> dict[str, Any]:
        rid = (room_id or DEFAULT_ROOM_ID).strip() or DEFAULT_ROOM_ID
        room = self.get_room(rid)
        if room is not None and (not cwd or room["cwd"]):
            return room
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            return self._row_to_room(self._get_or_create_room_row(conn, rid, cwd))

    def bind_started_codex_thread(
        self, room_id: str, previous_thread_id: str, new_thread_id: str, cwd: str,
    ) -> dict[str, Any]:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE rooms SET codex_thread_id = ?, cwd = ?, updated_at_ms = ? WHERE id = ? AND codex_thread_id = ?",
                (new_thread_id, cwd, now_ms(), room_id, previous_thread_id),
            )
            row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
            if row is None:
                raise ValueError(f"Room has been deleted: {room_id}")
            return self._row_to_room(row)

    def codex_mcp_room(self, thread_id: str, turn_id: str = "") -> str:
        """Resolve the calling thread, never the most recently viewed channel."""
        if not thread_id:
            raise PermissionError("蜂群工具调用缺少 Codex 线程身份。")
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT id FROM rooms WHERE codex_thread_id = ? LIMIT 2", (thread_id,),
            ).fetchall()
            owner = conn.execute(
                "SELECT room_id FROM codex_turn_owners WHERE thread_id = ? AND turn_id = ?",
                (thread_id, turn_id),
            ).fetchone() if turn_id else None
            if owner is not None:
                if owner["room_id"] and conn.execute(
                    "SELECT 1 FROM rooms WHERE id = ? AND codex_thread_id = ?", (owner["room_id"], thread_id),
                ).fetchone():
                    return str(owner["room_id"])
                raise PermissionError("Codex 轮次的频道绑定已失效。")
            if len(rows) != 1:
                raise PermissionError("Codex 线程尚未绑定频道或绑定不唯一。")
            return str(rows[0]["id"])

    def get_room(self, room_id: str) -> dict[str, Any] | None:
        with self._reading() as conn:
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

    def record_codex_turn_room(
        self, thread_id: str, turn_id: str, room_id: str, relay_round: int | None = None, task_id: str = "",
    ) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO codex_turn_owners (thread_id, turn_id, room_id, relay_round, task_id)
                VALUES (?, ?, ?, ?, ?)
                """,
                (thread_id, turn_id, room_id, relay_round, task_id),
            )

    def get_codex_turn_ownership(self, thread_id: str, turn_id: str) -> sqlite3.Row | None:
        with closing(self._connect()) as conn:
            return conn.execute(
                "SELECT room_id, relay_round, task_id FROM codex_turn_owners WHERE thread_id = ? AND turn_id = ?",
                (thread_id, turn_id),
            ).fetchone()

    def get_codex_turn_room(self, thread_id: str, turn_id: str) -> str | None:
        row = self.get_codex_turn_ownership(thread_id, turn_id)
        return str(row["room_id"]) if row is not None else None

    def find_room_by_ide_conversation(self, conv_id: str) -> dict[str, Any] | None:
        if not conv_id:
            return None
        with closing(self._connect()) as conn, conn:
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
            "worktree_base_repo": "worktree_base_repo",
            "worktreeBaseRepo": "worktree_base_repo",
            "worktree_branch": "worktree_branch",
            "worktreeBranch": "worktree_branch",
            "codex_thread_id": "codex_thread_id",
            "codexThreadId": "codex_thread_id",
            "pipeline_mode": "pipeline_mode",
            "pipelineMode": "pipeline_mode",
            "wake_mode": "wake_mode",
            "wakeMode": "wake_mode",
            "default_target": "default_target",
            "defaultTarget": "default_target",
            "commander": "commander",
            "codex_model": "codex_model",
            "codexModel": "codex_model",
            "codex_effort": "codex_effort",
            "codexEffort": "codex_effort",
            "codex_service_tier": "codex_service_tier",
            "codexServiceTier": "codex_service_tier",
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
            "codex_engine": "codex_engine",
            "codexEngine": "codex_engine",
            "codex_cli_session_id": "codex_cli_session_id",
            "codexCliSessionId": "codex_cli_session_id",
            "swarm_title": "swarm_title",
            "swarmTitle": "swarm_title",
            "swarm_enabled": "swarm_enabled",
            "swarmEnabled": "swarm_enabled",
            "swarm_max_workers": "swarm_max_workers",
            "swarmMaxWorkers": "swarm_max_workers",
            "swarm_auto_monitor": "swarm_auto_monitor",
            "swarmAutoMonitor": "swarm_auto_monitor",
            "swarm_auto_narrator": "swarm_auto_narrator",
            "swarmAutoNarrator": "swarm_auto_narrator",
            "swarm_done": "swarm_done",
            "swarmDone": "swarm_done",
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
            if col == "commander":
                val = str(val or "").strip().lower()
                if val and val not in VALID_COMMANDERS:
                    raise ValueError(f"Invalid commander: {val!r}")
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
            if col == "codex_service_tier":
                val = str(val).strip().lower()
                if val not in VALID_CODEX_SERVICE_TIERS:
                    raise ValueError(f"Invalid codexServiceTier: {val!r}")
            if col == "codex_engine" and val not in VALID_CODEX_ENGINES:
                raise ValueError(f"Invalid codexEngine: {val!r}")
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
            if col in ("tab_open", "auto_mention_ag_on_codex_done", "swarm_enabled", "swarm_auto_monitor", "swarm_auto_narrator", "swarm_done"):
                val = 1 if bool(val) else 0
            if col in ("max_relay_hops", "relay_hop_count"):
                val = max(0, int(val))
            if col == "swarm_max_workers":
                val = max(1, min(SWARM_MAX_WORKERS, int(val)))
            if col in (
                "codex_model",
                "claude_model",
                "claude_effort",
                "codex_approval_policy",
                "codex_sandbox",
                "ag_conversation_id",
                "ag_ide_conversation_id",
                "claude_cli_session_id",
                "codex_cli_session_id",
                "swarm_title",
            ):
                val = str(val).strip()
            if col=="ag_orchestrate_mode" and val=="auto_orchestrate":
                updates.append("swarm_step_confirm = 0")
            updates.append(f"{col} = ?")
            values.append(val)
        ts = now_ms()
        tracks_ide_binding = "ag_ide_conversation_id = ?" in updates or "ag_engine = ?" in updates
        with closing(self._connect()) as conn, conn:
            previous = None
            tracks_swarm = "swarm_done = ?" in updates or "swarm_enabled = ?" in updates
            if tracks_ide_binding or tracks_swarm or "commander = ?" in updates or "cwd = ?" in updates:
                conn.execute("BEGIN IMMEDIATE")
                previous = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
            if updates:
                updates.append("updated_at_ms = ?")
                conn.execute(f"UPDATE rooms SET {', '.join(updates)} WHERE id = ?", (*values, ts, room_id))
            row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
            if previous and row and (previous["commander"] != row["commander"] or previous["cwd"] != row["cwd"]):
                conn.execute("UPDATE rooms SET commander_generation=commander_generation+1 WHERE id=?", (room_id,))
                conn.execute("DELETE FROM swarm_approvals WHERE room_id=?", (room_id,))
                row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
            if previous and row and (
                previous["ag_ide_conversation_id"] != row["ag_ide_conversation_id"]
                or previous["ag_engine"] != row["ag_engine"]
            ):
                conn.execute(
                    """
                    UPDATE wake_events SET status = 'superseded', updated_at_ms = ?
                    WHERE room_id = ? AND target_agent = 'antigravity'
                      AND status IN ('queued', 'paused_hop_limit', 'dispatching_ide', 'awaiting_ide_host', 'claimed', 'failed', 'deferred_ag')
                      AND (target_ide_conversation_id != '' OR ? = 'ide_chat'
                           OR status IN ('dispatching_ide', 'awaiting_ide_host', 'claimed', 'failed', 'deferred_ag'))
                    """,
                    (ts, room_id, previous["ag_engine"]),
                )
            if row is None:
                raise ValueError(f"Room has been deleted: {room_id}")
            if tracks_swarm and (row["swarm_done"] or not row["swarm_enabled"]):
                self._discard_swarm_wakes(conn, room_id)
            result_room = self._row_to_room(row)
        if "commander = ?" in updates and result_room.get("commander") in VALID_COMMANDERS:
            try:
                self.sync_swarm_coordinator_vendor(
                    room_id, str(result_room["commander"]), announce_handoff=True
                )
            except Exception:
                pass
        return result_room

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
        with self._reading() as conn:
            rows = conn.execute("SELECT * FROM rooms ORDER BY created_at_ms ASC, id ASC").fetchall()
            return [self._row_to_room(r) for r in rows]

    def set_room_tab_open(self, room_id: str, tab_open: bool) -> list[dict[str, Any]]:
        self.get_or_create_room(room_id)
        ts = now_ms()
        with closing(self._connect()) as conn, conn:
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
        """Aggregate the latest message and task states for each room."""
        approval_states = (
            "awaiting_approval",
            "awaiting_approval_ag",
            "awaiting_dispatch_approval",
            "awaiting_director_approval",
        )
        approval_params = ", ".join("?" for _ in approval_states)
        out: dict[str, dict[str, Any]] = {}
        with self._reading() as conn:
            for r in conn.execute("SELECT id FROM rooms").fetchall():
                out[r["id"]] = {
                    "latestSeq": 0,
                    "hasPendingTask": False,
                    "hasActiveClaude": False,
                    "activeClaudeStartedAtMs": 0,
                    "hasPendingApproval": False,
                }
            # One lightweight query for background channel indicators. Never fetch briefs,
            # review history or worktree status just to paint a tab.
            for meta in out.values():
                meta["swarmSignals"] = []
            for row in conn.execute("""
                SELECT room_id, name, role, vendor, state, active_started_ms, updated_at_ms, quota_error, last_error
                FROM swarm_members WHERE state != 'killed'
                  AND (state='working' OR quota_error != '' OR last_error != '')
            """):
                meta = out.get(row["room_id"])
                if meta is not None:
                    meta["swarmSignals"].append({
                        "name": row["name"], "role": row["role"], "vendor": row["vendor"],
                        "state": row["state"], "activeStartedMs": row["active_started_ms"],
                        "updatedAtMs": row["updated_at_ms"], "quotaError": row["quota_error"],
                        "lastError": row["last_error"],
                    })
            for r in conn.execute("SELECT room_id, MAX(seq) AS max_seq FROM messages GROUP BY room_id").fetchall():
                rid = r["room_id"]
                if rid in out:
                    out[rid]["latestSeq"] = int(r["max_seq"] or 0)
            for r in conn.execute(
                f"""
                SELECT room_id, target, status, handoff_status, updated_at_ms
                FROM tasks
                WHERE status IN ('pending', 'in_progress')
                   OR status IN ({approval_params})
                   OR handoff_status IN ({approval_params})
                """,
                (*approval_states, *approval_states),
            ):
                room_meta = out.get(r["room_id"])
                if room_meta is None:
                    continue
                if r["status"] in approval_states or r["handoff_status"] in approval_states:
                    room_meta["hasPendingApproval"] = True
                elif r["status"] == "pending":
                    room_meta["hasPendingTask"] = True
                elif r["target"] == "claude" and r["status"] == "in_progress":
                    room_meta["hasActiveClaude"] = True
                    # Claiming the task sets updated_at_ms as it enters in_progress.
                    started_ms = int(r["updated_at_ms"] or 0)
                    prev_ms = room_meta["activeClaudeStartedAtMs"]
                    if started_ms > 0 and (prev_ms == 0 or started_ms < prev_ms):
                        room_meta["activeClaudeStartedAtMs"] = started_ms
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
        view_mode: str | None = None,
    ) -> dict[str, Any]:
        base = self.get_or_create_room(base_room_id)
        if view_mode is not None and view_mode not in VALID_VIEW_MODES:
            raise ValueError(f"Invalid viewMode: {view_mode!r}")
        new_id = f"room_{uuid.uuid4().hex[:8]}"
        room_name = name.strip() or f"协同频道 {time.strftime('%m-%d %H:%M')}"
        room_cwd = (cwd or "").strip() or base.get("cwd") or DEFAULT_CWD
        eff_engine = ag_engine if ag_engine in VALID_AG_ENGINES else (base.get("agEngine") or "ide_chat")
        ts = now_ms()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO rooms
                    (id, name, cwd, codex_thread_id, pipeline_mode, wake_mode,
                     default_target, codex_model, codex_effort, claude_model, claude_effort,
                     ag_conversation_id, ag_model, ag_effort, ag_orchestrate_mode, ag_perm_mode,
                     ag_context_tokens, ag_v2_migrated, ag_engine, ag_ide_conversation_id,
                     ag_executor, claude_engine, claude_perm_mode, claude_cli_session_id,
                     view_mode, time_zone_mode, codex_approval_policy, codex_sandbox,
                     swarm_max_workers, claude_standby_until_ms, created_at_ms, updated_at_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 1, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, 0, ?, ?)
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
                    view_mode or "collab",
                    base.get("timeZoneMode") or "utc8",
                    base.get("codexApprovalPolicy") or "",
                    base.get("codexSandbox") or "",
                    SWARM_DEFAULT_MAX_WORKERS,
                    ts,
                    ts,
                ),
            )
            self._seed_global_helpers(conn,new_id)
            row = conn.execute("SELECT * FROM rooms WHERE id = ?", (new_id,)).fetchone()
            return self._row_to_room(row)

    def rename_room(self, room_id: str, new_name: str) -> dict[str, Any]:
        clean = (new_name or "").strip()
        if not clean:
            raise ValueError("Room name cannot be empty")
        self.get_or_create_room(room_id)
        ts = now_ms()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE rooms SET name = ?, updated_at_ms = ? WHERE id = ?",
                (clean[:80], ts, room_id),
            )
            row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
            return self._row_to_room(row)

    def _swarm_binding(self, conn: sqlite3.Connection, room_id: str) -> tuple[dict[str, Any], str]:
        row = conn.execute("SELECT * FROM rooms WHERE id=?", (room_id,)).fetchone()
        if not row:
            raise ValueError("频道不存在或已删除。")
        if row["maintenance_until_ms"] > now_ms():
            raise ValueError("频道正在回退或删除，暂时不能派发。")
        room = self._row_to_room(row)
        keys = ("cwd", "dispatchPolicy", "commanderGeneration", "agOrchestrateMode", "agEngine", "agIdeConversationId",
                "agPermMode", "claudePermMode", "codexSandbox", "codexApprovalPolicy", "swarmMaxWorkers",
                "swarmAutoMonitor", "swarmAutoNarrator", "swarmBlueprintJson", "rewindAtMs")
        ctx = {k: room.get(k) for k in keys}
        ctx["owner"] = room_roles(room)[0]
        if not ctx["swarmBlueprintJson"]:
            ctx["global"] = conn.execute("SELECT swarm_global_blueprint_json FROM runtime_state WHERE id=1").fetchone()[0]
        # resolve_room_swarm_blueprint overrides these two legacy copies with
        # the room switches. Saving an unchanged effective blueprint must not
        # invalidate the planner's reply or an existing approval.
        key = "swarmBlueprintJson" if ctx["swarmBlueprintJson"] else "global"
        if ctx[key]:
            try:
                bp = json.loads(ctx[key])
            except (TypeError, ValueError):
                bp = None
            if isinstance(bp, dict) and isinstance(bp.get("helpers"), dict):
                bp["helpers"].update(autoMonitor=room["swarmAutoMonitor"], autoNarrator=room["swarmAutoNarrator"])
                ctx[key] = json.dumps(bp, ensure_ascii=False)
        return room, json.dumps(ctx, sort_keys=True)

    def request_swarm_approval(self, room_id: str, action: str, args: dict[str, Any], *,
                               require_confirmation: bool = False) -> dict[str, Any] | None:
        if action not in ("add", "kickoff", "native_swarm", "retry", "merge"):
            raise ValueError("不是可审批的蜂群操作。")
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            room, binding = self._swarm_binding(conn, room_id)
            automatic = not require_confirmation and action != "merge" and room["agOrchestrateMode"] == "auto_orchestrate"
            allowed = ("_planId", "council", "goal", "title", "name", "brief", "role", "vendor", "model", "effort", "permMode",
                       "workspace", "channels", "tasks", "n", "forceDirect", "fork", "acceptanceCriteria")
            data = {k: args[k] for k in allowed if k in args}
            if action == "merge":
                # Only the internal snapshot may populate this card. An MCP caller cannot supply a ref or path.
                plan = args["mergePlan"]
                if not plan["entries"] or any(plan[k] != room[k] for k in ("cwd", "commanderGeneration", "relayRound")) or plan["roomId"] != room_id:
                    raise ValueError("频道、总指挥或工作区已改变，请重新核对合入名单。")
                data = {"mergePlan": plan}
            if "n" in data and data["n"] is not None:
                data["n"] = int(data["n"])
                if not 1 <= data["n"] <= SWARM_MAX_WORKERS:
                    raise ValueError("人数超出范围。")
            if data.get("tasks") is not None and (not isinstance(data["tasks"], list)
                    or len(data["tasks"]) > SWARM_MAX_WORKERS or not all(isinstance(v,str) for v in data["tasks"])):
                raise ValueError("无效的分工清单。")
            encoded = json.dumps(data, ensure_ascii=False, sort_keys=True)
            ts = now_ms()
            conn.execute("DELETE FROM swarm_approvals WHERE room_id=? AND (binding!=? OR created_at_ms<?)",
                         (room_id, binding, ts - 86400000))
            old = conn.execute("SELECT id FROM swarm_approvals WHERE room_id=? AND action=? AND payload=?",
                               (room_id, action, encoded)).fetchone()
            # A retry of an unchanged pre-switch request must return its card,
            # never start it a second time under the new automatic policy.
            if automatic and not old:
                return None
            item = old[0] if old else uuid.uuid4().hex
            if not old:
                conn.execute("INSERT INTO swarm_approvals VALUES (?,?,?,?,?,?)",
                             (item, room_id, action, encoded, binding, ts))
                conn.execute("UPDATE rooms SET updated_at_ms=? WHERE id=?", (ts,room_id))
        return {"ok": True, "queued": True, "phase": "awaiting_approval", "approvalId": item}

    def swarm_approval_rooms(self) -> set[str]:
        with self._reading() as conn:
            return {row[0] for row in conn.execute(
                "SELECT DISTINCT room_id FROM swarm_approvals WHERE created_at_ms>=?", (now_ms()-86400000,))}

    def pending_swarm_approvals(self, room_id: str) -> list[dict[str, Any]]:
        with self._reading() as conn:
            rows = conn.execute("""SELECT * FROM swarm_approvals WHERE room_id=? AND created_at_ms>=?
                                    ORDER BY created_at_ms""", (room_id, now_ms()-86400000)).fetchall()
            if not rows:
                return []
            room, binding = self._swarm_binding(conn, room_id)
        from swarm_flow import reviewer_plan, worker_readonly as _worker_readonly
        bp = self.resolve_room_swarm_blueprint(room_id)["effective"]
        roster = self.list_swarm_members(room_id, ensure=False)
        result = []
        for row in rows:
            if row["binding"] != binding:
                continue
            d = json.loads(row["payload"])
            tasks = d.get("tasks") or []
            action = row["action"]
            if action == "merge":
                plan = d["mergePlan"]
                result.append({"id": row["id"], "action": action, "createdAtMs": row["created_at_ms"],
                               "commander": room_roles(room)[0], "cwd": room["cwd"],
                               "targetBranch": plan["targetBranch"], "targetHead": plan["targetHead"],
                               "mergeMode": plan["mergeMode"],
                               "entries": [{k: e[k] for k in ("name", "branch", "headSha", "unmergedCount", "reviewer",
                                                              "reviewSeq", "reviewTicket", "diffStat")} for e in plan["entries"]]})
                continue
            role = d.get("role") or "worker"
            slot = "verifier" if role == "verifier" else "helpers" if role in ("monitor","narrator") else "implementer"
            defaults = bp.get(slot) or {}
            num = len(tasks) or d.get("n") or (defaults.get("count", 1) if action == "kickoff" else 1)
            base = str(d.get("name") or ("AG" if action == "native_swarm" else "impl"))
            reviewers, warning = [], ""
            if action == "kickoff":
                used = {m["name"] for m in roster}
                index = 1
                while base in used or f"{base}-1" in used:
                    index += 1
                    base = f"impl{index}"
                if bp.get("verifier",{}).get("enabled"):
                    reviewers, _, warning = reviewer_plan(room, roster, num)
            if action == "retry":
                defaults = next((m for m in roster if m["name"] == base), {})
                role = defaults.get("role") or role
            settings = {**defaults, **{k:v for k,v in d.items() if v not in ("",None)}}
            vendor = str(settings.get("vendor") or "antigravity")
            if action == "native_swarm":
                settings.update(vendor="antigravity", workspace="native", permMode="native", model="")
            elif _worker_readonly(role, str(settings.get("permMode") or "full_access"), vendor, room):
                settings["permMode"] = "readonly_plan"
            names = [base] if num == 1 and not tasks else [f"{base}-{i+1}" for i in range(min(num, SWARM_MAX_WORKERS))]
            result.append({**{k:v for k,v in settings.items() if not k.startswith("_")}, "names": names, "id": row["id"], "action": action, "n": num,
                           "reviewers": reviewers, "warning": warning,
                           "goal": d.get("goal") or d.get("brief") or d.get("name") or "",
                           "tasks": tasks, "createdAtMs": row["created_at_ms"], "cwd": room["cwd"],
                           "commander": room_roles(room)[0], "acceptanceCriteria": d.get("acceptanceCriteria") or ""})
        return result

    def take_swarm_approval(self, room_id: str, item: str, *, approve: bool) -> dict[str, Any]:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM swarm_approvals WHERE id=? AND room_id=?", (item, room_id)).fetchone()
            if not row:
                raise ValueError("审批不存在、已处理或不属于当前频道。")
            _, binding = self._swarm_binding(conn, room_id)
            if approve and (row["binding"] != binding or row["created_at_ms"] < now_ms()-86400000):
                raise ValueError("派发条件已更改或审批已过期，请重新申请。")
            payload = json.loads(row["payload"])
            if row["action"]=="turn":
                from turn_control import resolve_turn
                resolve_turn(conn,room_id,payload,approve)
            if payload.get("_planId"):
                changed = conn.execute("""UPDATE swarm_plans SET status=? WHERE room_id=? AND plan_id=?
                                          AND status='awaiting_approval'""",
                                       ("approved" if approve else "rejected", room_id, payload["_planId"])).rowcount
                if approve and not changed:
                    raise ValueError("该会议已被更新或终止，请刷新审批清单。")
            conn.execute("DELETE FROM swarm_approvals WHERE id=?", (item,))
            conn.execute("UPDATE rooms SET updated_at_ms=? WHERE id=?", (now_ms(),room_id))
            return {**payload, "roomId": room_id, "action": row["action"]}

    def terminal_rooms(self) -> set[str]:
        with closing(self._connect()) as conn:
            return {r[0] for r in conn.execute("SELECT room_id FROM terminal_leases WHERE expires_at_ms>?", (now_ms(),))}

    def reserve_terminal(self, rid: str, cwd: str, owner: str) -> None:
        # One live console per room. Other bridge processes share this guard.
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            ts = now_ms()
            row = conn.execute("SELECT cwd,maintenance_until_ms FROM rooms WHERE id=?", (rid,)).fetchone()
            if not row or row["cwd"] != cwd or row["maintenance_until_ms"] > ts:
                raise ValueError("工作区已变更或频道正在维护，暂时无法打开终端。")
            conn.execute("DELETE FROM terminal_leases WHERE expires_at_ms<=?", (ts,))
            if not conn.execute("INSERT OR IGNORE INTO terminal_leases VALUES(?,?,?)", (rid, owner, ts+120000)).rowcount:
                raise ValueError("另一后台已打开本频道终端。请在原窗口结束，或等待已退出的后台释放占用。")

    def renew_terminal(self, rid: str, owner: str) -> bool:
        with closing(self._connect()) as conn, conn:
            return bool(conn.execute("""UPDATE terminal_leases SET expires_at_ms=? WHERE room_id=? AND owner=?
                AND EXISTS(SELECT 1 FROM rooms WHERE id=? AND maintenance_until_ms<=?)""",
                (now_ms()+120000, rid, owner, rid, now_ms())).rowcount)

    def release_terminal(self, rid: str, owner: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM terminal_leases WHERE room_id=? AND owner=?", (rid, owner))

    @staticmethod
    def _require_idle(conn: sqlite3.Connection, rid: str) -> None:
        if conn.execute("SELECT 1 FROM terminal_leases WHERE room_id=? AND expires_at_ms>?", (rid, now_ms())).fetchone():
            raise ValueError("本频道仍有本地终端，请确认程序已完成，点「结束终端」后再试。")
        if (conn.execute("SELECT 1 FROM swarm_members WHERE room_id=? AND state='working' LIMIT 1",(rid,)).fetchone()
                or conn.execute("SELECT 1 FROM tasks WHERE room_id=? AND status IN ('in_progress','running') LIMIT 1",(rid,)).fetchone()
                or conn.execute("SELECT 1 FROM swarm_commands WHERE room_id=? AND status='running' LIMIT 1",(rid,)).fetchone()):
            raise ValueError("该频道有任务正在运行，请先停止或等其完成。")

    @contextmanager
    def room_maintenance(self, rid: str):
        token = uuid.uuid4().hex
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_idle(conn, rid)
            if not conn.execute("""UPDATE rooms SET maintenance_key=?,maintenance_until_ms=?
                                  WHERE id=? AND maintenance_until_ms<=?""",
                                (token, now_ms()+1800000, rid, now_ms())).rowcount:
                raise ValueError("频道不存在或已有回退或删除操作在处理。")
        try:
            yield
        finally:
            with closing(self._connect()) as conn, conn:
                conn.execute("UPDATE rooms SET maintenance_key='',maintenance_until_ms=0 WHERE id=? AND maintenance_key=?",
                             (rid, token))

    def clear_room_messages(self, room_id: str) -> int:
        self.get_or_create_room(room_id)
        with closing(self._connect()) as conn, conn:
            cur = conn.execute("DELETE FROM messages WHERE room_id = ?", (room_id,))
            conn.execute("UPDATE rooms SET updated_at_ms = ? WHERE id = ?", (now_ms(), room_id))
            return int(cur.rowcount or 0)

    def delete_room(self, room_id: str) -> str:
        rid = (room_id or DEFAULT_ROOM_ID).strip() or DEFAULT_ROOM_ID
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_idle(conn, rid)
            conn.execute("DELETE FROM terminal_leases WHERE room_id=?", (rid,))
            self._cancel_queued_wakes(conn, rid, now_ms())
            conn.execute(
                "UPDATE swarm_commands SET status = 'failed', error = 'Room deleted', updated_at_ms = ? "
                "WHERE room_id = ? AND status = 'pending'",
                (now_ms(), rid),
            )
            self._discard_swarm_wakes(conn, rid)
            for table in ("swarm_work_sessions","swarm_reviews","swarm_members","swarm_board_posts","swarm_channels","swarm_commands",
                          "wake_events","codex_turn_owners","checkpoints"):
                conn.execute(f"DELETE FROM {table} WHERE room_id=?", (rid,))
            conn.execute("DELETE FROM messages WHERE room_id = ?", (rid,))
            conn.execute("DELETE FROM tasks WHERE room_id = ?", (rid,))
            if rid == DEFAULT_ROOM_ID:
                conn.execute(
                    "UPDATE rooms SET name = ?, updated_at_ms = ? WHERE id = ?",
                    ("默认协同频道", now_ms(), rid),
                )
            else:
                conn.execute("INSERT OR IGNORE INTO deleted_rooms(id) VALUES (?)", (rid,))
                conn.execute("DELETE FROM rooms WHERE id = ?", (rid,))
        return DEFAULT_ROOM_ID

    def delete_room_for_test(self, room_id: str) -> None:
        if not room_id or room_id == DEFAULT_ROOM_ID:
            return
        self.delete_room(room_id)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM token_ledger WHERE room_id = ?", (room_id,))
            conn.execute("DELETE FROM ag_sessions WHERE room_id = ?", (room_id,))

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
        with closing(self._connect()) as conn, conn:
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
        with self._reading() as conn:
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

    @staticmethod
    def _sanitize_plan_expiry(raw: Any) -> dict[str, str]:
        if not isinstance(raw, dict):
            return {}
        out: dict[str, str] = {}
        for key in ("ag", "claude", "codex"):
            val = raw.get(key)
            if not isinstance(val, str):
                continue
            clean = val.strip()
            if len(clean) == 10 and clean[4] == "-" and clean[7] == "-":
                y, m, d = clean[:4], clean[5:7], clean[8:10]
                if y.isdigit() and m.isdigit() and d.isdigit() and 1 <= int(m) <= 12 and 1 <= int(d) <= 31:
                    out[key] = clean
        return out

    def _read_ui_prefs(self, conn: sqlite3.Connection) -> dict[str, Any]:
        row = conn.execute(
            "SELECT persona_style, persona_watermark, plan_expiry_json, layout_mode FROM runtime_state WHERE id = 1"
        ).fetchone()
        if row is None:
            return {"personaStyle": "anime", "personaWatermark": True, "planExpiry": {}, "layoutMode": "auto"}
        st = str(row["persona_style"] or "anime").strip().lower()
        if st not in ("anime", "minimal"):
            st = "anime"
        wm = bool(int(row["persona_watermark"]) if row["persona_watermark"] is not None else 1)
        layout = row["layout_mode"]
        try:
            plan_exp = self._sanitize_plan_expiry(json.loads(row["plan_expiry_json"] or "{}"))
        except (TypeError, ValueError):
            plan_exp = {}
        return {
            "personaStyle": st, "personaWatermark": wm, "planExpiry": plan_exp,
            "layoutMode": layout if layout in VALID_LAYOUT_MODES else "auto",
        }

    def get_ui_prefs(self) -> dict[str, Any]:
        with self._reading() as conn:
            return self._read_ui_prefs(conn)

    def get_global_swarm_blueprint(self) -> dict[str, Any]:
        with self._reading() as conn:
            row = conn.execute(
                "SELECT swarm_global_blueprint_json FROM runtime_state WHERE id = 1"
            ).fetchone()
            raw_str = str(row["swarm_global_blueprint_json"] or "") if row is not None and "swarm_global_blueprint_json" in row.keys() else ""
            if not raw_str.strip():
                return sanitize_swarm_blueprint(None)
            try:
                parsed = json.loads(raw_str)
            except Exception:
                parsed = None
            return sanitize_swarm_blueprint(parsed)

    def set_global_swarm_blueprint(self, raw: dict[str, Any]) -> dict[str, Any]:
        cur = self.get_global_swarm_blueprint()
        cleaned = sanitize_swarm_blueprint(raw, fallback=cur)
        payload = json.dumps(cleaned, ensure_ascii=False)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            hp = cleaned["helpers"]
            for col, key in (("swarm_auto_monitor","autoMonitor"), ("swarm_auto_narrator","autoNarrator")):
                conn.execute(f"UPDATE rooms SET {col}=? WHERE swarm_blueprint_json='' AND {col}=?",
                             (int(hp[key]),int(cur["helpers"][key])))
            conn.execute(
                "UPDATE runtime_state SET swarm_global_blueprint_json = ? WHERE id = 1",
                (payload,),
            )
        return cleaned

    def get_dot_config(self) -> dict[str, Any]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT dot_config_json FROM runtime_state WHERE id = 1"
            ).fetchone()
            raw_str = str(row["dot_config_json"] or "") if row is not None and "dot_config_json" in row.keys() else ""
            if not raw_str.strip():
                return {}
            try:
                parsed = json.loads(raw_str)
                return parsed if isinstance(parsed, dict) else {}
            except Exception:
                return {}

    def set_dot_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(updates, dict):
            return self.get_dot_config()
        allowed_keys = {
            "enabled",
            "autoRenew",
            "autoWakeCommander",
            "bridgeUrl",
            "publicUrl",
            "apiKey",
            "channel",
            "consumerId",
            "sshTarget",
            "sshKeyPath",
            "defaultPushRoomId",
            "bridgeTomlPath",
        }
        cur = self.get_dot_config()
        for k, v in updates.items():
            if k not in allowed_keys or v is None:
                continue
            if k in ("enabled", "autoRenew", "autoWakeCommander"):
                cur[k] = bool(v)
            else:
                cur[k] = str(v).strip()
        payload = json.dumps(cur, ensure_ascii=False)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE runtime_state SET dot_config_json = ? WHERE id = 1",
                (payload,),
            )
        return cur

    def get_gemini_config(self) -> dict[str, Any]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT gemini_config_json FROM runtime_state WHERE id = 1"
            ).fetchone()
            raw_str = str(row["gemini_config_json"] or "") if row is not None and "gemini_config_json" in row.keys() else ""
            if not raw_str.strip():
                return {}
            try:
                parsed = json.loads(raw_str)
                return parsed if isinstance(parsed, dict) else {}
            except Exception:
                return {}

    def set_gemini_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(updates, dict):
            return self.get_gemini_config()
        allowed_keys = {
            "enabled", "cdpPort", "profileDir", "browserPath", "appUrl",
            "headlessMode", "model", "thinkingLevel", "roomChatUrls", "roomLastContextSeq",
        }
        cur = self.get_gemini_config()
        for k, v in updates.items():
            if k not in allowed_keys or v is None:
                continue
            if k in ("enabled", "headlessMode"):
                cur[k] = bool(v)
            elif k == "cdpPort":
                try:
                    cur[k] = max(1024, min(65535, int(v)))
                except Exception:
                    continue
            elif k == "roomChatUrls" and isinstance(v, dict):
                cleaned: dict[str, str] = {}
                for rk, rv in v.items():
                    rks = str(rk or "").strip()
                    rvs = str(rv or "").strip()
                    if rks and rvs:
                        cleaned[rks] = rvs
                cur[k] = cleaned
            elif k == "roomLastContextSeq" and isinstance(v, dict):
                cleaned_seq: dict[str, int] = {}
                for rk, rv in v.items():
                    rks = str(rk or "").strip()
                    try:
                        iv = int(rv)
                    except Exception:
                        continue
                    if rks and iv >= 0:
                        cleaned_seq[rks] = iv
                cur[k] = cleaned_seq
            else:
                cur[k] = str(v).strip()
        payload = json.dumps(cur, ensure_ascii=False)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE runtime_state SET gemini_config_json = ? WHERE id = 1",
                (payload,),
            )
        return cur

    def get_remote_mcp_config(self) -> dict[str, Any]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT remote_mcp_config_json FROM runtime_state WHERE id = 1"
            ).fetchone()
            raw_str = str(row["remote_mcp_config_json"] or "") if row is not None and "remote_mcp_config_json" in row.keys() else ""
            if not raw_str.strip():
                return {}
            try:
                parsed = json.loads(raw_str)
                return parsed if isinstance(parsed, dict) else {}
            except Exception:
                return {}

    def set_remote_mcp_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(updates, dict):
            return self.get_remote_mcp_config()
        allowed_keys = {
            "enabled",
            "publicUrl",
            "port",
            "permissionLevel",
            "strictApprovals",
            "emergencyStop",
            "workspaceRoot",
            "deskuseExePath",
        }
        valid_perms = {"collab_only", "collab_readonly", "collab_workspace", "full_computer_use"}
        cur = self.get_remote_mcp_config()
        for k, v in updates.items():
            if k not in allowed_keys or v is None:
                continue
            if k in ("enabled", "strictApprovals", "emergencyStop"):
                cur[k] = bool(v)
            elif k == "port":
                try:
                    cur[k] = max(1024, min(65535, int(v)))
                except Exception:
                    continue
            elif k == "permissionLevel":
                sv = str(v).strip()
                if sv in valid_perms:
                    cur[k] = sv
            else:
                cur[k] = str(v).strip()
        payload = json.dumps(cur, ensure_ascii=False)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE runtime_state SET remote_mcp_config_json = ? WHERE id = 1",
                (payload,),
            )
        return cur

    def resolve_room_swarm_blueprint(self, room_id: str = DEFAULT_ROOM_ID) -> dict[str, Any]:
        room = self.get_or_create_room(room_id)
        global_bp = self.get_global_swarm_blueprint()
        raw_room = str(room.get("swarmBlueprintJson") or "").strip()
        use_global = not bool(raw_room)
        room_override: dict[str, Any] | None = None
        if raw_room:
            try:
                room_override = sanitize_swarm_blueprint(json.loads(raw_room), fallback=global_bp)
            except Exception:
                room_override = None
                use_global = True
        effective = json.loads(json.dumps(global_bp if use_global or room_override is None else room_override))
        # These two switches are editable independently from the blueprint.
        effective["helpers"].update(autoMonitor=room["swarmAutoMonitor"], autoNarrator=room["swarmAutoNarrator"])
        presets_meta = [
            {"id": k, "label": v["label"], "desc": v["desc"]}
            for k, v in SWARM_BLUEPRINT_PRESETS.items()
        ]
        return {
            "useGlobal": use_global,
            "effective": effective,
            "global": global_bp,
            "roomOverride": room_override,
            "presets": presets_meta,
            "summary": format_swarm_blueprint_summary(effective, str(room.get("agOrchestrateMode") or "auto_orchestrate")),
        }

    def set_room_swarm_blueprint(
        self,
        room_id: str,
        raw: dict[str, Any] | None = None,
        *,
        save_as_global: bool = False,
        reset_to_global: bool = False,
    ) -> dict[str, Any]:
        self.get_or_create_room(room_id)
        ts = now_ms()
        if reset_to_global:
            global_bp = self.get_global_swarm_blueprint()
            hp = global_bp.get("helpers") or {}
            with closing(self._connect()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE rooms
                    SET swarm_blueprint_json = '',
                        swarm_auto_monitor = ?,
                        swarm_auto_narrator = ?,
                        updated_at_ms = ?
                    WHERE id = ?
                    """,
                    (
                        1 if hp.get("autoMonitor", True) else 0,
                        1 if hp.get("autoNarrator", True) else 0,
                        ts,
                        room_id,
                    ),
                )
            return self.resolve_room_swarm_blueprint(room_id)

        resolved_now = self.resolve_room_swarm_blueprint(room_id)
        cleaned = sanitize_swarm_blueprint(raw, fallback=resolved_now["effective"])
        hp = cleaned.get("helpers") or {}
        if save_as_global:
            self.set_global_swarm_blueprint(cleaned)
            # Clear room override so room stays synced to the newly saved global default
            with closing(self._connect()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE rooms
                    SET swarm_blueprint_json = '',
                        swarm_auto_monitor = ?,
                        swarm_auto_narrator = ?,
                        updated_at_ms = ?
                    WHERE id = ?
                    """,
                    (
                        1 if hp.get("autoMonitor", True) else 0,
                        1 if hp.get("autoNarrator", True) else 0,
                        ts,
                        room_id,
                    ),
                )
            return self.resolve_room_swarm_blueprint(room_id)

        payload = json.dumps(cleaned, ensure_ascii=False)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE rooms
                SET swarm_blueprint_json = ?,
                    swarm_auto_monitor = ?,
                    swarm_auto_narrator = ?,
                    updated_at_ms = ?
                WHERE id = ?
                """,
                (
                    payload,
                    1 if hp.get("autoMonitor", True) else 0,
                    1 if hp.get("autoNarrator", True) else 0,
                    ts,
                    room_id,
                ),
            )
        return self.resolve_room_swarm_blueprint(room_id)

    def set_ui_prefs(
        self,
        *,
        persona_style: str | None = None,
        persona_watermark: bool | None = None,
        plan_expiry: dict[str, Any] | None = None,
        layout_mode: str | None = None,
    ) -> dict[str, Any]:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            prefs = self._read_ui_prefs(conn)
            if persona_style is not None:
                style = str(persona_style).strip().lower()
                if style in ("anime", "minimal"):
                    prefs["personaStyle"] = style
            if persona_watermark is not None:
                prefs["personaWatermark"] = bool(persona_watermark)
            if isinstance(layout_mode, str) and layout_mode in VALID_LAYOUT_MODES:
                prefs["layoutMode"] = layout_mode
            if isinstance(plan_expiry, dict):
                expiry = prefs["planExpiry"]
                updates = {
                    key: str(plan_expiry[key] or "").strip()
                    for key in ("ag", "claude", "codex") if key in plan_expiry
                }
                for key, value in updates.items():
                    if not value:
                        expiry.pop(key, None)
                expiry.update(self._sanitize_plan_expiry(updates))
            conn.execute(
                "UPDATE runtime_state SET persona_style = ?, persona_watermark = ?, plan_expiry_json = ?, "
                "layout_mode = ?, updated_at_ms = ? WHERE id = 1",
                (prefs["personaStyle"], int(prefs["personaWatermark"]),
                 json.dumps(prefs["planExpiry"], ensure_ascii=False), prefs["layoutMode"], now_ms()),
            )
            return prefs

    def get_last_active_room_id(self) -> str:
        with self._reading() as conn:
            row = conn.execute(
                "SELECT last_active_room_id FROM runtime_state WHERE id = 1"
            ).fetchone()
            return str(row["last_active_room_id"] or "").strip() if row else ""

    def set_last_active_room_id(self, room_id: str) -> None:
        rid = (room_id or "").strip()
        if not rid:
            return
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE runtime_state SET last_active_room_id = ?, updated_at_ms = ? WHERE id = 1",
                (rid, now_ms()),
            )

    def touch_ui_bridge_heartbeat(self, pid: int, ttl_ms: int = 6000) -> bool:
        ts = now_ms()
        until = ts + max(2500, int(ttl_ms))
        with closing(self._connect()) as conn, conn:
            return conn.execute(
                """
                UPDATE runtime_state SET ui_bridge_alive_until_ms = ?, ui_bridge_pid = ?, updated_at_ms = ?
                WHERE id = 1 AND (ui_bridge_pid = ? OR ui_bridge_alive_until_ms <= ?)
                """,
                (until, pid, ts, pid, ts),
            ).rowcount == 1

    def is_ui_bridge_alive(self, exclude_pid: int | None = None) -> bool:
        with self._reading() as conn:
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
        with closing(self._connect()) as conn, conn:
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
        with closing(self._connect()) as conn, conn:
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

    @staticmethod
    def _quota_sources(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
        row = conn.execute("SELECT claude_quota_json FROM runtime_state WHERE id = 1").fetchone()
        try:
            stored = json.loads(row["claude_quota_json"] or "{}") if row else {}
        except (ValueError, TypeError):
            return {}
        if not isinstance(stored, dict) or not stored:
            return {}
        if stored.get("version") == 2:
            return {key: value for key, value in stored.items() if key != "version" and isinstance(value, dict)}
        # Releases before v2 stored a single flat snapshot.
        source = "oauth" if stored.get("source") == "oauth_usage" else HubStore._passive_quota_key(stored)
        stored.setdefault("sampledAtMs", int(stored.get("updatedAtMs") or 0))
        return {source: stored}

    @staticmethod
    def _passive_quota_key(sample: dict[str, Any]) -> str:
        kind = str(sample.get("rateLimitType") or "").lower()
        return "sevenDay" if any(label in kind for label in ("seven", "week", "7d")) else "fiveHour"

    def set_claude_quota(self, quota: dict[str, Any]) -> None:
        if not isinstance(quota, dict) or not quota:
            return
        sample = dict(quota)
        sample["sampledAtMs"] = int(sample.get("sampledAtMs") or sample.get("updatedAtMs") or now_ms())
        if sample.get("source") == "oauth_usage":
            source = "oauth"
        else:
            source = self._passive_quota_key(sample)
            sample["source"] = "cli_rate_limit"
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            sources = self._quota_sources(conn)
            previous = sources.get(source, {})
            if previous and int(previous.get("sampledAtMs") or 0) >= sample["sampledAtMs"]:
                return
            if source != "oauth":
                old_reset = int(previous.get(f"{source}ResetsAt") or previous.get("resetsAt") or 0)
                new_reset = int(sample.get(f"{source}ResetsAt") or sample.get("resetsAt") or 0)
                if old_reset > 0 and abs(new_reset - old_reset) <= 60 and sample.get("status") != "allowed":
                    sample = {**previous, **sample}
            sources[source] = sample
            conn.execute(
                "UPDATE runtime_state SET claude_quota_json = ? WHERE id = 1",
                (json.dumps({"version": 2, **sources}, ensure_ascii=False),),
            )

    def get_claude_quota(self) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            sources = self._quota_sources(conn)
        if not sources:
            return None
        oauth = sources.get("oauth", {})
        now_sec = int(time.time())
        out: dict[str, Any] = {}
        if oauth.get("planType"):
            out["planType"] = oauth["planType"]
        if oauth:
            out["oauthSampledAtMs"] = oauth["sampledAtMs"]
        status_samples: list[dict[str, Any]] = []
        for window, rate_type in (("fiveHour", "five_hour"), ("sevenDay", "seven_day")):
            passive = sources.get(window, {})
            rem_key, used_key, reset_key = (f"{window}{suffix}" for suffix in ("RemainingPct", "UsedPct", "ResetsAt"))
            oauth_reset = int(oauth.get(reset_key) or 0)
            passive_reset = int(passive.get(reset_key) or passive.get("resetsAt") or 0)
            oauth_live = oauth and (oauth_reset == 0 or oauth_reset > now_sec)
            passive_live = passive and (passive_reset == 0 or passive_reset > now_sec)
            oauth_has_pct = oauth_live and rem_key in oauth
            # A fresh passive reset indicates the OAuth percentages belong to a previous window.
            window_advanced = (passive_live and passive_reset > 0 and oauth_reset > 0
                               and passive_reset - oauth_reset > 60)
            if oauth_has_pct and not window_advanced:
                current, reset = oauth, oauth_reset or passive_reset
            elif passive_live:
                current, reset = passive, passive_reset
            else:
                current, reset = {}, 0
            if reset:
                out[reset_key] = reset
            if current:
                out[f"{window}Source"] = current.get("source") or "cli_rate_limit"
                remaining = current.get(rem_key, current.get("remainingPct") if current is passive else None)
                if isinstance(remaining, (int, float)):
                    used = current.get(used_key, 100 - remaining)
                    out.update({rem_key: remaining, used_key: used, f"{window}PctResetsAt": reset})
                    if "remainingPct" not in out:
                        out.update(remainingPct=remaining, usedPct=used, resetsAt=reset, rateLimitType=rate_type)
            if passive_live and not (oauth_reset > passive_reset > 0 and oauth_reset - passive_reset > 60):
                status_samples.append(passive)

        if status_samples:
            latest_passive = max(status_samples, key=lambda s: int(s["sampledAtMs"]))
            out["passiveSampledAtMs"] = latest_passive["sampledAtMs"]
            if latest_passive.get("overageStatus"):
                out["overageStatus"] = latest_passive["overageStatus"]
        priority = {"rejected": 2, "allowed_warning": 1, "allowed": 0}
        oauth_status = "allowed"
        peak = max((float(out[key]) for key in ("fiveHourUsedPct", "sevenDayUsedPct") if key in out), default=0.0)
        if peak >= 100.0:
            oauth_status = "rejected"
        elif peak >= 80.0:
            oauth_status = "allowed_warning"
        passive_status = max(status_samples, key=lambda s: priority.get(s.get("status"), -1), default={})
        if priority.get(passive_status.get("status"), -1) > priority[oauth_status]:
            out["status"] = passive_status["status"]
            out["statusSource"] = "cli_rate_limit"
        else:
            out["status"] = oauth_status
            out["statusSource"] = out.get("fiveHourSource") or out.get("sevenDaySource") or "cli_rate_limit"
        pct_source = ("oauth_usage" if "oauth_usage" in (out.get("fiveHourSource"), out.get("sevenDaySource"))
                      else "cli_rate_limit")
        out["source"] = pct_source
        sampled = oauth.get("sampledAtMs", 0) if pct_source == "oauth_usage" else out.get("passiveSampledAtMs", 0)
        if not sampled:
            sampled = max(int(sample.get("sampledAtMs") or 0) for sample in sources.values())
        out["sampledAtMs"] = sampled
        out["updatedAtMs"] = sampled
        return out

    @contextmanager
    def _ledger_write(self, conn: sqlite3.Connection | None) -> Iterator[sqlite3.Connection]:
        if conn is not None:
            yield conn
            return
        with closing(self._connect()) as owned, owned:
            owned.execute("BEGIN IMMEDIATE")
            yield owned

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
        session_id: str = "",
        api_duration_ms: int | None = None,
        *,
        estimated: bool = False,
        turn_id: str = "",
        source_ids: list[str] | None = None,
        pending_codex_snapshot: bool = False,
        _conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        """Record one turn. Gross input includes cache reads and writes, cached input is a subset."""
        ids = list(dict.fromkeys(i.strip() for i in source_ids or [] if isinstance(i, str) and i.strip()))
        ts = ts_ms if ts_ms is not None else now_ms()
        inp = max(0, int(input_tokens))
        cached = max(0, min(inp, int(cached_input_tokens)))
        out = max(0, int(output_tokens))
        total = inp + out
        dur = max(1, int(duration_ms))
        rate_dur_ms = int(api_duration_ms) if (api_duration_ms is not None and int(api_duration_ms) > 0) else dur
        rate = round(out / max(0.25, rate_dur_ms / 1000.0), 1) if out > 0 else 0.0
        kind = "estimated" if estimated else "measured"
        if pending_codex_snapshot and provider == "codex":
            kind = "codex_snapshot"
            rate = 0.0
        with self._ledger_write(_conn) as conn:
            cur = conn.execute(
                """
                INSERT INTO token_ledger
                    (room_id, task_id, provider, model, input_tokens, cached_input_tokens,
                     output_tokens, total_tokens, duration_ms, tok_per_sec, ts_ms, session_id,
                     usage_kind, turn_id, source_ids)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (room_id or DEFAULT_ROOM_ID, task_id or "", provider or "claude", model or "Claude Sonnet 5.5",
                 inp, cached, out, total, dur, rate, ts, session_id or "", kind,
                 turn_id or "", json.dumps(ids)),
            )
            return {
                "id": cur.lastrowid,
                "roomId": room_id or DEFAULT_ROOM_ID,
                "taskId": task_id or "",
                "provider": provider or "claude",
                "sessionId": session_id or "",
                "turnId": turn_id or "",
                "sourceIds": ids,
                "estimated": bool(estimated),
                "model": model or "Claude Sonnet 5.5",
                "inputTokens": inp,
                "cachedInputTokens": cached,
                "outputTokens": out,
                "totalTokens": total,
                "durationMs": dur,
                "tokPerSec": rate,
                "tsMs": ts,
            }

    def record_ag_usage(
        self, session_id: str, *, room_id: str, task_id: str, model: str,
        usage: dict[str, Any], duration_ms: int,
    ) -> tuple[int, int, int]:
        """Commit the per-conversation high-water mark and the associated entry together."""
        sid = (session_id or "").strip()
        with self._ledger_write(None) as conn:
            gross, cached, out = self.consume_ag_usage_delta(
                sid, room_id=room_id, model=model,
                cum_uncached_in=int(usage.get("input_tokens") or 0),
                cum_cache_read=int(usage.get("cache_read_tokens") or 0),
                cum_out=int(usage.get("output_tokens") or 0), _conn=conn,
            )
            if gross + out:
                self.record_token_ledger(
                    room_id, task_id, "antigravity", model, gross, out, duration_ms,
                    cached_input_tokens=cached, session_id=sid, _conn=conn,
                )
            return gross, cached, out

    def consume_ag_usage_delta(
        self,
        session_id: str,
        *,
        room_id: str,
        model: str,
        cum_uncached_in: int,
        cum_cache_read: int,
        cum_out: int,
        _conn: sqlite3.Connection | None = None,
    ) -> tuple[int, int, int]:
        """Convert agy.exe session-cumulative usage into exact per-turn (gross_in, cache_read, out) deltas."""
        c_in = max(0, int(cum_uncached_in))
        c_cache = max(0, int(cum_cache_read))
        c_out = max(0, int(cum_out))
        sid = (session_id or "").strip()
        if not sid:
            return (c_in + c_cache, c_cache, c_out)

        ts = now_ms()
        with self._ledger_write(_conn) as conn:
            row = conn.execute(
                "SELECT uncached_input_tokens, cached_input_tokens, output_tokens FROM ag_session_usage WHERE session_id = ?",
                (sid,),
            ).fetchone()
            # Conversation IDs are the only reliable link between turns. Never subtract another
            # member's usage on the basis of matching room/model, or rewind on a delayed result.
            prev_in, prev_cache, prev_out = tuple(row) if row is not None else (0, 0, 0)
            c_in, c_cache, c_out = max(prev_in, c_in), max(prev_cache, c_cache), max(prev_out, c_out)
            d_in, d_cache, d_out = c_in - prev_in, c_cache - prev_cache, c_out - prev_out
            if not (d_in or d_cache or d_out):
                return (0, 0, 0)

            conn.execute(
                """
                INSERT INTO ag_session_usage
                    (session_id, room_id, model, uncached_input_tokens, cached_input_tokens, output_tokens, updated_at_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    room_id = excluded.room_id,
                    model = excluded.model,
                    uncached_input_tokens = excluded.uncached_input_tokens,
                    cached_input_tokens = excluded.cached_input_tokens,
                    output_tokens = excluded.output_tokens,
                    updated_at_ms = excluded.updated_at_ms
                """,
                (sid, room_id or DEFAULT_ROOM_ID, model or "", c_in, c_cache, c_out, ts),
            )
            return (d_in + d_cache, d_cache, d_out)

    def list_token_ledger(self, since_ms: int = 0, room_id: str | None = None) -> list[dict[str, Any]]:
        since = int(since_ms)
        with self._reading() as conn:
            if room_id:
                rows = conn.execute(
                    "SELECT * FROM token_ledger WHERE room_id = ? AND ts_ms >= ? ORDER BY ts_ms ASC, id ASC",
                    (room_id, since),
                ).fetchall()
                legacy_ag_rows = (
                    conn.execute(
                        "SELECT * FROM token_ledger WHERE room_id = ? AND provider = 'antigravity' AND session_id = '' AND usage_kind = 'legacy' ORDER BY ts_ms ASC, id ASC",
                        (room_id,),
                    ).fetchall()
                    if since > 0
                    else None
                )
            else:
                rows = conn.execute(
                    "SELECT * FROM token_ledger WHERE ts_ms >= ? ORDER BY ts_ms ASC, id ASC",
                    (since,),
                ).fetchall()
                legacy_ag_rows = (
                    conn.execute(
                        "SELECT * FROM token_ledger WHERE provider = 'antigravity' AND session_id = '' AND usage_kind = 'legacy' ORDER BY ts_ms ASC, id ASC"
                    ).fetchall()
                    if since > 0
                    else None
                )

        # Reconstruct exact per-turn deltas for legacy pre-v3.6.4 Antigravity rows (session_id='')
        # that stored cumulative session totals on every turn.
        ag_source = legacy_ag_rows if legacy_ag_rows is not None else [
            r for r in rows if r["provider"] == "antigravity" and not r["session_id"] and r["usage_kind"] == "legacy"
        ]
        legacy_deltas: dict[int, tuple[int, int, int, int, float]] = {}
        prev_by_key: dict[tuple[str, str], tuple[int, int, int]] = {}
        for r in ag_source:
            k = (str(r["room_id"] or ""), str(r["model"] or ""))
            inp = max(0, int(r["input_tokens"] or 0))
            cache = max(0, min(inp, int(r["cached_input_tokens"] or 0)))
            out = max(0, int(r["output_tokens"] or 0))
            dur = max(1, int(r["duration_ms"] or 0))
            prev = prev_by_key.get(k)
            if prev is not None and inp >= prev[0] and cache >= prev[1] and out >= prev[2]:
                di, dc, do = inp - prev[0], cache - prev[1], out - prev[2]
            else:
                di, dc, do = inp, cache, out
            prev_by_key[k] = (inp, cache, out)
            dc = min(di, dc)
            tps = round(do / max(0.25, dur / 1000.0), 1) if do > 0 else 0.0
            legacy_deltas[int(r["id"])] = (di, dc, do, di + do, tps)

        out_list: list[dict[str, Any]] = []
        for r in rows:
            rid_int = int(r["id"])
            if rid_int in legacy_deltas:
                di, dc, do, dt, tps = legacy_deltas[rid_int]
            else:
                di = int(r["input_tokens"])
                dc = int(r["cached_input_tokens"])
                do = int(r["output_tokens"])
                dt = int(r["total_tokens"])
                tps = float(r["tok_per_sec"])
            out_list.append(
                {
                    "id": rid_int,
                    "roomId": r["room_id"],
                    "taskId": r["task_id"],
                    "provider": r["provider"],
                    "sessionId": r["session_id"],
                    "turnId": r["turn_id"],
                    "sourceIds": json.loads(r["source_ids"]),
                    "pending": r["usage_kind"] == "codex_snapshot",
                    "estimated": r["usage_kind"] == "estimated" or (
                        r["usage_kind"] == "legacy" and r["provider"] == "claude"
                    ),
                    "model": r["model"],
                    "inputTokens": di,
                    "cachedInputTokens": dc,
                    "outputTokens": do,
                    "totalTokens": dt,
                    "durationMs": int(r["duration_ms"]),
                    "tokPerSec": tps,
                    "tsMs": int(r["ts_ms"]),
                }
            )
        resolver = getattr(self, "codex_receipt_resolver", None)
        if resolver:
            resolver(out_list)
        for row in out_list:
            if row["pending"]:
                row.update(inputTokens=0, cachedInputTokens=0, outputTokens=0, totalTokens=0, tokPerSec=0.0)
        return out_list

    def get_task_token_map(self, room_id: str = DEFAULT_ROOM_ID) -> dict[str, dict[str, Any]]:
        rows = self.list_token_ledger(since_ms=0, room_id=room_id)
        out: dict[str, dict[str, Any]] = {}
        # Match the session totals: only a provider-issued ID proves redelivery.
        seen: set[tuple[str, str, str]] = set()
        for r in rows:
            tid = r["taskId"] or (r["turnId"] if r["provider"] == "codex" else "")
            if not tid:
                continue
            session = r.get("sessionId")
            source_ids = ([r["turnId"]] if r["provider"] == "codex" and r.get("turnId") else r.get("sourceIds") or [])
            if session and source_ids:
                identities = {(r["provider"], session, ident) for ident in source_ids if ident}
                if identities and identities <= seen:
                    continue
                seen.update(identities)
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
                    "estimated": r["estimated"],
                }
            else:
                prev["estimated"] = prev["estimated"] or r["estimated"]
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
        with closing(self._connect()) as conn, conn:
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
        ts = ts_ms if ts_ms is not None else now_ms()
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self._get_or_create_room_row(conn, room_id)
            return self._insert_message(conn, room_id, sender, sender_name, kind, title, text, meta, task_id, ts)

    def _insert_message(
        self, conn: sqlite3.Connection, room_id: str, sender: str, sender_name: str,
        kind: str, title: str, text: str, meta: str, task_id: str | None, ts: int,
    ) -> dict[str, Any]:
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

    def read_history_page(
        self, room_id: str, *, before_seq: int = 0, query: str = "", include_logs: bool = False,
    ) -> dict[str, Any]:
        """Read older records without creating rooms or changing the live polling cursor."""
        if not room_id.strip() or type(before_seq) is not int or not 0 <= before_seq < 2**63:
            raise ValueError("历史记录的频道或位置无效")
        if not isinstance(query, str) or len(query) > 160 or type(include_logs) is not bool:
            raise ValueError("历史记录的搜索条件无效")
        conditions = ["room_id = ?"]
        params: list[Any] = [room_id]
        if before_seq:
            conditions.append("seq < ?")
            params.append(before_seq)
        if not include_logs:
            conditions.append("kind NOT IN ('tool','reasoning')")
        if query.strip():
            # Match literal text, including SQL wildcards in code and filenames.
            conditions.append("""(instr(lower(text), lower(?)) OR instr(lower(title), lower(?))
                               OR instr(lower(sender_name), lower(?)))""")
            params.extend([query.strip()] * 3)
        size = 40
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT seq, ts_ms AS tsMs, sender_name AS senderName, sender, kind, title, text "
                "FROM messages WHERE " + " AND ".join(conditions) + " ORDER BY seq DESC LIMIT ?",
                [*params, size + 1],
            ).fetchall()
        return {
            "roomId": room_id, "records": [dict(row) for row in rows[:size]],
            "nextBeforeSeq": rows[size - 1]["seq"] if len(rows) > size else 0,
        }

    def read_messages(
        self,
        room_id: str = DEFAULT_ROOM_ID,
        after_seq: int = 0,
        limit: int = 120,
    ) -> list[dict[str, Any]]:
        self.get_or_create_room(room_id)
        capped = max(1, min(limit, 300))
        with self._reading() as conn:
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
        *,
        relay_round: int | None = None,
    ) -> dict[str, Any]:
        task_id = f"task_{uuid.uuid4().hex[:10]}"
        ts = now_ms()
        ctx_json = json.dumps(context_files or [], ensure_ascii=False)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            room = self._get_or_create_room_row(conn, room_id)
            if room["maintenance_until_ms"] > now_ms():
                raise ValueError("正在回退或删除频道，暂时不能派单。")
            task_round = int(room["relay_round"]) if relay_round is None else relay_round
            conn.execute(
                """
                INSERT INTO tasks
                    (id, room_id, target, kind, sender, prompt, context_files_json, status, result_text, handoff_prompt, handoff_status, created_at_ms, updated_at_ms, relay_round)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?)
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
                    task_round,
                ),
            )
            conn.execute("UPDATE rooms SET updated_at_ms = ? WHERE id = ?", (ts, room_id))
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(row)

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn, conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(row) if row else None

    def mark_task_in_progress(self, task_id: str) -> None:
        ts = now_ms()
        with closing(self._connect()) as conn, conn:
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
        with closing(self._connect()) as conn, conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return None
            next_hs = handoff_status
            if next_hs is None:
                next_hs = "completed" if row["handoff_status"] == "dispatched_to_" + row["target"] else row["handoff_status"]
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
        with closing(self._connect()) as conn, conn:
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

    def approve_director_dispatch(self, task_id: str, extra_note: str = "", *, room_id: str = "") -> dict[str, Any]:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise ValueError(f"Task not found: {task_id}")
            room = conn.execute("SELECT * FROM rooms WHERE id = ?", (row["room_id"],)).fetchone()
            if room is None:
                raise ValueError(f"Room has been deleted: {row['room_id']}")
            if (room_id and room_id != row["room_id"]) or row["relay_round"] != room["relay_round"]:
                return {**self._row_to_task(row), "approvalApplied": False, "error": "审批频道或接力轮次已变更。"}
            if row["target"] not in VALID_TARGETS:
                raise ValueError("未知派单目标")
            current = self._row_to_room(room)
            if (row["handoff_status"] == "awaiting_dispatch_approval" and row["sender"] in ("claude", "codex")
                    and row["sender"] != room_roles(current)[0]):
                return {**self._row_to_task(row), "approvalApplied": False, "error": "发起审批的总指挥已变更。"}
            error = dispatch_role_error(current, row["target"], row["kind"])
            if error:
                return {**self._row_to_task(row), "approvalApplied": False, "error": error}
            prompt = str(row["prompt"] or "")
            if extra_note.strip():
                prompt = (prompt + "\n\n用户补充说明：\n" + extra_note.strip()).strip()
            target = row["target"]
            next_status = "queued_for_codex" if target == "codex" else f"dispatched_to_{target}"
            status = "running" if target in ("gemini", "dot") else "pending"
            if target == "antigravity" and room["ag_engine"] == "ide_chat":
                if not room["ag_ide_conversation_id"]:
                    return {**self._row_to_task(row), "approvalApplied": False, "error": "该频道尚未绑定 IDE 对话。"}
                status = "awaiting_ide_host"
                next_status = "queued_for_antigravity"
            ts = now_ms()
            changed = conn.execute(
                """
                UPDATE tasks
                SET prompt = ?, status = ?, handoff_status = ?, updated_at_ms = ?
                WHERE id = ? AND status = 'awaiting_approval'
                  AND handoff_status = 'awaiting_dispatch_approval'
                """,
                (prompt, status, next_status, ts, task_id),
            ).rowcount > 0
            if changed:
                if status == "awaiting_ide_host":
                    wake = self._enqueue_wake(
                        conn, row["room_id"], "panel", target, "approved_dispatch", prompt,
                        task_id=task_id, dedup_key=f"approved_dispatch:{task_id}", relay_round=row["relay_round"],
                    )
                    if not wake:
                        raise ValueError("无法排队转交至 IDE。")
                    conn.execute(
                        "UPDATE wake_events SET status = 'awaiting_ide_host', summary_text = ? WHERE id = ?",
                        (f"{ide_wake_marker(wake['id'])}\n{prompt}", wake["id"]),
                    )
                conn.execute("UPDATE rooms SET updated_at_ms = ? WHERE id = ?", (ts, row["room_id"]))
                row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return {**self._row_to_task(row), "approvalApplied": changed}

    def wait_for_task(
        self, task_id: str, timeout_sec: float = 600.0, *, stop_event: Event | None = None,
    ) -> dict[str, Any] | None:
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
            interval = min(0.35, remaining)
            if stop_event is None:
                time.sleep(interval)
            elif stop_event.wait(interval):
                return task

    def claim_next_claude_task(self, room_id: str | None = None) -> dict[str, Any] | None:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT t.id FROM tasks t JOIN rooms r ON r.id = t.room_id
                WHERE t.target = 'claude' AND t.status = 'pending' AND r.claude_engine = 'desktop'
                  AND r.maintenance_until_ms <= CAST(strftime('%s','now') AS INTEGER)*1000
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
                  AND r.maintenance_until_ms <= CAST(strftime('%s','now') AS INTEGER)*1000
                  AND NOT EXISTS (
                      SELECT 1 FROM tasks running
                      WHERE running.room_id = t.room_id AND running.target = 'claude'
                        AND running.status = 'in_progress'
                  )
                """,
                (task_id, room_id),
            ).fetchone()
            return self._claim_claude_task(conn, row["id"]) if row else None

    def list_pending_claude_cli_tasks(self) -> list[dict[str, Any]]:
        """List oldest pending Claude CLI task per idle room for UI-host pickup."""
        with self._reading() as conn:
            rows = conn.execute(
                """
                SELECT t.* FROM tasks t
                JOIN rooms r ON r.id = t.room_id
                WHERE t.target = 'claude'
                  AND t.status = 'pending'
                  AND t.handoff_status = 'queued_for_claude_cli'
                  AND r.claude_engine = 'cli'
                  AND NOT EXISTS (
                      SELECT 1 FROM tasks running
                      WHERE running.room_id = t.room_id
                        AND running.target = 'claude'
                        AND running.status = 'in_progress'
                  )
                ORDER BY t.created_at_ms ASC, t.id ASC
                """
            ).fetchall()
            seen_rooms: set[str] = set()
            out: list[dict[str, Any]] = []
            for r in rows:
                rid = str(r["room_id"] or "")
                if rid in seen_rooms:
                    continue
                seen_rooms.add(rid)
                out.append(self._row_to_task(r))
            return out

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
            room = conn.execute("SELECT * FROM rooms WHERE id = ?", (row["room_id"],)).fetchone()
            handoff_status = "none"
            if (request_codex_handoff and room and row["kind"] == "plan"
                    and row["relay_round"] == room["relay_round"]):
                handoff_status = plan_handoff_status(self._row_to_room(room), "claude")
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
        with closing(self._connect()) as conn, conn:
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

    def prepare_codex_ag_handoff(
        self, room_id: str, turn_id: str, task_id: str | None, result_text: str,
        relay_round: int, *, auto: bool,
    ) -> bool:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            room = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
            if room is None or room["relay_round"] != relay_round:
                return False
            expected = "dispatched_to_ag" if auto else "awaiting_approval_ag"
            if plan_handoff_status(self._row_to_room(room), "codex") != expected:
                return False
            task_id = task_id or f"codex_plan_{turn_id}"
            ts = now_ms()
            conn.execute(
                """
                INSERT OR IGNORE INTO tasks
                    (id, room_id, target, kind, sender, prompt, status, result_text, created_at_ms, updated_at_ms, relay_round)
                VALUES (?, ?, 'codex', 'plan', 'codex', '', 'completed', ?, ?, ?, ?)
                """,
                (task_id, room_id, result_text, ts, ts, relay_round),
            )
            handoff_status = "dispatched_to_ag" if auto else "awaiting_approval_ag"
            changed = conn.execute(
                """
                UPDATE tasks SET handoff_status = ?, updated_at_ms = ?
                WHERE id = ? AND room_id = ? AND relay_round = ? AND target = 'codex' AND kind = 'plan'
                  AND status = 'completed' AND handoff_status IN ('none', 'completed')
                """,
                (handoff_status, ts, task_id, room_id, relay_round),
            ).rowcount
            if not changed:
                return False
            if auto:
                self._enqueue_ag_handoff(conn, room_id, "codex", task_id, result_text, "", relay_round)
            else:
                self._insert_message(
                    conn, room_id, "codex", "Codex", "approval_gate",
                    "计划已就绪 · 等待确认交给 Antigravity 实施", result_text, f"ag_handoff:{task_id}", task_id, ts,
                )
            return True

    def _enqueue_ag_handoff(
        self, conn: sqlite3.Connection, room_id: str, source: str, task_id: str,
        plan: str, extra_note: str, relay_round: int,
    ) -> None:
        summary = (
            f"【{source.capitalize()} 指挥派单 → 请 Antigravity 按方案落地实施】（任务 {task_id}）：\n\n"
            f"{plan[:12000]}{extra_note}\n\n请在当前工作区完成实施与验证，随后向 {source.capitalize()} 汇报结果。"
        )
        self._enqueue_wake(
            conn, room_id, source, "antigravity", f"{source}_command_ag", summary,
            task_id=task_id, dedup_key=f"approve_ag:{task_id}", relay_round=relay_round,
        )

    def approve_codex_handoff(self, task_id: str, extra_note: str = "", *, room_id: str = "") -> dict[str, Any]:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise ValueError(f"Task not found: {task_id}")
            room = conn.execute("SELECT * FROM rooms WHERE id = ?", (row["room_id"],)).fetchone()
            handoff = row["handoff_status"]
            to_ag = handoff == "awaiting_approval_ag"
            target = row["target"]
            eligible = row["status"] == "completed" and (
                (to_ag and target in ("claude", "codex")) or (handoff == "awaiting_approval" and target == "claude")
            )
            if (not eligible or room is None or row["relay_round"] != room["relay_round"]
                    or (room_id and room_id != row["room_id"])):
                return {**self._row_to_task(row), "approvalApplied": False}
            if row["kind"] != "plan" or handoff != plan_handoff_status(self._row_to_room(room), target):
                return {**self._row_to_task(row), "approvalApplied": False}
            plan = row["handoff_prompt"] or row["result_text"]
            note = "\n\n补充说明：\n" + extra_note.strip() if extra_note.strip() else ""
            conn.execute(
                "UPDATE tasks SET handoff_prompt = ?, handoff_status = ?, updated_at_ms = ? WHERE id = ?",
                ((row["handoff_prompt"] + note).strip(),
                 "dispatched_to_ag" if to_ag else "queued_for_codex", now_ms(), task_id),
            )
            if to_ag:
                self._enqueue_ag_handoff(conn, row["room_id"], target, task_id, plan, note, int(row["relay_round"]))
            updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return {**self._row_to_task(updated), "approvalApplied": True}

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

    def requeue_codex_dispatch(self, task_id: str) -> None:
        """Retry a claimed CLI dispatch without consuming another relay hop."""
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                UPDATE tasks SET handoff_status = 'queued_for_codex', updated_at_ms = ?
                WHERE id = ? AND target = 'codex'
                  AND status = 'pending' AND handoff_status = 'dispatched_to_codex'
                """,
                (now_ms(), task_id),
            )

    def list_recent_tasks(self, room_id: str = DEFAULT_ROOM_ID, limit: int = 20, *, compact: bool = False) -> list[dict[str, Any]]:
        self.get_or_create_room(room_id)
        capped = max(1, min(limit, 50))
        with self._reading() as conn:
            if compact:
                return [dict(row) for row in conn.execute("""
                    SELECT id, room_id AS roomId, target, kind, status, handoff_status AS handoffStatus,
                           created_at_ms AS createdAtMs, updated_at_ms AS updatedAtMs
                    FROM tasks WHERE room_id = ? ORDER BY updated_at_ms DESC LIMIT ?
                """, (room_id, capped))]
            rows = conn.execute(
                "SELECT * FROM tasks WHERE room_id = ? ORDER BY updated_at_ms DESC LIMIT ?",
                (room_id, capped),
            ).fetchall()
            return [self._row_to_task(r) for r in rows]

    def begin_relay_round(self, room_id: str) -> int:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            room = self._get_or_create_room_row(conn, room_id)
            if room["maintenance_until_ms"] > now_ms():
                raise ValueError("正在回退或删除频道，暂时不能派单。")
            ts = now_ms()
            relay_round = max(ts, int(room["relay_round"]) + 1)
            conn.execute(
                "UPDATE rooms SET relay_hop_count = 0, relay_round = ?, updated_at_ms = ? WHERE id = ?",
                (relay_round, ts, room_id),
            )
            self._cancel_queued_wakes(conn, room_id, ts)
            return relay_round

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
        relay_round: int | None = None,
        allow_cross_round: bool = False,
    ) -> dict[str, Any] | None:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            return self._enqueue_wake(
                conn, room_id, source_agent, target_agent, reason, summary_text,
                task_id=task_id, msg_seq=msg_seq, dedup_key=dedup_key, relay_round=relay_round,
                allow_cross_round=allow_cross_round,
            )

    def _enqueue_wake(
        self, conn: sqlite3.Connection, room_id: str, source_agent: str, target_agent: str,
        reason: str, summary_text: str, *, task_id: str, dedup_key: str, msg_seq: int = 0,
        relay_round: int | None = None, allow_cross_round: bool = False,
    ) -> dict[str, Any] | None:
        src = (source_agent or "").strip().lower()
        tgt = (target_agent or "").strip().lower()
        if src in ("ag", "antigravity_director"):
            src = "antigravity"
        if tgt in ("ag", "antigravity_director"):
            tgt = "antigravity"
        if tgt not in VALID_TARGETS or src == tgt:
            return None
        room = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
        if room is None:
            return None
        if relay_round is None and task_id:
            task = conn.execute("SELECT relay_round FROM tasks WHERE id = ? AND room_id = ?", (task_id, room_id)).fetchone()
            if task is not None:
                relay_round = int(task["relay_round"])
        if relay_round is None:
            relay_round = int(room["relay_round"])
        if relay_round != room["relay_round"]:
            # Long-running async agents (Dot, Gemini, Claude, Codex, AG) frequently finish AFTER
            # the user chats with another AI in the same room (which bumps room.relay_round).
            # Never silently drop completion/@mention/auto_review wakes unless the task was cancelled.
            cross_ok = bool(allow_cross_round) or (
                (reason or "task_completed")
                in ("task_completed", "explicit_mention", "auto_review", "dot_progress_mention", "dot_progress_question")
            )
            if not cross_ok:
                return None
            if not allow_cross_round and task_id:
                t_row = conn.execute(
                    "SELECT status FROM tasks WHERE id = ? AND room_id = ?",
                    (task_id, room_id),
                ).fetchone()
                if t_row is not None and str(t_row["status"] or "").lower() == "cancelled":
                    return None
            relay_round = int(room["relay_round"])
        ts = now_ms()
        wid = f"wake_{uuid.uuid4().hex[:10]}"
        dk = (dedup_key or "").strip()
        target_ide_cid = ""
        if tgt == "antigravity" and room["ag_engine"] == "ide_chat":
            target_ide_cid = str(room["ag_ide_conversation_id"] or "")
        if dk and conn.execute(
            "SELECT 1 FROM wake_events WHERE room_id = ? AND target_agent = ? AND dedup_key = ? LIMIT 1",
            (room_id, tgt, dk),
        ).fetchone():
            return None
        conn.execute(
            """
            INSERT INTO wake_events
                (id, room_id, source_agent, target_agent, reason, dedup_key, task_id, msg_seq, summary_text,
                 target_ide_conversation_id, status, created_at_ms, updated_at_ms, relay_round)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)
            """,
            (wid, room_id, src, tgt, reason or "task_completed", dk, task_id or "", int(msg_seq or 0),
             summary_text or "", target_ide_cid, ts, ts, relay_round),
        )
        return {
            "id": wid, "roomId": room_id, "sourceAgent": src, "targetAgent": tgt,
            "reason": reason or "task_completed", "dedupKey": dk, "taskId": task_id or "",
            "msgSeq": int(msg_seq or 0), "summaryText": summary_text or "",
            "targetIdeConversationId": target_ide_cid, "status": "queued", "createdAtMs": ts,
            "relayRound": relay_round,
        }

    def pop_next_wake_events(self) -> list[dict[str, Any]]:
        """Atomically pop queued @mention wake events while enforcing per-room max_relay_hops (0 = unlimited)."""
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            ts = now_ms()
            rows = conn.execute(
                """
                SELECT * FROM wake_events
                WHERE status = 'queued' OR (status = 'deferred_ag' AND updated_at_ms <= ?)
                ORDER BY CASE WHEN status = 'queued' THEN created_at_ms ELSE updated_at_ms END, id
                LIMIT 12
                """,
                (ts - SWARM_WAKE_RETRY_MS,),
            ).fetchall()
            if not rows:
                return []
            results: list[dict[str, Any]] = []
            for r in rows:
                rid = str(r["room_id"])
                room_row = conn.execute("SELECT * FROM rooms WHERE id = ?", (rid,)).fetchone()
                if room_row is None or r["relay_round"] != room_row["relay_round"]:
                    conn.execute("UPDATE wake_events SET status = 'cancelled', updated_at_ms = ? WHERE id = ?", (ts, r["id"]))
                    continue
                room = self._row_to_room(room_row)
                max_hops = int(room.get("maxRelayHops", 8))
                cur_hops = int(room.get("relayHopCount", 0))
                retrying = r["status"] == "deferred_ag"
                if not retrying and max_hops > 0 and cur_hops >= max_hops:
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
                                "relayRound": int(r["relay_round"]),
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
                # The first claim already reserved a relay hop for a busy AG CLI.
                next_hop = cur_hops
                if not retrying:
                    next_hop += 1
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
                            "relayRound": int(r["relay_round"]),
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
            return results

    def defer_swarm_ag_wake(self, wake_id: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                UPDATE wake_events SET status = 'deferred_ag', updated_at_ms = ?
                WHERE id = ? AND status = 'dispatched'
                  AND target_agent = 'antigravity'
                  AND EXISTS (
                      SELECT 1 FROM rooms r WHERE r.id = wake_events.room_id AND r.ag_engine = 'agy_cli'
                        AND r.relay_round = wake_events.relay_round
                  )
                """,
                (now_ms(), wake_id),
            )

    def resume_paused_wake(self, wake_id: str) -> dict[str, Any]:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM wake_events WHERE id = ?", (wake_id,)).fetchone()
            if row is None or row["status"] != "paused_hop_limit":
                raise ValueError(f"Wake is no longer paused at the hop limit: {wake_id}")
            rid = str(row["room_id"])
            ts = now_ms()
            updated = conn.execute(
                "UPDATE rooms SET relay_hop_count = 0, updated_at_ms = ? WHERE id = ? AND relay_round = ?",
                (ts, rid, row["relay_round"]),
            ).rowcount
            if not updated:
                raise ValueError(f"Wake belongs to an earlier relay round: {wake_id}")
            conn.execute("UPDATE wake_events SET status = 'queued', updated_at_ms = ? WHERE id = ?", (ts, wake_id))
            return {"ok": True, "wakeId": wake_id, "roomId": rid, "targetAgent": row["target_agent"]}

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
        ts = now_ms()
        with self._reading() as conn:
            rows = conn.execute(
                """
                SELECT w.*, r.name AS room_name
                FROM wake_events w JOIN rooms r ON r.id = w.room_id AND r.relay_round = w.relay_round
                WHERE (? IS NULL OR w.room_id = ?) AND (
                    w.status = 'awaiting_ide_host'
                    OR (w.status = 'failed' AND w.updated_at_ms <= ?)
                    OR (w.status = 'claimed' AND w.updated_at_ms <= ?)
                )
                ORDER BY w.created_at_ms LIMIT ?
                """,
                (room_id, room_id, ts - IDE_WAKE_RETRY_MS, ts - IDE_WAKE_CLAIM_MS, 10 if room_id else 20),
            ).fetchall()
            return [
                {
                    "id": r["id"], "roomId": r["room_id"], "roomName": r["room_name"] or r["room_id"],
                    "targetIdeConversationId": r["target_ide_conversation_id"],
                    "ideConversationId": r["target_ide_conversation_id"],
                    "sourceAgent": r["source_agent"], "targetAgent": r["target_agent"],
                    "reason": r["reason"], "taskId": r["task_id"], "prompt": r["summary_text"],
                    "status": r["status"], "createdAtMs": int(r["created_at_ms"] or 0),
                }
                for r in rows
            ]

    def ack_ide_wake(
        self, wake_id: str, room_id: str, target_ide_cid: str, new_status: str = "claimed",
        *, claim_token: str = "", marker_seen: bool = False,
    ) -> dict[str, Any]:
        ts = now_ms()
        params: tuple[Any, ...]
        token = ""
        if marker_seen and new_status == "dispatched":
            eligible = "status IN ('awaiting_ide_host', 'failed', 'claimed')"
            params = ()
        elif new_status in ("dispatched", "failed"):
            if not claim_token:
                raise ValueError("IDE wake claim token is required")
            eligible = "status = 'claimed' AND ide_claim_token = ?"
            params = (claim_token,)
        elif new_status == "claimed":
            eligible = """target_ide_conversation_id <> '' AND (
                status = 'awaiting_ide_host' OR (status = 'failed' AND updated_at_ms <= ?)
                OR (status = 'claimed' AND updated_at_ms <= ?)
            )"""
            params = (ts - IDE_WAKE_RETRY_MS, ts - IDE_WAKE_CLAIM_MS)
            token = uuid.uuid4().hex
        elif new_status in ("cancelled", "superseded"):
            eligible = "status IN ('awaiting_ide_host', 'failed') OR (status = 'claimed' AND updated_at_ms <= ?)"
            params = (ts - IDE_WAKE_CLAIM_MS,)
        else:
            raise ValueError(f"Invalid IDE wake status: {new_status}")
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            changed = conn.execute(
                f"""
                UPDATE wake_events SET status = ?, ide_claim_token = ?, updated_at_ms = ?
                WHERE id = ? AND room_id = ? AND target_ide_conversation_id = ? AND ({eligible})
                  AND EXISTS (
                    SELECT 1 FROM rooms r WHERE r.id = wake_events.room_id AND r.ag_engine = 'ide_chat'
                      AND r.ag_ide_conversation_id = wake_events.target_ide_conversation_id
                      AND r.relay_round = wake_events.relay_round
                  )
                """,
                (new_status, token, ts, wake_id, room_id, target_ide_cid, *params),
            ).rowcount > 0
            if changed and new_status in ("dispatched", "cancelled", "superseded"):
                sent = new_status == "dispatched"
                conn.execute(
                    """UPDATE tasks SET status = ?, handoff_status = ?, updated_at_ms = ?
                       WHERE id = (SELECT task_id FROM wake_events WHERE id = ? AND reason = 'approved_dispatch')
                         AND room_id = ? AND status = 'awaiting_ide_host'""",
                    ("dispatched" if sent else "cancelled", "dispatched_to_antigravity" if sent else "cancelled",
                     ts, wake_id, room_id),
                )
        return {"ok": True, "wakeId": wake_id, "changed": changed, "claimed": changed and new_status == "claimed",
                "claimToken": token if changed else "", "status": new_status}

    @staticmethod
    def _cancel_queued_wakes(conn: sqlite3.Connection, room_id: str, ts: int) -> int:
        statuses = ", ".join("?" for _ in PENDING_WAKE_STATUSES)
        return conn.execute(
            f"UPDATE wake_events SET status = 'cancelled', updated_at_ms = ? WHERE room_id = ? AND status IN ({statuses})",
            (ts, room_id, *PENDING_WAKE_STATUSES),
        ).rowcount

    def cancel_queued_wakes(self, room_id: str = DEFAULT_ROOM_ID) -> int:
        with closing(self._connect()) as conn:
            return self._cancel_queued_wakes(conn, room_id, now_ms())

    # ── Git Checkpoints & Conversation Rewind ─────────────────────────────────

    def get_room_max_seq(self, room_id: str = DEFAULT_ROOM_ID) -> int:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS m FROM messages WHERE room_id = ?", (room_id,)).fetchone()
            return int(row["m"]) if row else 0

    def get_global_activity_watermark(self) -> tuple[int, int, int]:
        """Fast lightweight watermark (max_msg_seq, max_room_updated_ms, max_board_seq) for WebSocket push."""
        with closing(self._connect()) as conn:
            m_row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS s FROM messages").fetchone()
            r_row = conn.execute("SELECT COALESCE(MAX(updated_at_ms), 0) AS u FROM rooms").fetchone()
            b_row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS b FROM swarm_board_posts").fetchone()
            return (
                int(m_row["s"]) if m_row else 0,
                int(r_row["u"]) if r_row else 0,
                int(b_row["b"]) if b_row else 0,
            )

    def add_checkpoint(
        self,
        *,
        cp_id: str,
        room_id: str,
        msg_seq: int = 0,
        task_id: str = "",
        label: str = "",
        sender: str = "",
        cwd: str = "",
        workspace_cwd: str = "",
        git_ref: str = "",
        commit_sha: str = "",
        head_sha: str = "",
        branch: str = "",
        summary: str = "",
        created_at_ms: int | None = None,
    ) -> dict[str, Any]:
        ts = int(created_at_ms or now_ms())
        cid = cp_id or f"cp_{uuid.uuid4().hex[:10]}"
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO checkpoints
                    (id, room_id, msg_seq, task_id, label, sender, cwd, workspace_cwd, git_ref, commit_sha, head_sha, branch, summary, created_at_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    room_id,
                    int(msg_seq or 0),
                    task_id or "",
                    (label or "")[:200],
                    sender or "",
                    cwd or "",
                    workspace_cwd or "",
                    git_ref or "",
                    commit_sha or "",
                    head_sha or "",
                    branch or "",
                    (summary or "")[:300],
                    ts,
                ),
            )
        return {
            "id": cid,
            "roomId": room_id,
            "msgSeq": int(msg_seq or 0),
            "taskId": task_id or "",
            "label": (label or "")[:200],
            "sender": sender or "",
            "cwd": cwd or "",
            "workspaceCwd": workspace_cwd or "",
            "gitRef": git_ref or "",
            "commitSha": commit_sha or "",
            "headSha": head_sha or "",
            "branch": branch or "",
            "summary": (summary or "")[:300],
            "createdAtMs": ts,
        }

    def list_checkpoints(self, room_id: str = DEFAULT_ROOM_ID, limit: int = 30) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit or 30), 80))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT id, room_id, msg_seq, task_id, label, sender, cwd, workspace_cwd, git_ref, commit_sha, head_sha, branch, summary, created_at_ms
                FROM checkpoints
                WHERE room_id = ?
                ORDER BY created_at_ms DESC
                LIMIT ?
                """,
                (room_id, capped),
            ).fetchall()
            return [
                {
                    "id": r["id"],
                    "roomId": r["room_id"],
                    "msgSeq": int(r["msg_seq"]),
                    "taskId": r["task_id"],
                    "label": r["label"],
                    "sender": r["sender"],
                    "cwd": r["cwd"],
                    "workspaceCwd": r["workspace_cwd"],
                    "gitRef": r["git_ref"],
                    "commitSha": r["commit_sha"],
                    "headSha": r["head_sha"],
                    "branch": r["branch"],
                    "summary": r["summary"],
                    "createdAtMs": int(r["created_at_ms"]),
                }
                for r in rows
            ]

    def get_checkpoint(self, cp_id: str, room_id: str = DEFAULT_ROOM_ID) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            r = conn.execute(
                """
                SELECT id, room_id, msg_seq, task_id, label, sender, cwd, workspace_cwd, git_ref, commit_sha, head_sha, branch, summary, created_at_ms
                FROM checkpoints
                WHERE id = ? AND room_id = ?
                """,
                (cp_id, room_id),
            ).fetchone()
            if not r:
                return None
            return {
                "id": r["id"],
                "roomId": r["room_id"],
                "msgSeq": int(r["msg_seq"]),
                "taskId": r["task_id"],
                "label": r["label"],
                "sender": r["sender"],
                "cwd": r["cwd"],
                "workspaceCwd": r["workspace_cwd"],
                "gitRef": r["git_ref"],
                "commitSha": r["commit_sha"],
                "headSha": r["head_sha"],
                "branch": r["branch"],
                "summary": r["summary"],
                "createdAtMs": int(r["created_at_ms"]),
            }

    def rewind_room_messages(
        self, room_id: str, to_seq: int, *, expected_cwd: str | None = None, require_message: bool = False,
        expected_max_seq: int | None = None, notice: str = "",
    ) -> int:
        """Delete messages strictly after `to_seq`, cancel queued wakes, and advance relay_round."""
        ts = now_ms()
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            room = self._get_or_create_room_row(conn, room_id)
            self._require_idle(conn, room_id)
            if expected_cwd is not None and room["cwd"] != expected_cwd:
                raise ValueError("频道工作区已变更，未回退对话。")
            if expected_max_seq is not None and conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM messages WHERE room_id = ?", (room_id,),
            ).fetchone()[0] != expected_max_seq:
                raise ValueError("处理期间频道消息已变更，请刷新后重试。")
            if require_message and not conn.execute(
                "SELECT 1 FROM messages WHERE room_id = ? AND seq = ?", (room_id, to_seq),
            ).fetchone():
                raise ValueError("该消息不存在或不属于当前频道，未回退对话。")
            # Keep board sequence numbers monotonic. A rolled back instruction must
            # not reappear on a later board read or be included in an AI brief.
            conn.execute("""UPDATE swarm_board_posts SET text='（已回退）', mentions_json='[]',
                            screenshots_json='[]',is_done=0,author='system'
                            WHERE room_id=? AND seq IN (
                              SELECT CAST(substr(meta,8) AS INTEGER) FROM messages
                              WHERE room_id=? AND seq>? AND meta GLOB 'swarm:#[0-9]*:*')""",
                         (room_id,room_id,int(to_seq)))
            deleted = conn.execute(
                "DELETE FROM messages WHERE room_id = ? AND seq > ?",
                (room_id, int(to_seq)),
            ).rowcount
            relay_round = max(ts, int(room["relay_round"]) + 1)
            conn.execute(
                """UPDATE rooms SET relay_hop_count=0, relay_round=?,updated_at_ms=?,rewind_at_ms=?,
                   commander_generation=commander_generation+1, codex_thread_id='',codex_cli_session_id='',
                   claude_cli_session_id='',ag_ide_conversation_id='',ag_conversation_id='',ag_context_tokens=0,
                   swarm_done=1 WHERE id=?""",
                (relay_round, ts, ts, room_id),
            )
            self._cancel_queued_wakes(conn, room_id, ts)
            self._discard_swarm_wakes(conn, room_id)
            conn.execute("DELETE FROM swarm_reviews WHERE room_id=?", (room_id,))
            conn.execute("UPDATE swarm_members SET session_ref='',last_read_seq=MAX(last_read_seq,parked_since_seq) WHERE room_id=?", (room_id,))
            conn.execute("""UPDATE tasks SET status='cancelled',handoff_status='cancelled',updated_at_ms=?
                            WHERE room_id=? AND (status='pending' OR status LIKE 'awaiting_%'
                            OR handoff_status LIKE 'awaiting_%')""", (ts, room_id))
            conn.execute("""UPDATE swarm_commands SET status='failed',error='已回退',updated_at_ms=?
                            WHERE room_id=? AND status='pending'""", (ts, room_id))
            if notice:
                self._insert_message(
                    conn, room_id, "system", "时光机", "relay_notice", notice, "", "checkpoint_rollback", None, ts,
                )
            return int(deleted)

    def delete_task_and_messages_for_test(self, task_id: str) -> None:
        """Helper used only by smoke tests to keep the user's room spotless."""
        with closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM wake_events WHERE task_id = ?", (task_id,))
            conn.execute("DELETE FROM token_ledger WHERE task_id = ?", (task_id,))
            conn.execute("DELETE FROM messages WHERE task_id = ?", (task_id,))
            conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))

    # ===== Swarm v3.0 Storage (Dynamic Roster, Channels, #seq Board) =====

    @staticmethod
    def _row_to_swarm_member(row: sqlite3.Row) -> dict[str, Any]:
        try:
            chans = json.loads(row["channels_json"] or '["main"]')
            if not isinstance(chans, list) or not chans:
                chans = ["main"]
        except Exception:
            chans = ["main"]
        if "main" not in chans:
            chans = ["main", *chans]
        return {
            "roomId": row["room_id"],
            "name": row["name"],
            "role": row["role"],
            "vendor": row["vendor"],
            "engine": row["engine"],
            "model": row["model"],
            "effort": row["effort"],
            "permMode": row["perm_mode"],
            "sessionRef": row["session_ref"],
            "workspaceMode": row["workspace_mode"],
            "workspacePath": row["workspace_path"],
            "workspaceBranch": row["workspace_branch"],
            "baseCommit": row["base_commit"],
            "state": row["state"],
            "brief": row["brief"],
            "groupName": row["group_name"],
            "channels": [str(c) for c in chans],
            "parkedSinceSeq": int(row["parked_since_seq"] or 0),
            "parkedMentionsOnly": bool(row["parked_mentions_only"]),
            "lastReadSeq": int(row["last_read_seq"] or 0),
            "lastPostSeq": int(row["last_post_seq"] or 0),
            "lastPostMs": int(row["last_post_ms"] or 0),
            "activeStartedMs": int(row["active_started_ms"] or 0),
            "quotaError": row["quota_error"] or "",
            "lastError": row["last_error"] or "",
            "retryAfterMs": int(row["retry_after_ms"] or 0),
            "createdAtMs": int(row["created_at_ms"] or 0),
            "updatedAtMs": int(row["updated_at_ms"] or 0),
        }

    @staticmethod
    def _row_to_swarm_post(row: sqlite3.Row) -> dict[str, Any]:
        try:
            mentions = json.loads(row["mentions_json"] or "[]")
            if not isinstance(mentions, list):
                mentions = []
        except Exception:
            mentions = []
        try:
            shots = json.loads(row["screenshots_json"] or "[]")
            if not isinstance(shots, list):
                shots = []
        except Exception:
            shots = []
        return {
            "roomId": row["room_id"],
            "seq": int(row["seq"]),
            "channel": row["channel"] or "main",
            "author": row["author"],
            "mentions": [str(m) for m in mentions],
            "text": row["text"],
            "isDone": bool(row["is_done"]),
            "screenshots": shots,
            "tsMs": int(row["ts_ms"] or 0),
        }

    @staticmethod
    def _remember_work_sessions(conn: sqlite3.Connection, room_id: str) -> None:
        # Keep identity across commander changes, transfers and session resets. Model IDs are not identities.
        conn.execute("""INSERT OR IGNORE INTO swarm_work_sessions (room_id,session_ref)
                        SELECT room_id,session_ref FROM swarm_members
                        WHERE room_id=? AND role IN ('coordinator','worker') AND session_ref<>''""", (room_id,))
        row = conn.execute("SELECT * FROM rooms WHERE id=?", (room_id,)).fetchone()
        if row:
            room = HubStore._row_to_room(row)
            refs = [room.get(key) for key in ("codexThreadId", "codexCliSessionId", "agConversationId",
                                               "agIdeConversationId", "claudeCliSessionId")]
            conn.executemany("INSERT OR IGNORE INTO swarm_work_sessions VALUES (?,?)",
                             [(room_id, ref) for ref in refs if ref])

    def ensure_default_swarm_state(self, room_id: str = DEFAULT_ROOM_ID) -> dict[str, Any]:
        """Ensure `main` channel and default roster members (migrated from room's 3-end config) exist."""
        room = self.get_or_create_room(room_id)
        # Most callers only read. Do not acquire the writer lock on every status refresh.
        with self._reading() as conn:
            if conn.execute("""
                SELECT 1 WHERE EXISTS (SELECT 1 FROM swarm_channels WHERE room_id=? AND channel='main')
                AND EXISTS (SELECT 1 FROM swarm_members WHERE room_id=? AND name='coordinator')
            """, (room_id, room_id)).fetchone():
                return room
        ts = now_ms()
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT OR IGNORE INTO swarm_channels (room_id, channel, topic, creator, archived, created_at_ms)
                VALUES (?, 'main', '主协同频道', 'coordinator', 0, ?)
                """,
                (room_id, ts),
            )
            existing = {
                str(r["name"])
                for r in conn.execute("SELECT name FROM swarm_members WHERE room_id = ?", (room_id,)).fetchall()
            }
            if "coordinator" not in existing:
                cmd_vendor, _ = room_roles(room)
                c_eng, c_model, c_eff, c_perm, c_ref = self._coordinator_profile_for_vendor(room, cmd_vendor)
                conn.execute(
                    """
                    INSERT OR IGNORE INTO swarm_members
                        (room_id, name, role, vendor, engine, model, effort, perm_mode, session_ref,
                         workspace_mode, workspace_path, state, channels_json, parked_mentions_only,
                         created_at_ms, updated_at_ms)
                    VALUES (?, 'coordinator', 'coordinator', ?, ?, ?, ?, ?, ?, 'inherit', ?, 'waiting', '["main"]', 1, ?, ?)
                    """,
                    (
                        room_id,
                        cmd_vendor,
                        c_eng,
                        c_model,
                        c_eff,
                        c_perm,
                        c_ref,
                        str(room.get("cwd") or DEFAULT_CWD),
                        ts,
                        ts,
                    ),
                )
        return room

    @staticmethod
    def _coordinator_profile_for_vendor(room: dict[str, Any], vendor: str) -> tuple[str, str, str, str, str]:
        v = str(vendor or "antigravity").strip().lower()
        if v == "claude":
            return (
                str(room.get("claudeEngine") or "cli"),
                str(room.get("claudeModel") or "claude-opus-5-5"),
                str(room.get("claudeEffort") or ""),
                str(room.get("claudePermMode") or "readonly_plan"),
                str(room.get("claudeCliSessionId") or ""),
            )
        if v == "codex":
            return (
                str(room.get("codexEngine") or "app_server"),
                str(room.get("codexModel") or "gpt-6.3-astra"),
                str(room.get("codexEffort") or ""),
                "full_access",
                str(room.get("codexCliSessionId") or room.get("codexThreadId") or ""),
            )
        ag_eng = str(room.get("agEngine") or "ide_chat")
        ag_ref = str(room.get("agIdeConversationId") if ag_eng == "ide_chat" else room.get("agConversationId") or "")
        return (
            ag_eng,
            str(room.get("agModel") or DEFAULT_AG_MODEL),
            str(room.get("agEffort") or ""),
            str(room.get("agPermMode") or "readonly_commander"),
            ag_ref,
        )

    def sync_swarm_coordinator_vendor(
        self,
        room_id: str,
        commander: str,
        *,
        announce_handoff: bool = True,
    ) -> dict[str, Any]:
        """Seamlessly switch the Swarm `coordinator` member to the new commander vendor without interrupting workers."""
        new_vendor = str(commander or "antigravity").strip().lower()
        if new_vendor not in VALID_COMMANDERS:
            new_vendor = "antigravity"
        room = self.get_or_create_room(room_id)
        ts = now_ms()
        old_vendor = ""
        updated = False
        c_eng, c_model, c_eff, c_perm, c_ref = self._coordinator_profile_for_vendor(room, new_vendor)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT vendor FROM swarm_members WHERE room_id = ? AND name = 'coordinator'",
                (room_id,),
            ).fetchone()
            if row is not None:
                old_vendor = str(row["vendor"] or "antigravity").strip().lower()
                conn.execute(
                    """
                    UPDATE swarm_members
                    SET vendor = ?, engine = ?, model = ?, effort = ?, perm_mode = ?, session_ref = ?, updated_at_ms = ?
                    WHERE room_id = ? AND name = 'coordinator'
                    """,
                    (new_vendor, c_eng, c_model, c_eff, c_perm, c_ref, ts, room_id),
                )
                updated = True
        if updated and announce_handoff and room.get("swarmEnabled") and old_vendor and old_vendor != new_vendor:
            lbl = {"antigravity": "Antigravity", "claude": "Claude", "codex": "Codex"}
            old_lbl = lbl.get(old_vendor, old_vendor)
            new_lbl = lbl.get(new_vendor, new_vendor)
            try:
                self.add_swarm_post(
                    room_id,
                    "coordinator",
                    f"👑 总指挥平滑交接：{old_lbl} → {new_lbl}（运行中成员保持不断线，后续 @coordinator 与验收汇总均自动路由至 {new_lbl}）。",
                    channel="main",
                    mentions=[],
                    mirror_to_messages=True,
                    author_vendor=new_vendor,
                )
            except Exception:
                pass
        return {"updated": updated, "oldVendor": old_vendor, "newVendor": new_vendor}

    @contextmanager
    def _swarm_write(
        self, room_id: str, conn: sqlite3.Connection | None = None,
    ) -> Iterator[sqlite3.Connection]:
        if conn is not None:
            # The enclosing admission owns the transaction and all its startup posts.
            yield conn
            return
        self.ensure_default_swarm_state(room_id)
        with closing(self._connect()) as owned, owned:
            owned.execute("BEGIN IMMEDIATE")
            room = owned.execute("SELECT maintenance_until_ms FROM rooms WHERE id=?", (room_id,)).fetchone()
            if not room or room[0] > now_ms():
                raise ValueError("频道已删除或正在维护。")
            yield owned

    @contextmanager
    def swarm_admission(
        self, room_id: str, names: list[str], role: str, group_name: str = "",
    ) -> Iterator[sqlite3.Connection]:
        """Recheck and admit the whole batch in one transaction across UI and MCP hosts."""
        if not 1 <= len(names) <= SWARM_MAX_WORKERS or len(set(names)) != len(names):
            raise ValueError(f"每批可添加 1–{SWARM_MAX_WORKERS} 名成员，成员名不能重复。")
        with self._swarm_write(room_id) as conn:
            room = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
            if room is None:
                raise ValueError(f"Room has been deleted: {room_id}")
            if room["maintenance_until_ms"] > now_ms():
                raise ValueError("正在回退或删除频道，暂时无法派单。")
            live = conn.execute("SELECT name,group_name FROM swarm_members WHERE room_id=? AND state!='killed'", (room_id,))
            if any(r["group_name"] in names or (group_name and group_name == r["name"]) for r in live):
                raise ValueError("成员名与编组名冲突，请换名。")
            if role in ("worker", "verifier"):
                limit = self._row_to_room(room)["swarmMaxWorkers"]
                used = conn.execute(
                    """SELECT COUNT(*) FROM swarm_members WHERE room_id = ?
                       AND role IN ('worker', 'verifier') AND state != 'killed'""", (room_id,),
                ).fetchone()[0]
                if used + len(names) > limit:
                    raise ValueError(
                        f"频道席位不足，已用 {used}/{limit}，本次需新增 {len(names)} 席。"
                        "请在设置中调高上限或减少本次人数。"
                    )
            placeholders = ",".join("?" for _ in names)
            duplicate = conn.execute(
                f"SELECT name FROM swarm_members WHERE room_id = ? AND name IN ({placeholders}) LIMIT 1",
                (room_id, *names),
            ).fetchone()
            if duplicate:
                raise ValueError(f"成员名 {duplicate['name']} 已被使用，请更换名称。")
            conn.execute(
                "UPDATE rooms SET swarm_enabled = 1, swarm_done = 0, updated_at_ms = ? WHERE id = ?",
                (now_ms(), room_id),
            )
            self._remember_work_sessions(conn, room_id)
            yield conn

    def upsert_swarm_member(
        self,
        room_id: str,
        name: str,
        *,
        role: str = "worker",
        vendor: str = "antigravity",
        engine: str = "agy_cli",
        model: str = "",
        effort: str = "",
        perm_mode: str = "full_access",
        session_ref: str = "",
        workspace_mode: str = "inherit",
        workspace_path: str = "",
        workspace_branch: str = "",
        base_commit: str = "",
        state: str = "waiting",
        brief: str = "",
        group_name: str = "",
        channels: list[str] | None = None,
        parked_since_seq: int = 0,
        parked_mentions_only: bool = True,
        wake_narrator: bool = False,
        _conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        clean_name = (name or "").strip().lower()
        if clean_name != "coordinator" and not SWARM_NAME_RE.match(clean_name):
            raise ValueError(f"Invalid swarm member name: {name!r} (use lowercase a-z, 0-9, -, _, max 24 chars)")
        if role not in VALID_SWARM_ROLES:
            raise ValueError(f"Invalid swarm role: {role!r}")
        if role == "verifier":
            perm_mode = "readonly_plan"
        if vendor not in VALID_TARGETS and vendor != "api":
            raise ValueError(f"Invalid swarm vendor: {vendor!r}")
        if workspace_mode not in VALID_SWARM_WORKSPACES:
            raise ValueError(f"Invalid workspaceMode: {workspace_mode!r}")
        if state not in VALID_SWARM_STATES:
            raise ValueError(f"Invalid swarm state: {state!r}")

        chan_list = ["main"]
        for ch in (channels or []):
            c = str(ch).strip().lstrip("#").lower()
            if c and c not in chan_list:
                chan_list.append(c)
        ts = now_ms()
        with self._swarm_write(room_id, _conn) as conn:
            for c in chan_list:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO swarm_channels (room_id, channel, topic, creator, archived, created_at_ms)
                    VALUES (?, ?, '', 'coordinator', 0, ?)
                    """,
                    (room_id, c, ts),
                )
            conn.execute(
                """
                INSERT INTO swarm_members
                    (room_id, name, role, vendor, engine, model, effort, perm_mode, session_ref,
                     workspace_mode, workspace_path, workspace_branch, base_commit, state, brief,
                     group_name, channels_json, parked_since_seq, parked_mentions_only,
                     last_read_seq, last_post_seq, last_post_ms, active_started_ms, quota_error,
                     created_at_ms, updated_at_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, '', ?, ?)
                ON CONFLICT(room_id, name) DO UPDATE SET
                    role = excluded.role,
                    vendor = excluded.vendor,
                    engine = excluded.engine,
                    model = excluded.model,
                    effort = excluded.effort,
                    perm_mode = excluded.perm_mode,
                    session_ref = CASE WHEN excluded.session_ref != '' THEN excluded.session_ref ELSE swarm_members.session_ref END,
                    workspace_mode = excluded.workspace_mode,
                    workspace_path = excluded.workspace_path,
                    workspace_branch = excluded.workspace_branch,
                    base_commit = excluded.base_commit,
                    state = excluded.state,
                    brief = CASE WHEN excluded.brief != '' THEN excluded.brief ELSE swarm_members.brief END,
                    group_name = excluded.group_name,
                    channels_json = excluded.channels_json,
                    updated_at_ms = excluded.updated_at_ms
                """,
                (
                    room_id,
                    clean_name,
                    role,
                    vendor,
                    engine,
                    model,
                    effort,
                    perm_mode,
                    session_ref,
                    workspace_mode,
                    workspace_path,
                    workspace_branch,
                    base_commit,
                    state,
                    brief,
                    group_name,
                    json.dumps(chan_list, ensure_ascii=False),
                    int(parked_since_seq),
                    1 if parked_mentions_only else 0,
                    int(parked_since_seq),
                    ts if state == "working" else 0,
                    ts,
                    ts,
                ),
            )
            if role == "worker" and _conn is None:
                self._remember_work_sessions(conn, room_id)
            if wake_narrator:
                self._insert_swarm_command(conn, room_id, "wake_narrator", clean_name, {})
            row = conn.execute(
                "SELECT * FROM swarm_members WHERE room_id = ? AND name = ?",
                (room_id, clean_name),
            ).fetchone()
            return self._row_to_swarm_member(row)

    def get_swarm_member(self, room_id: str, name: str) -> dict[str, Any] | None:
        clean_name = (name or "").strip().lower()
        if not clean_name:
            return None
        with self._reading() as conn:
            row = conn.execute(
                "SELECT * FROM swarm_members WHERE room_id = ? AND name = ?",
                (room_id, clean_name),
            ).fetchone()
            return self._row_to_swarm_member(row) if row else None

    def list_swarm_members(
        self, room_id: str, *, include_killed: bool = True, ensure: bool = True,
    ) -> list[dict[str, Any]]:
        if ensure:
            self.ensure_default_swarm_state(room_id)
        with self._reading() as conn:
            if include_killed:
                rows = conn.execute(
                    "SELECT * FROM swarm_members WHERE room_id = ? ORDER BY CASE WHEN name = 'coordinator' THEN 0 ELSE 1 END, created_at_ms ASC, name ASC",
                    (room_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM swarm_members WHERE room_id = ? AND state != 'killed' ORDER BY CASE WHEN name = 'coordinator' THEN 0 ELSE 1 END, created_at_ms ASC, name ASC",
                    (room_id,),
                ).fetchall()
            members = [self._row_to_swarm_member(r) for r in rows]
            cur_ms = now_ms()
            expired_names: list[str] = []
            for mem in members:
                if mem["state"] in ("waiting", "stopped"):
                    w_txt = mem["quotaError"] or mem["lastError"]
                    if w_txt and is_swarm_warning_expired(w_txt, mem["updatedAtMs"], cur_ms):
                        expired_names.append(mem["name"])
                        mem["quotaError"] = ""
                        mem["lastError"] = ""
                        mem["retryAfterMs"] = 0
            if expired_names:
                try:
                    with closing(self._connect()) as writer, writer:
                        writer.executemany(
                            "UPDATE swarm_members SET last_error = '', quota_error = '', retry_after_ms = 0, updated_at_ms = ? WHERE room_id = ? AND name = ? AND state IN ('waiting', 'stopped')",
                            [(cur_ms, room_id, nm) for nm in expired_names],
                        )
                except Exception:
                    pass
            return members

    def update_swarm_member(self, room_id: str, name: str, **fields: Any) -> dict[str, Any] | None:
        clean_name = (name or "").strip().lower()
        col_map = {
            "role": "role",
            "vendor": "vendor",
            "engine": "engine",
            "model": "model",
            "effort": "effort",
            "permMode": "perm_mode",
            "perm_mode": "perm_mode",
            "sessionRef": "session_ref",
            "session_ref": "session_ref",
            "workspaceMode": "workspace_mode",
            "workspacePath": "workspace_path",
            "workspaceBranch": "workspace_branch",
            "baseCommit": "base_commit",
            "state": "state",
            "brief": "brief",
            "groupName": "group_name",
            "channels": "channels_json",
            "parkedSinceSeq": "parked_since_seq",
            "parkedMentionsOnly": "parked_mentions_only",
            "lastReadSeq": "last_read_seq",
            "lastPostSeq": "last_post_seq",
            "lastPostMs": "last_post_ms",
            "activeStartedMs": "active_started_ms",
            "quotaError": "quota_error",
            "lastError": "last_error",
            "retryAfterMs": "retry_after_ms",
        }
        updates: list[str] = []
        values: list[Any] = []
        for k, v in fields.items():
            if k not in col_map or v is None:
                continue
            col = col_map[k]
            if col == "state":
                if v not in VALID_SWARM_STATES:
                    raise ValueError(f"Invalid swarm state: {v!r}")
            elif col == "channels_json":
                cl = ["main"]
                for ch in (v if isinstance(v, list) else []):
                    c = str(ch).strip().lstrip("#").lower()
                    if c and c not in cl:
                        cl.append(c)
                v = json.dumps(cl, ensure_ascii=False)
            elif col == "parked_mentions_only":
                v = 1 if bool(v) else 0
            elif col in (
                "parked_since_seq", "last_read_seq", "last_post_seq", "last_post_ms", "active_started_ms", "retry_after_ms",
            ):
                v = max(0, int(v))
            updates.append(f"{col} = ?")
            values.append(v)
        if not updates:
            return self.get_swarm_member(room_id, clean_name)
        ts = now_ms()
        updates.append("updated_at_ms = ?")
        values.append(ts)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                f"UPDATE swarm_members SET {', '.join(updates)} WHERE room_id = ? AND name = ?",
                (*values, room_id, clean_name),
            )
            if fields.get("sessionRef") or fields.get("session_ref"):
                conn.execute("""INSERT OR IGNORE INTO swarm_work_sessions
                                SELECT room_id,session_ref FROM swarm_members
                                WHERE room_id=? AND name=? AND role IN ('coordinator','worker') AND session_ref<>''""",
                             (room_id, clean_name))
            if fields.get("state") == "killed":
                conn.execute("DELETE FROM swarm_pending_wakes WHERE room_id = ? AND member_name = ?", (room_id, clean_name))
            elif fields.get("parkedSinceSeq") is not None:
                conn.execute(
                    "DELETE FROM swarm_pending_wakes WHERE room_id = ? AND member_name = ? AND seq <= ?",
                    (room_id, clean_name, int(fields["parkedSinceSeq"])),
                )
            row = conn.execute(
                "SELECT * FROM swarm_members WHERE room_id = ? AND name = ?",
                (room_id, clean_name),
            ).fetchone()
            return self._row_to_swarm_member(row) if row else None

    @staticmethod
    def _discard_swarm_wakes(conn: sqlite3.Connection, room_id: str) -> None:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='swarm_private_messages'").fetchone():
            conn.execute("DELETE FROM swarm_private_messages WHERE room_id=?", (room_id,))
        # Cancel the backlog before a later user message can reopen the room.
        conn.execute("DELETE FROM swarm_plans WHERE room_id=?", (room_id,))
        conn.execute("DELETE FROM swarm_approvals WHERE room_id=?", (room_id,))
        conn.execute("""UPDATE swarm_commands SET status='failed', error='蜂群已停止或频道已回退',updated_at_ms=?
                        WHERE room_id=? AND status='pending' AND action IN
                        ('launch','wake_monitor','wake_narrator','board_post','kickoff','add','retry','review')""",
                     (now_ms(), room_id))
        conn.execute("DELETE FROM swarm_pending_wakes WHERE room_id = ?", (room_id,))
        conn.execute(
            """UPDATE swarm_members SET parked_since_seq = (
                   SELECT COALESCE(MAX(seq), 0) FROM swarm_board_posts WHERE room_id = ?)
               WHERE room_id = ? AND role IN ('worker', 'verifier') AND state != 'killed'""",
            (room_id, room_id),
        )

    def _queue_swarm_wakes(
        self, conn: sqlite3.Connection, room_id: str, seq: int, author: str, channel: str, mentions: list[str],
    ) -> None:
        # Persist recipients atomically with the post. A filtered board read can
        # advance lastReadSeq before the scheduler sees an earlier, unrelated post.
        tokens = {str(m).lower() for m in mentions}
        rows = conn.execute(
            """SELECT m.* FROM swarm_members m JOIN rooms r ON r.id = m.room_id
               WHERE m.room_id = ? AND m.role IN ('worker','verifier') AND m.state != 'killed'
                 AND m.parked_since_seq < ? AND r.swarm_enabled AND NOT r.swarm_done""",
            (room_id, seq),
        )
        conn.executemany(
            "INSERT OR IGNORE INTO swarm_pending_wakes(room_id, member_name, seq) VALUES (?, ?, ?)",
            [(room_id, row["name"], seq) for row in rows
             if swarm_post_targets(self._row_to_swarm_member(row), author, channel, tokens)],
        )

    def pending_swarm_workers(self, room_id: str) -> set[str]:
        with self._reading() as conn:
            return {row[0] for row in conn.execute(
                "SELECT DISTINCT member_name FROM swarm_pending_wakes WHERE room_id = ?", (room_id,),
            )}

    def pending_swarm_posts(self, room_id: str, name: str, limit: int) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """SELECT p.* FROM swarm_pending_wakes w
                   JOIN swarm_board_posts p ON p.room_id = w.room_id AND p.seq = w.seq
                   WHERE w.room_id = ? AND w.member_name = ? AND NOT EXISTS (
                       SELECT 1 FROM swarm_commands c WHERE c.room_id = w.room_id AND c.member_name = w.member_name
                         AND c.action = 'launch' AND c.status IN ('pending','running'))
                   ORDER BY w.seq LIMIT ?""",
                (room_id, name, limit),
            )
            return [self._row_to_swarm_post(row) for row in rows]

    def acknowledge_swarm_posts(self, room_id: str, name: str, posts: list[dict[str, Any]]) -> None:
        if not posts:
            return
        seqs = [int(p["seq"]) for p in posts]
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany(
                "DELETE FROM swarm_pending_wakes WHERE room_id = ? AND member_name = ? AND seq = ?",
                [(room_id, name, seq) for seq in seqs],
            )
            conn.execute(
                """UPDATE swarm_members SET last_read_seq = MAX(last_read_seq, ?), updated_at_ms = ?
                   WHERE room_id = ? AND name = ?""",
                (max(seqs), now_ms(), room_id, name),
            )

    def start_swarm_member_turn(
        self, room_id: str, name: str, started_ms: int, read_seq: int, *, wake_seqs: tuple[int, ...] = (),
    ) -> bool:
        with closing(self._connect()) as conn, conn:
            if wake_seqs:
                conn.execute("BEGIN IMMEDIATE")
                # A concurrent explicit board read, stop or other host may have
                # consumed this batch while we were building the prompt.
                queued = conn.execute(
                    "SELECT seq FROM swarm_pending_wakes WHERE room_id = ? AND member_name = ? ORDER BY seq LIMIT ?",
                    (room_id, name, len(wake_seqs)),
                )
                if tuple(row[0] for row in queued) != wake_seqs:
                    return False
            return conn.execute(
                """
                UPDATE swarm_members SET state = 'working', active_started_ms = ?, last_read_seq = MAX(last_read_seq, ?),
                    last_error = '', quota_error = '', updated_at_ms = ?
                WHERE room_id = ? AND name = ? AND state IN ('waiting', 'stopped') AND retry_after_ms <= ?
                AND NOT EXISTS(SELECT 1 FROM swarm_reviews v WHERE v.room_id=swarm_members.room_id
                    AND v.worker=swarm_members.name AND v.status='superseded')
                AND NOT EXISTS(SELECT 1 FROM swarm_plans p WHERE p.room_id=swarm_members.room_id
                    AND p.planner='handoff:'||swarm_members.name AND p.status IN ('queued','awaiting_approval','approved'))
                AND EXISTS(SELECT 1 FROM rooms WHERE id=swarm_members.room_id
                    AND swarm_enabled=1 AND swarm_done=0 AND maintenance_until_ms<=?)
                """,
                (started_ms, read_seq, started_ms, room_id, name, started_ms, now_ms()),
            ).rowcount == 1

    def clear_swarm_member_warning(self, room_id: str, name: str) -> dict[str, Any] | None:
        clean_name = (name or "").strip().lower()
        if not clean_name:
            return None
        ts = now_ms()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                UPDATE swarm_members
                SET last_error = '', quota_error = '', retry_after_ms = 0, updated_at_ms = ?
                WHERE room_id = ? AND name = ?
                """,
                (ts, room_id, clean_name),
            )
            row = conn.execute(
                "SELECT * FROM swarm_members WHERE room_id = ? AND name = ?",
                (room_id, clean_name),
            ).fetchone()
            return self._row_to_swarm_member(row) if row else None

    def clear_stale_swarm_warnings(self) -> int:
        """Clear legacy transient errors and expired quota/rate-limit warnings left on idle members."""
        ts = now_ms()
        with closing(self._connect()) as conn, conn:
            cleared = conn.execute(
                """
                UPDATE swarm_members
                SET last_error = '', retry_after_ms = 0, updated_at_ms = ?
                WHERE state IN ('waiting', 'stopped') AND (
                    last_error LIKE 'Reconnecting...%'
                    OR last_error = '[Errno 32] Broken pipe'
                )
                """,
                (ts,),
            ).rowcount
            rows = conn.execute(
                """
                SELECT room_id, name, quota_error, last_error, updated_at_ms
                FROM swarm_members
                WHERE state IN ('waiting', 'stopped') AND (quota_error != '' OR last_error != '')
                """
            ).fetchall()
            expired = [
                (ts, r["room_id"], r["name"])
                for r in rows
                if is_swarm_warning_expired(str(r["quota_error"] or r["last_error"] or ""), int(r["updated_at_ms"] or 0), ts)
            ]
            if expired:
                conn.executemany(
                    "UPDATE swarm_members SET last_error = '', quota_error = '', retry_after_ms = 0, updated_at_ms = ? WHERE room_id = ? AND name = ?",
                    expired,
                )
                cleared += len(expired)
            return int(cleared)

    @staticmethod
    def _insert_swarm_command(
        conn: sqlite3.Connection, room_id: str, action: str, member_name: str, payload: dict[str, Any],
    ) -> int:
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        ts = now_ms()
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO swarm_commands (room_id, action, member_name, payload_json, created_at_ms, updated_at_ms)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (room_id, action, member_name, encoded, ts, ts),
        )
        if cursor.rowcount:
            return int(cursor.lastrowid or 0)
        row = conn.execute(
            """
            SELECT id FROM swarm_commands
            WHERE room_id = ? AND action = ? AND member_name = ?
              AND (
                action IN ('launch', 'wake_narrator')
                OR (payload_json = ? AND (status IN ('pending', 'running') OR action = 'board_post'))
              )
            """,
            (room_id, action, member_name, encoded),
        ).fetchone()
        return int(row["id"])

    def enqueue_swarm_command(self, room_id: str, action: str, member_name: str, **payload: Any) -> int:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            return self._insert_swarm_command(conn, room_id, action, member_name, payload)

    def claim_swarm_command(self, pid: int, room_id: str | None = None) -> dict[str, Any] | None:
        ts = now_ms()
        with self._reading() as conn:
            # Test with a read first so idle ticks don't take a SQLite write lock.
            if not conn.execute(
                "SELECT 1 FROM swarm_commands WHERE status IN ('pending', 'running') LIMIT 1",
            ).fetchone():
                return None
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute(
                "SELECT 1 FROM runtime_state WHERE id = 1 AND ui_bridge_pid != ? AND ui_bridge_alive_until_ms > ?",
                (pid, ts),
            ).fetchone():
                return None
            conn.execute(
                """
                UPDATE swarm_commands SET status = 'failed', error = 'Command owner did not confirm execution',
                    updated_at_ms = ?
                WHERE status = 'running' AND updated_at_ms <= ?
                """,
                (ts, ts - SWARM_COMMAND_STALE_MS),
            )
            row = conn.execute(
                """
                SELECT c.* FROM swarm_commands c JOIN rooms r ON r.id = c.room_id
                WHERE c.status = 'pending' AND r.maintenance_until_ms <= CAST(strftime('%s','now') AS INTEGER)*1000 AND (? IS NULL OR c.room_id = ?)
                  AND NOT EXISTS (
                    SELECT 1 FROM swarm_commands active WHERE active.room_id = c.room_id AND active.status = 'running'
                  )
                ORDER BY c.id LIMIT 1
                """,
                (room_id, room_id),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE swarm_commands SET status = 'running', claimed_by = ?, updated_at_ms = ? WHERE id = ?",
                (pid, ts, row["id"]),
            )
            payload = json.loads(row["payload_json"])
            if row["action"] == "board_post" and not payload.get("workersQueued"):
                # The previous release queued only the board command, so preserve
                # outstanding deliveries when upgrading with a live backlog.
                post = conn.execute(
                    "SELECT * FROM swarm_board_posts WHERE room_id = ? AND seq = ?",
                    (row["room_id"], payload.get("seq")),
                ).fetchone()
                if post:
                    self._queue_swarm_wakes(conn, row["room_id"], post["seq"], post["author"],
                                            post["channel"], self._row_to_swarm_post(post)["mentions"])
            return {
                "id": int(row["id"]), "roomId": row["room_id"], "action": row["action"],
                "name": row["member_name"], "payload": payload,
            }

    def finish_swarm_command(
        self, command_id: int, pid: int, error: str = "", result: dict[str, Any] | None = None
    ) -> None:
        res_str = ""
        if result is not None:
            try:
                # Large teams exceed 32k. Slicing the serialized string destroys the receipt.
                res_str = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
            except Exception:
                res_str = ""
        with closing(self._connect()) as conn:
            conn.execute(
                """
                UPDATE swarm_commands SET status = ?, error = ?, result_json = ?, updated_at_ms = ?
                WHERE id = ? AND claimed_by = ? AND status = 'running'
                """,
                ("failed" if error else "done", error[:2000], res_str, now_ms(), command_id, pid),
            )

    def get_swarm_command(self, command_id: int) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM swarm_commands WHERE id = ?", (int(command_id),)).fetchone()
            if row is None:
                return None
            res_obj: dict[str, Any] | None = None
            raw_res = str(row["result_json"] or "") if "result_json" in row.keys() else ""
            if raw_res:
                try:
                    parsed = json.loads(raw_res)
                    if isinstance(parsed, dict):
                        res_obj = parsed
                except Exception:
                    res_obj = None
            return {
                "id": int(row["id"]),
                "roomId": row["room_id"],
                "action": row["action"],
                "name": row["member_name"],
                "status": row["status"],
                "error": row["error"],
                "result": res_obj,
                "createdAtMs": int(row["created_at_ms"] or 0),
                "updatedAtMs": int(row["updated_at_ms"] or 0),
            }

    def reset_orphaned_working_members(
        self,
        active_keys: set[tuple[str, str]] | None = None,
        *,
        min_age_ms: int = 0,
    ) -> list[tuple[str, str]]:
        """Reset swarm_members stuck in 'working' when their owning subprocess no longer exists."""
        live = active_keys or set()
        now = now_ms()
        reset: list[tuple[str, str]] = []
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT room_id, name, active_started_ms, updated_at_ms FROM swarm_members WHERE state = 'working'"
            ).fetchall()
            for r in rows:
                key = (str(r["room_id"]), str(r["name"]))
                if key in live:
                    continue
                started = int(r["active_started_ms"] or r["updated_at_ms"] or 0)
                if min_age_ms > 0 and started > 0 and (now - started) < min_age_ms:
                    continue
                conn.execute(
                    "UPDATE swarm_members SET state = 'waiting', active_started_ms = 0, updated_at_ms = ? WHERE room_id = ? AND name = ?",
                    (now, key[0], key[1]),
                )
                reset.append(key)
        return reset

    def create_swarm_channel(
        self, room_id: str, channel: str, *, topic: str = "", creator: str = "coordinator"
    ) -> dict[str, Any]:
        clean = (channel or "").strip().lstrip("#").lower()
        if not clean or not SWARM_CHANNEL_RE.match(clean):
            raise ValueError(f"Invalid channel name: {channel!r}")
        self.ensure_default_swarm_state(room_id)
        ts = now_ms()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO swarm_channels (room_id, channel, topic, creator, archived, created_at_ms)
                VALUES (?, ?, ?, ?, 0, ?)
                ON CONFLICT(room_id, channel) DO UPDATE SET
                    topic = CASE WHEN excluded.topic != '' THEN excluded.topic ELSE swarm_channels.topic END,
                    archived = 0
                """,
                (room_id, clean, (topic or "").strip()[:120], (creator or "coordinator").strip(), ts),
            )
            row = conn.execute(
                "SELECT * FROM swarm_channels WHERE room_id = ? AND channel = ?",
                (room_id, clean),
            ).fetchone()
            return {
                "roomId": row["room_id"],
                "channel": row["channel"],
                "topic": row["topic"],
                "creator": row["creator"],
                "archived": bool(row["archived"]),
                "createdAtMs": int(row["created_at_ms"] or 0),
            }

    def archive_swarm_channel(self, room_id: str, channel: str) -> dict[str, Any]:
        clean = (channel or "").strip().lstrip("#").lower()
        if clean == "main":
            raise ValueError("Cannot archive the 'main' channel")
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE swarm_channels SET archived = 1 WHERE room_id = ? AND channel = ?",
                (room_id, clean),
            )
            row = conn.execute(
                "SELECT * FROM swarm_channels WHERE room_id = ? AND channel = ?",
                (room_id, clean),
            ).fetchone()
            if row is None:
                raise ValueError(f"Channel not found: #{clean}")
            return {
                "roomId": row["room_id"],
                "channel": row["channel"],
                "topic": row["topic"],
                "creator": row["creator"],
                "archived": bool(row["archived"]),
                "createdAtMs": int(row["created_at_ms"] or 0),
            }

    def list_swarm_channels(self, room_id: str, *, members: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        if members is None:
            members = self.list_swarm_members(room_id, include_killed=False)
        sub_counts: dict[str, int] = {}
        for m in members:
            for ch in m["channels"]:
                sub_counts[ch] = sub_counts.get(ch, 0) + 1
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT * FROM swarm_channels WHERE room_id = ? ORDER BY CASE WHEN channel = 'main' THEN 0 ELSE 1 END, created_at_ms ASC",
                (room_id,),
            ).fetchall()
            return [
                {
                    "roomId": r["room_id"],
                    "channel": r["channel"],
                    "topic": r["topic"],
                    "creator": r["creator"],
                    "archived": bool(r["archived"]),
                    "subscribers": sub_counts.get(r["channel"], 0),
                    "createdAtMs": int(r["created_at_ms"] or 0),
                }
                for r in rows
            ]

    @staticmethod
    def _require_reviews_complete(conn: sqlite3.Connection, rid: str) -> None:
        open_review = conn.execute(
            """SELECT r.worker FROM swarm_reviews r JOIN swarm_members m
               ON m.room_id=r.room_id AND m.name=r.worker
               WHERE r.room_id=? AND r.status NOT IN ('approved','merged','superseded')
               AND m.state!='killed' LIMIT 1""", (rid,),
        ).fetchone()
        if open_review:
            raise PermissionError(f"{open_review[0]} 尚未通过独立验收。派单者不能代为结项。")

    def coordinator_done(self, rid: str, done: bool) -> None:
        with self._swarm_write(rid) as conn:
            if done:
                self._require_reviews_complete(conn, rid)
                self._discard_swarm_wakes(conn, rid)
            conn.execute("UPDATE rooms SET swarm_done=?,updated_at_ms=? WHERE id=?", (int(done), now_ms(), rid))

    def completed_swarm_members(self, room_id: str) -> set[str]:
        """Count all current seats' reports, independently of the paged board and screenshot window."""
        with self._reading() as conn:
            rows = conn.execute("""
                SELECT DISTINCT m.name FROM swarm_members m
                JOIN swarm_board_posts p ON p.room_id=m.room_id AND p.author=m.name
                WHERE m.room_id=? AND m.role IN ('worker','verifier') AND m.state NOT IN ('killed','working')
                  AND p.is_done=1 AND p.ts_ms>=m.created_at_ms
            """, (room_id,))
            return {r[0] for r in rows}

    def get_swarm_board_head(self, room_id: str) -> int:
        with self._reading() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS head FROM swarm_board_posts WHERE room_id = ?",
                (room_id,),
            ).fetchone()
            return int(row["head"] or 0) if row else 0

    def add_swarm_post(
        self,
        room_id: str,
        author: str,
        text: str,
        *,
        channel: str = "main",
        mentions: list[str] | None = None,
        is_done: bool = False,
        screenshots: list[dict[str, str]] | None = None,
        mirror_to_messages: bool = True,
        author_vendor: str = "",
        startup_member: str = "",
        fork_from_session: str = "",
        coordination_note: bool = False,
        receipt_only: bool = False,
        _conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        clean_author = (author or "coordinator").strip().lower()
        clean_ch = (channel or "main").strip().lstrip("#").lower() or "main"
        body = (text or "").strip()
        if not body:
            raise ValueError("Board post text cannot be empty")
        ts = now_ms()
        with self._swarm_write(room_id, _conn) as conn:
            quiet = False
            if not startup_member and re.search(r"\[(?:pass|rework)\]", body, re.I):
                # Signed review replies remain visible. In confirmation mode they cannot
                # wake the dispatcher or an author merely mentioned in the evidence.
                quiet = bool(conn.execute(
                    """SELECT 1 FROM swarm_members m JOIN rooms r ON r.id=m.room_id
                       WHERE m.room_id=? AND m.name=? AND m.role='verifier'
                       AND r.ag_orchestrate_mode='confirm_before_dispatch'""", (room_id, clean_author)
                ).fetchone())
            if coordination_note and clean_author == "coordinator":
                if is_done or startup_member:
                    raise PermissionError("进度留言不能结项或启动成员，请使用对应的管理或派单操作。")
                policy = conn.execute("SELECT ag_orchestrate_mode FROM rooms WHERE id=?", (room_id,)).fetchone()
                quiet = not policy or policy[0] == "confirm_before_dispatch"
                if quiet and mentions:
                    raise PermissionError("本频道派单前须确认，请通过 hub_swarm 申请派单。进度留言请去掉点名。")
            ch_row = conn.execute(
                "SELECT archived FROM swarm_channels WHERE room_id = ? AND channel = ?",
                (room_id, clean_ch),
            ).fetchone()
            if ch_row is not None and bool(ch_row["archived"]):
                raise ValueError(f"Channel #{clean_ch} is archived and read-only")
            if ch_row is None:
                conn.execute(
                    "INSERT OR IGNORE INTO swarm_channels (room_id, channel, topic, creator, archived, created_at_ms) VALUES (?, ?, '', ?, 0, ?)",
                    (room_id, clean_ch, clean_author, ts),
                )
            head_row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS head FROM swarm_board_posts WHERE room_id = ?",
                (room_id,),
            ).fetchone()
            next_seq = int(head_row["head"] or 0) + 1
            conn.execute(
                """
                INSERT INTO swarm_board_posts
                    (room_id, seq, channel, author, mentions_json, text, is_done, screenshots_json, ts_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    room_id,
                    next_seq,
                    clean_ch,
                    clean_author,
                    json.dumps(mentions or [], ensure_ascii=False),
                    body,
                    1 if is_done else 0,
                    json.dumps(screenshots or [], ensure_ascii=False),
                    ts,
                ),
            )
            conn.execute(
                """
                UPDATE swarm_members
                SET last_post_seq = ?, last_post_ms = ?,
                    last_read_seq = CASE WHEN role IN ('worker', 'verifier') THEN last_read_seq
                                         ELSE MAX(last_read_seq, ?) END, updated_at_ms = ?
                WHERE room_id = ? AND name = ?
                """,
                (next_seq, ts, next_seq, ts, room_id, clean_author),
            )
            if not startup_member and clean_author == "coordinator" and mentions:
                self._remember_work_sessions(conn, room_id)
            if startup_member:
                conn.execute(
                    """
                    UPDATE swarm_members SET parked_since_seq = ?, last_read_seq = ?, updated_at_ms = ?
                    WHERE room_id = ? AND name = ?
                    """,
                    (next_seq, next_seq, ts, room_id, startup_member),
                )
                owner = self._row_to_room(conn.execute("SELECT * FROM rooms WHERE id=?", (room_id,)).fetchone())
                self._insert_swarm_command(
                    conn, room_id, "launch", startup_member, {"forkFromSession": fork_from_session,
                    "_commanderGeneration": owner["commanderGeneration"], "_commanderVendor": room_roles(owner)[0]},
                )
            # A host receipt is visible in the feed but cannot launch a second worker turn.
            quiet = quiet or receipt_only
            command_id = "" if quiet else self._insert_swarm_command(
                conn, room_id, "board_post", "", {"seq": next_seq, "workersQueued": True})
            if clean_author == "coordinator" and is_done and not mentions:
                self._require_reviews_complete(conn, room_id)
                conn.execute("UPDATE rooms SET swarm_done = 1 WHERE id = ?", (room_id,))
                self._discard_swarm_wakes(conn, room_id)
            elif clean_author in ("coordinator", "user") and mentions:
                conn.execute("UPDATE rooms SET swarm_done = 0 WHERE id = ?", (room_id,))
            if not quiet:
                self._queue_swarm_wakes(conn, room_id, next_seq, clean_author, clean_ch, mentions or [])
            if mirror_to_messages:
                m_sender = author_vendor or (
                    "panel" if clean_author == "user" else "antigravity" if clean_author == "coordinator" else "antigravity"
                )
                if not author_vendor:
                    mem_row = conn.execute(
                        "SELECT vendor FROM swarm_members WHERE room_id = ? AND name = ?",
                        (room_id, clean_author),
                    ).fetchone()
                    if mem_row is not None and mem_row["vendor"]:
                        m_sender = str(mem_row["vendor"])
                m_kind = "user" if clean_author == "user" else "assistant"
                ch_tag = f" #{clean_ch}" if clean_ch != "main" else ""
                m_title = f"#{next_seq}{ch_tag} · {clean_author}"
                conn.execute(
                    """
                    INSERT INTO messages (room_id, sender, sender_name, kind, title, meta, text, task_id, ts_ms)
                    VALUES (?, ?, ?, ?, ?, ?, ?, '', ?)
                    """,
                    (
                        room_id,
                        m_sender,
                        "我" if clean_author == "user" else clean_author,
                        m_kind,
                        m_title,
                        f"swarm:#{next_seq}:{clean_ch}",
                        body,
                        ts,
                    ),
                )
                conn.execute("UPDATE rooms SET updated_at_ms = ? WHERE id = ?", (ts, room_id))
            row = conn.execute(
                "SELECT * FROM swarm_board_posts WHERE room_id = ? AND seq = ?",
                (room_id, next_seq),
            ).fetchone()
            return {**self._row_to_swarm_post(row), "commandId": command_id}

    def read_swarm_board(
        self,
        room_id: str,
        *,
        since: int = 0,
        channel: str = "",
        member_channels: list[str] | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        capped = max(1, min(int(limit or 100), 300))
        since_i = max(0, int(since or 0))
        ch = (channel or "").strip().lstrip("#").lower()
        with self._reading() as conn:
            head_row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS head FROM swarm_board_posts WHERE room_id = ?",
                (room_id,),
            ).fetchone()
            head = int(head_row["head"] or 0) if head_row else 0

            if ch and ch != "*":
                rows = conn.execute(
                    """
                    SELECT * FROM swarm_board_posts
                    WHERE room_id = ? AND seq > ? AND channel = ?
                    ORDER BY seq ASC LIMIT ?
                    """,
                    (room_id, since_i, ch, capped + 1),
                ).fetchall()
            elif member_channels is not None and ch != "*":
                allowed = ["main"]
                for mc in member_channels:
                    c = str(mc).strip().lstrip("#").lower()
                    if c and c not in allowed:
                        allowed.append(c)
                ph = ", ".join("?" for _ in allowed)
                rows = conn.execute(
                    f"""
                    SELECT * FROM swarm_board_posts
                    WHERE room_id = ? AND seq > ? AND channel IN ({ph})
                    ORDER BY seq ASC LIMIT ?
                    """,
                    (room_id, since_i, *allowed, capped + 1),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM swarm_board_posts
                    WHERE room_id = ? AND seq > ?
                    ORDER BY seq ASC LIMIT ?
                    """,
                    (room_id, since_i, capped + 1),
                ).fetchall()

            has_more = len(rows) > capped
            posts = [self._row_to_swarm_post(r) for r in rows[:capped]]
            return {"posts": posts, "head": head, "hasMore": has_more}
