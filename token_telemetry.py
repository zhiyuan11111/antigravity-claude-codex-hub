#!/usr/bin/env python3
"""Fast, zero-dependency token telemetry collector for Codex + Claude collaboration.

Reads Codex's native SQLite indices (`state_5.sqlite`, `thread_history_1.sqlite`)
and seeks directly to rollout tails / byte-offsets + O(log N) timestamp bisection
so warm queries across gigabytes of rollouts stay under ~5ms.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any


MODEL_DISPLAY_MAP: dict[str, str] = {
    "gpt-6.2-astra": "GPT-6.2-Astra",
    "gpt-6.2-sol": "GPT-6.2-Sol",
    "gpt-6.1-terra": "GPT-6.1 Terra",
    "gpt-6.1-sol": "GPT-6.1-Sol",
    "gpt-6-astra": "GPT-6-Astra",
    "gpt-6-sol": "GPT-6-Sol",
    "gpt-6-luna": "GPT-6-Luna",
    "gpt-5.6-luna": "GPT-5.6-Luna",
    # Antigravity native models
    "gemini-4-neon-xhigh": "Gemini 4 Neon (XHigh)",
    "gemini-4-neon-high": "Gemini 4 Neon (High)",
    "gemini-4-neon-medium": "Gemini 4 Neon (Medium)",
    "gemini-4-neon-low": "Gemini 4 Neon (Low)",
    "gemini-4-carbon-high": "Gemini 4 Carbon (High)",
    "gemini-4-carbon-medium": "Gemini 4 Carbon (Medium)",
    "gemini-4-carbon-low": "Gemini 4 Carbon (Low)",
    "gemini-4-hydrogen-xhigh": "Gemini 4 Hydrogen (XHigh)",
    "gemini-4-hydrogen-high": "Gemini 4 Hydrogen (High)",
    "gemini-4-hydrogen-medium": "Gemini 4 Hydrogen (Medium)",
    "gemini-4-hydrogen-low": "Gemini 4 Hydrogen (Low)",
    "gemini-pro-orchestrator-neon": "Orchestrator (Neon)",
    "gemini-pro-orchestrator": "Orchestrator (Carbon)",
    "gemini-pro-orchestrator-argon": "Orchestrator (Argon)",
    "claude-opus-5-5-high": "Claude Opus 5.5 (High)",
    "claude-opus-5-5-medium": "Claude Opus 5.5 (Medium)",
    "claude-opus-5-5-low": "Claude Opus 5.5 (Low)",
    "claude-sonnet-5-5-high": "Claude Sonnet 5.5 (High)",
    "claude-sonnet-5-5-medium": "Claude Sonnet 5.5 (Medium)",
    "claude-sonnet-5-5-low": "Claude Sonnet 5.5 (Low)",
}


def format_model_display(model_id: str) -> str:
    clean = (model_id or "").strip()
    if not clean:
        return "Unknown"
    low = clean.lower()
    if low in MODEL_DISPLAY_MAP:
        return MODEL_DISPLAY_MAP[low]
    if low.startswith("claude") or any(k in low for k in ("sonnet", "opus", "haiku")):
        return clean if clean.lower().startswith("claude") else f"Claude {clean}"
    return clean


def _clean_win_path(raw: str | None) -> Path | None:
    if not raw:
        return None
    s = str(raw).strip()
    if s.startswith("\\\\?\\"):
        s = s[4:]
    return Path(s) if s else None


def _open_ro_sqlite(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=1.5)
        conn.row_factory = sqlite3.Row
        return conn
    except Exception:
        return None


def _parse_iso_ts_s(ts_str: str | None) -> float | None:
    if not ts_str or not isinstance(ts_str, str):
        return None
    try:
        s = ts_str.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def _extract_usage_dict(raw: Any) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    inp = int(raw.get("input_tokens") or 0)
    cached = int(raw.get("cached_input_tokens") or 0)
    out = int(raw.get("output_tokens") or 0)
    reasoning = int(raw.get("reasoning_output_tokens") or 0)
    total = int(raw.get("total_tokens") or (inp + out))
    if total <= 0 and inp <= 0 and out <= 0:
        return None
    return {
        "input_tokens": inp,
        "cached_input_tokens": min(inp, cached),
        "output_tokens": out,
        "reasoning_output_tokens": reasoning,
        "total_tokens": total,
    }


def _zero_usage() -> dict[str, int]:
    return {
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0,
        "reasoning_output_tokens": 0,
        "total_tokens": 0,
    }


def _sub_usage(curr: dict[str, int], base: dict[str, int]) -> dict[str, int]:
    inp = max(0, curr["input_tokens"] - base["input_tokens"])
    cached = max(0, min(inp, curr["cached_input_tokens"] - base["cached_input_tokens"]))
    out = max(0, curr["output_tokens"] - base["output_tokens"])
    reasoning = max(0, curr["reasoning_output_tokens"] - base["reasoning_output_tokens"])
    total = max(0, curr["total_tokens"] - base["total_tokens"])
    if total == 0 and (inp > 0 or out > 0):
        total = inp + out
    return {
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "output_tokens": out,
        "reasoning_output_tokens": reasoning,
        "total_tokens": total,
    }


def _read_line_ts_at(fh: Any, offset: int, size: int) -> tuple[int, str | None]:
    """Read the first complete JSONL line starting at or after `offset` and return (line_start, iso_ts)."""
    if offset >= size:
        return size, None
    fh.seek(offset)
    if offset > 0:
        fh.readline()
    pos = fh.tell()
    if pos >= size:
        return size, None
    for _ in range(12):
        line_start = fh.tell()
        raw = fh.readline(8192)
        if not raw:
            break
        try:
            text = raw.decode("utf-8", errors="replace")
            idx = text.find('"timestamp"')
            if idx != -1:
                q1 = text.find('"', idx + 11)
                q2 = text.find('"', q1 + 1) if q1 != -1 else -1
                if q1 != -1 and q2 != -1:
                    ts_val = text[q1 + 1 : q2]
                    if len(ts_val) >= 19 and ts_val[4] == "-":
                        return line_start, ts_val
        except Exception:
            pass
    return pos, None


class TokenTelemetryCollector:
    """Thread-safe incremental token telemetry reader for Codex rollouts + Claude ledger."""

    def __init__(self, codex_home: Path) -> None:
        self._codex_home = codex_home
        self._lock = threading.RLock()
        self._tail_cache: dict[str, tuple[int, int, dict[str, Any]]] = {}
        self._boundary_cache: dict[tuple[str, str], dict[str, int]] = {}
        self._turn_cache: dict[str, dict[str, Any]] = {}
        self._turn_ctx_cache: dict[str, tuple[str, str]] = {}
        self._last_thread_rate: dict[str, float] = {}
        self._threads_cache: tuple[float, list[dict[str, Any]]] = (0.0, [])
        self._claude_jsonl_cache: dict[str, tuple[int, int, list[dict[str, Any]]]] = {}

    def _scan_claude_cli_jsonl(self, month_epoch: int, today_epoch: int, recorded_session_ids: set[str]) -> tuple[int, int, list[dict[str, Any]]]:
        """Incrementally read local ~/.claude/projects/**/*.jsonl for CLI sessions not in hub ledger."""
        projects_dir = Path.home() / ".claude" / "projects"
        if not projects_dir.is_dir():
            return 0, 0, []
        month_add = 0
        today_add = 0
        extra_entries: list[dict[str, Any]] = []
        try:
            files = list(projects_dir.glob("*/*.jsonl"))
        except OSError:
            return 0, 0, []
        for path in files[:200]:
            if path.stem in recorded_session_ids:
                continue
            try:
                st = path.stat()
                if st.st_mtime < month_epoch:
                    continue
                mtime_ns, size = st.st_mtime_ns, st.st_size
            except OSError:
                continue
            key = str(path)
            with self._lock:
                cached = self._claude_jsonl_cache.get(key)
            if cached and cached[0] == mtime_ns and cached[1] == size:
                recs = cached[2]
            else:
                recs = []
                seen_msg_ids: set[str] = set()
                try:
                    with path.open("r", encoding="utf-8", errors="replace") as fh:
                        for line in fh:
                            if '"usage"' not in line or '"assistant"' not in line:
                                continue
                            try:
                                obj = json.loads(line)
                            except json.JSONDecodeError:
                                continue
                            if not isinstance(obj, dict) or obj.get("type") != "assistant":
                                continue
                            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                            mid = str(msg.get("id") or "")
                            if mid and mid in seen_msg_ids:
                                continue
                            u = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
                            if not u:
                                continue
                            if mid:
                                seen_msg_ids.add(mid)
                            inp = int(u.get("input_tokens") or 0)
                            c_rd = int(u.get("cache_read_input_tokens") or 0)
                            c_wr = int(u.get("cache_creation_input_tokens") or 0)
                            out = int(u.get("output_tokens") or 0)
                            gross_in = inp + c_rd + c_wr
                            tot = gross_in + out
                            if tot <= 0:
                                continue
                            ts_s = _parse_iso_ts_s(obj.get("timestamp")) or st.st_mtime
                            recs.append({
                                "ts": int(ts_s),
                                "model": str(msg.get("model") or "Claude CLI"),
                                "input_tokens": gross_in,
                                "cached_input_tokens": c_rd,
                                "output_tokens": out,
                                "total_tokens": tot,
                            })
                except OSError:
                    recs = []
                with self._lock:
                    self._claude_jsonl_cache[key] = (mtime_ns, size, recs)
            for rec in recs:
                if rec["ts"] >= month_epoch:
                    month_add += rec["total_tokens"]
                    if rec["ts"] >= today_epoch:
                        today_add += rec["total_tokens"]
                    extra_entries.append(rec)
        return today_add, month_add, extra_entries

    def get_thread_permissions(self, thread_id: str) -> dict[str, str]:
        """Read approval_mode & sandbox_policy for a Codex thread from state_5.sqlite."""
        default_perms = {"approvalPolicy": "on-request", "sandbox": "workspace-write"}
        if not thread_id:
            return default_perms
        conn = _open_ro_sqlite(self._codex_home / "state_5.sqlite")
        if conn is None:
            return default_perms
        try:
            row = conn.execute(
                "SELECT approval_mode, sandbox_policy FROM threads WHERE id = ?",
                (thread_id,),
            ).fetchone()
            if row is None:
                return default_perms
            approval = str(row["approval_mode"] or "").strip() or "on-request"
            raw_sb = str(row["sandbox_policy"] or "").strip()
            sandbox = "workspace-write"
            if raw_sb:
                try:
                    sb_obj = json.loads(raw_sb)
                    if isinstance(sb_obj, dict):
                        stype = str(sb_obj.get("type") or "").strip().lower()
                        if stype == "disabled":
                            sandbox = "danger-full-access"
                        elif stype == "managed":
                            fs = sb_obj.get("file_system") if isinstance(sb_obj.get("file_system"), dict) else {}
                            entries = fs.get("entries") if isinstance(fs.get("entries"), list) else []
                            has_write = any(
                                isinstance(e, dict) and str(e.get("access") or "").lower() == "write"
                                for e in entries
                            )
                            sandbox = "workspace-write" if has_write else "read-only"
                except json.JSONDecodeError:
                    pass
            return {"approvalPolicy": approval, "sandbox": sandbox}
        except Exception:
            return default_perms
        finally:
            conn.close()

    def _list_codex_threads(self, force: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            ts, cached = self._threads_cache
            if not force and now - ts < 2.5 and cached:
                return cached
        conn = _open_ro_sqlite(self._codex_home / "state_5.sqlite")
        if conn is None:
            return []
        try:
            rows = conn.execute(
                """
                SELECT id, model, tokens_used, created_at, updated_at, rollout_path
                FROM threads
                ORDER BY updated_at DESC
                """
            ).fetchall()
            out = [
                {
                    "id": str(r["id"] or ""),
                    "model": str(r["model"] or ""),
                    "tokens_used": int(r["tokens_used"] or 0),
                    "created_at": int(r["created_at"] or 0),
                    "updated_at": int(r["updated_at"] or 0),
                    "rollout_path": str(r["rollout_path"] or ""),
                }
                for r in rows
            ]
            with self._lock:
                self._threads_cache = (now, out)
            return out
        except Exception:
            return []
        finally:
            conn.close()

    def _read_rollout_tail(self, raw_path: str) -> dict[str, Any]:
        path = _clean_win_path(raw_path)
        if path is None or not path.is_file():
            return {}
        try:
            st = path.stat()
            mtime_ns, size = st.st_mtime_ns, st.st_size
        except OSError:
            return {}

        key = str(path)
        with self._lock:
            cached = self._tail_cache.get(key)
            if cached and cached[0] == mtime_ns and cached[1] == size:
                return cached[2]

        total_usage: dict[str, int] | None = None
        last_usage: dict[str, int] | None = None
        latest_turn_id = ""
        latest_turn_usage: dict[str, int] | None = None
        rate_limits_info: dict[str, Any] | None = None
        context_window = 258400
        recent_rate = 0.0
        last_model = ""
        last_effort = ""

        # Read up to 192 KB first; expand to 512 KB if no token event or rate pair found in 192 KB.
        for window_bytes in (196608, 524288):
            try:
                with path.open("rb") as fh:
                    start = max(0, size - window_bytes)
                    fh.seek(start)
                    data = fh.read()
                lines = data.decode("utf-8", errors="replace").splitlines()
                if start > 0 and lines:
                    lines = lines[1:]
            except OSError:
                break

            last_tool_out_ts: float | None = None
            rates: list[float] = []

            for line in lines:
                if '"token_count"' not in line and '"token_usage_record"' not in line and '"turn_context"' not in line and '"custom_tool_call_output"' not in line and '"function_call_output"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                otype = obj.get("type")
                payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}

                if otype == "response_item" and payload.get("type") in ("custom_tool_call_output", "function_call_output"):
                    last_tool_out_ts = _parse_iso_ts_s(obj.get("timestamp"))
                elif otype == "turn_context":
                    if payload.get("model"):
                        last_model = str(payload["model"])
                    eff_val = str(payload.get("effort") or "").strip()
                    if not eff_val:
                        cm = payload.get("collaboration_mode")
                        if isinstance(cm, dict) and isinstance(cm.get("settings"), dict):
                            eff_val = str(cm["settings"].get("reasoning_effort") or "").strip()
                    if eff_val:
                        last_effort = eff_val
                elif otype == "event_msg" and payload.get("type") == "token_count":
                    info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
                    tu = _extract_usage_dict(info.get("total_token_usage"))
                    lu = _extract_usage_dict(info.get("last_token_usage"))
                    if tu:
                        total_usage = tu
                    if lu:
                        last_usage = lu
                    if isinstance(info.get("model_context_window"), int) and info["model_context_window"] > 0:
                        context_window = info["model_context_window"]
                    rl = payload.get("rate_limits")
                    if isinstance(rl, dict):
                        prim = rl.get("primary") if isinstance(rl.get("primary"), dict) else {}
                        sec = rl.get("secondary") if isinstance(rl.get("secondary"), dict) else {}
                        creds = rl.get("credits") if isinstance(rl.get("credits"), dict) else {}
                        if prim.get("used_percent") is not None:
                            try:
                                used_pct = round(float(prim["used_percent"]), 1)
                                bal_val = None
                                if creds.get("has_credits") and creds.get("balance") is not None:
                                    try:
                                        bal_val = round(float(creds["balance"]), 1)
                                    except (ValueError, TypeError):
                                        bal_val = None
                                sec_used: float | None = None
                                sec_rem: float | None = None
                                sec_win = 0
                                sec_reset = 0
                                if sec.get("used_percent") is not None:
                                    try:
                                        sec_used = round(float(sec["used_percent"]), 1)
                                        sec_rem = round(max(0.0, 100.0 - sec_used), 1)
                                        sec_win = int(sec.get("window_minutes") or 0)
                                        sec_reset = int(sec.get("resets_at") or 0)
                                    except (ValueError, TypeError):
                                        sec_used = None
                                rate_limits_info = {
                                    "usedPct": used_pct,
                                    "remainingPct": round(max(0.0, 100.0 - used_pct), 1),
                                    "windowMinutes": int(prim.get("window_minutes") or 0),
                                    "resetsAt": int(prim.get("resets_at") or 0),
                                    "secondaryUsedPct": sec_used,
                                    "secondaryRemainingPct": sec_rem,
                                    "secondaryWindowMinutes": sec_win,
                                    "secondaryResetsAt": sec_reset,
                                    "planType": str(rl.get("plan_type") or ""),
                                    "creditsBalance": bal_val,
                                }
                            except (ValueError, TypeError):
                                pass
                elif otype == "token_usage_record":
                    tu = _extract_usage_dict(payload.get("thread_token_usage"))
                    lu = _extract_usage_dict(payload.get("usage"))
                    turn_tu = _extract_usage_dict(payload.get("turn_token_usage"))
                    rec_tid = str(payload.get("turn_id") or "").strip()
                    if rec_tid:
                        latest_turn_id = rec_tid
                    if turn_tu:
                        latest_turn_usage = turn_tu
                    if tu:
                        total_usage = tu
                    if lu:
                        last_usage = lu
                        rec_ts = _parse_iso_ts_s(obj.get("timestamp"))
                        out_toks = lu["output_tokens"]
                        if rec_ts and last_tool_out_ts and out_toks >= 20:
                            dt = rec_ts - last_tool_out_ts
                            if 0.3 <= dt <= 60.0:
                                rates.append(out_toks / dt)
                        last_tool_out_ts = rec_ts

            if rates:
                # Use median/trimmed recent rate for stability
                rates_sorted = sorted(rates[-6:])
                recent_rate = round(rates_sorted[len(rates_sorted) // 2], 1)

            if total_usage is not None and recent_rate > 0 and latest_turn_usage is not None:
                break

        result = {
            "total": total_usage or _zero_usage(),
            "last": last_usage or _zero_usage(),
            "latestTurnId": latest_turn_id,
            "latestTurnUsage": latest_turn_usage,
            "quota": rate_limits_info,
            "contextWindow": context_window,
            "recentTokPerSec": recent_rate,
            "lastModel": last_model,
            "lastEffort": last_effort,
            "size": size,
        }
        with self._lock:
            self._tail_cache[key] = (mtime_ns, size, result)
        return result

    def get_rollout_tail_info(self, thread_id: str) -> dict[str, Any]:
        """Fast (mtime,size)-cached tail read for an active Codex thread."""
        if not thread_id:
            return {}
        threads = self._list_codex_threads()
        t_row = next((t for t in threads if t["id"] == thread_id), None)
        if not t_row or not t_row.get("rollout_path"):
            return {}
        return self._read_rollout_tail(t_row["rollout_path"])

    def get_last_rate(self, thread_id: str) -> float:
        """Return cached or fallback tok/s rate for a Codex thread."""
        if not thread_id:
            return 0.0
        with self._lock:
            cached = self._last_thread_rate.get(thread_id)
            if cached and cached > 0:
                return float(cached)
        threads = self._list_codex_threads()
        t_row = next((t for t in threads if t["id"] == thread_id), None)
        if not t_row or not t_row.get("rollout_path"):
            return 0.0
        return self._fallback_thread_rate(thread_id, t_row["rollout_path"])

    def _usage_before_utc_iso(self, raw_path: str, cutoff_iso: str) -> dict[str, int]:
        path = _clean_win_path(raw_path)
        if path is None or not path.is_file():
            return _zero_usage()
        cache_key = (str(path), cutoff_iso)
        with self._lock:
            cached = self._boundary_cache.get(cache_key)
            if cached is not None:
                return cached

        try:
            size = path.stat().st_size
            if size == 0:
                return _zero_usage()
            with path.open("rb") as fh:
                _, first_ts = _read_line_ts_at(fh, 0, size)
                if first_ts and first_ts >= cutoff_iso:
                    baseline = _zero_usage()
                    with self._lock:
                        self._boundary_cache[cache_key] = baseline
                    return baseline

                lo, hi = 0, size
                best_offset = 0
                for _ in range(28):
                    if hi - lo <= 4096:
                        break
                    mid = (lo + hi) // 2
                    pos, ts_val = _read_line_ts_at(fh, mid, size)
                    if ts_val is None:
                        hi = mid
                    elif ts_val < cutoff_iso:
                        best_offset = pos
                        lo = mid
                    else:
                        hi = mid

                # Read a 96 KB window ending right after `best_offset` to find the last cumulative total < cutoff_iso
                scan_start = max(0, best_offset - 98304)
                scan_len = min(size - scan_start, (best_offset - scan_start) + 16384)
                fh.seek(scan_start)
                chunk = fh.read(scan_len).decode("utf-8", errors="replace").splitlines()
                if scan_start > 0 and chunk:
                    chunk = chunk[1:]
        except OSError:
            return _zero_usage()

        baseline = _zero_usage()
        for line in chunk:
            if '"token_count"' not in line and '"token_usage_record"' not in line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts_str = str(obj.get("timestamp") or "")
            if ts_str and ts_str >= cutoff_iso:
                break
            otype = obj.get("type")
            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            if otype == "event_msg" and payload.get("type") == "token_count":
                info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
                tu = _extract_usage_dict(info.get("total_token_usage"))
                if tu:
                    baseline = tu
            elif otype == "token_usage_record":
                tu = _extract_usage_dict(payload.get("thread_token_usage"))
                if tu:
                    baseline = tu

        with self._lock:
            self._boundary_cache[cache_key] = baseline
        return baseline

    def _read_turn_context_at(self, fh: Any, start_off: int, turn_id: str) -> tuple[str, str]:
        with self._lock:
            cached = self._turn_ctx_cache.get(turn_id)
            if cached is not None:
                return cached
        model_val = ""
        effort_val = ""
        try:
            fh.seek(max(0, start_off))
            chunk = fh.read(49152)
            if b'"turn_context"' in chunk:
                for raw_line in chunk.decode("utf-8", errors="replace").splitlines()[:40]:
                    if '"turn_context"' not in raw_line:
                        continue
                    try:
                        obj = json.loads(raw_line)
                    except json.JSONDecodeError:
                        continue
                    if obj.get("type") != "turn_context":
                        continue
                    pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                    pl_tid = str(pl.get("turn_id") or "").strip()
                    if pl_tid and pl_tid != turn_id:
                        continue
                    m = str(pl.get("model") or "").strip()
                    e = str(pl.get("effort") or "").strip()
                    if not e:
                        cm = pl.get("collaboration_mode")
                        if isinstance(cm, dict) and isinstance(cm.get("settings"), dict):
                            e = str(cm["settings"].get("reasoning_effort") or "").strip()
                    if m or e:
                        model_val, effort_val = m, e
                        break
        except OSError:
            pass
        if model_val or effort_val:
            with self._lock:
                self._turn_ctx_cache[turn_id] = (model_val, effort_val)
        return model_val, effort_val

    def get_turns_model_map(self, thread_id: str, turn_ids: list[str]) -> dict[str, dict[str, str]]:
        """Return exact historical {model, effort} per Codex turn_id from rollout turn_context."""
        if not thread_id or not turn_ids:
            return {}
        unique_ids = list(dict.fromkeys(t for t in turn_ids if t))
        out: dict[str, dict[str, str]] = {}
        missing: list[str] = []
        with self._lock:
            for tid in unique_ids:
                cached = self._turn_ctx_cache.get(tid)
                if cached is not None:
                    out[tid] = {"model": cached[0], "effort": cached[1]}
                else:
                    missing.append(tid)
        if not missing:
            return out

        threads = self._list_codex_threads()
        t_row = next((t for t in threads if t["id"] == thread_id), None)
        if not t_row or not t_row.get("rollout_path"):
            return out
        rollout_path = _clean_win_path(t_row["rollout_path"])
        if rollout_path is None or not rollout_path.is_file():
            return out

        offsets: dict[str, int] = {}
        th_conn = _open_ro_sqlite(self._codex_home / "thread_history_1.sqlite")
        if th_conn is not None:
            try:
                placeholders = ",".join("?" for _ in missing)
                rows = th_conn.execute(
                    f"SELECT turn_id, rollout_byte_offset FROM thread_turns WHERE thread_id = ? AND turn_id IN ({placeholders})",
                    (thread_id, *missing),
                ).fetchall()
                for r in rows:
                    offsets[str(r["turn_id"])] = int(r["rollout_byte_offset"] or 0)
            except Exception:
                pass
            finally:
                th_conn.close()

        if not offsets:
            return out
        try:
            with rollout_path.open("rb") as fh:
                for tid, soff in offsets.items():
                    m, e = self._read_turn_context_at(fh, soff, tid)
                    if m or e:
                        out[tid] = {"model": m, "effort": e}
        except OSError:
            pass
        return out

    def get_turns_usage(
        self,
        thread_id: str,
        turns_raw: list[dict[str, Any]],
        active_turn_ids: set[str] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Return exact per-turn token usage & generation speed for displayed turns."""
        if not thread_id or not turns_raw:
            return {}
        turn_ids = [str(t.get("id") or "") for t in turns_raw if isinstance(t, dict) and t.get("id")]
        if not turn_ids:
            return {}

        threads = self._list_codex_threads()
        t_row = next((t for t in threads if t["id"] == thread_id), None)
        if not t_row or not t_row.get("rollout_path"):
            return {}
        rollout_path = _clean_win_path(t_row["rollout_path"])
        if rollout_path is None or not rollout_path.is_file():
            return {}

        try:
            st_roll = rollout_path.stat()
            file_size = st_roll.st_size
            file_mtime = st_roll.st_mtime
        except OSError:
            return {}

        turn_meta_db: dict[str, dict[str, Any]] = {}
        all_offsets: list[int] = []
        th_conn = _open_ro_sqlite(self._codex_home / "thread_history_1.sqlite")
        if th_conn is not None:
            try:
                rows = th_conn.execute(
                    """
                    SELECT turn_id, status, started_at, completed_at, duration_ms,
                           rollout_byte_offset, rollout_end_byte_offset
                    FROM thread_turns
                    WHERE thread_id = ?
                    ORDER BY rollout_byte_offset ASC
                    """,
                    (thread_id,),
                ).fetchall()
                for r in rows:
                    d = dict(r)
                    turn_meta_db[str(r["turn_id"])] = d
                    off_v = int(d.get("rollout_byte_offset") or 0)
                    if off_v > 0:
                        all_offsets.append(off_v)
            except Exception:
                pass
            finally:
                th_conn.close()

        all_offsets.sort()

        result: dict[str, dict[str, Any]] = {}
        try:
            with rollout_path.open("rb") as fh:
                for idx, turn in enumerate(turns_raw):
                    tid = str(turn.get("id") or "")
                    if not tid:
                        continue
                    db_m = turn_meta_db.get(tid) or {}
                    start_off = int(db_m.get("rollout_byte_offset") or 0)
                    raw_end = db_m.get("rollout_end_byte_offset")
                    end_off = int(raw_end) if raw_end is not None else 0
                    if end_off <= start_off:
                        next_start = 0
                        for cand in all_offsets:
                            if cand > start_off:
                                next_start = cand
                                break
                        if next_start <= start_off:
                            for nxt in turns_raw[idx + 1:]:
                                nxt_tid = str(nxt.get("id") or "")
                                nxt_m = turn_meta_db.get(nxt_tid) or {}
                                cand = int(nxt_m.get("rollout_byte_offset") or 0)
                                if cand > start_off:
                                    next_start = cand
                                    break
                        end_off = next_start if next_start > start_off else file_size

                    is_closed = bool(
                        db_m.get("completed_at")
                        or turn.get("completedAt")
                        or db_m.get("status") in ("completed", "interrupted")
                        or (turn.get("status") in ("completed", "interrupted") and end_off < file_size)
                    )
                    if is_closed:
                        with self._lock:
                            cached = self._turn_cache.get(tid)
                            if cached is not None:
                                result[tid] = cached
                                if cached.get("tokPerSec", 0) > 0:
                                    self._last_thread_rate[thread_id] = float(cached["tokPerSec"])
                                continue

                    # Scan backwards from end_off toward start_off (up to 8 MB in 512 KB chunks);
                    # skip decoding any chunk lacking b'"token_usage_record"' (e.g. large base64 images).
                    turn_usage: dict[str, int] | None = None
                    call_rates: list[float] = []
                    cursor_end = end_off
                    tid_bytes = tid.encode("utf-8")
                    for _win in range(16):
                        read_from = max(start_off, cursor_end - 524288)
                        read_len = max(0, cursor_end - read_from)
                        if read_len <= 0:
                            break
                        fh.seek(read_from)
                        raw_chunk = fh.read(read_len)
                        if b'"token_usage_record"' not in raw_chunk or tid_bytes not in raw_chunk:
                            if read_from <= start_off:
                                break
                            cursor_end = min(end_off, read_from + 4096)
                            continue
                        lines = raw_chunk.decode("utf-8", errors="replace").splitlines()
                        if read_from > 0 and lines:
                            lines = lines[1:]

                        prev_tool_ts: float | None = None
                        for line in lines:
                            if '"token_usage_record"' not in line and '"custom_tool_call_output"' not in line and '"function_call_output"' not in line:
                                continue
                            try:
                                obj = json.loads(line)
                            except json.JSONDecodeError:
                                continue
                            otype = obj.get("type")
                            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                            if otype == "response_item" and payload.get("type") in ("custom_tool_call_output", "function_call_output"):
                                prev_tool_ts = _parse_iso_ts_s(obj.get("timestamp"))
                            elif otype == "token_usage_record" and payload.get("turn_id") == tid:
                                tu = _extract_usage_dict(payload.get("turn_token_usage"))
                                lu = _extract_usage_dict(payload.get("usage"))
                                if tu:
                                    turn_usage = tu
                                if lu and lu["output_tokens"] >= 15:
                                    rec_ts = _parse_iso_ts_s(obj.get("timestamp"))
                                    if rec_ts and prev_tool_ts:
                                        dt = rec_ts - prev_tool_ts
                                        if 0.25 <= dt <= 60.0:
                                            call_rates.append(lu["output_tokens"] / dt)
                                    prev_tool_ts = rec_ts

                        if turn_usage is not None or read_from <= start_off:
                            break
                        cursor_end = min(end_off, read_from + 4096)

                    # Compute realistic generation speed (output_tokens / active LLM generation seconds)
                    items = turn.get("items") or []
                    cmd_ms = 0
                    agent_ms = 0
                    min_ts_ms: int | None = None
                    max_ts_ms: int | None = None
                    for it in items:
                        if not isinstance(it, dict):
                            continue
                        for tk in ("startedAtMs", "completedAtMs"):
                            tv = it.get(tk)
                            if isinstance(tv, (int, float)) and tv > 0:
                                iv = int(tv)
                                if min_ts_ms is None or iv < min_ts_ms:
                                    min_ts_ms = iv
                                if max_ts_ms is None or iv > max_ts_ms:
                                    max_ts_ms = iv
                        if it.get("type") == "commandExecution" and isinstance(it.get("durationMs"), (int, float)):
                            cmd_ms += int(it["durationMs"])
                        elif it.get("type") == "agentMessage":
                            s_ms = it.get("startedAtMs")
                            e_ms = it.get("completedAtMs")
                            if isinstance(s_ms, (int, float)) and isinstance(e_ms, (int, float)) and e_ms > s_ms:
                                agent_ms += int(e_ms - s_ms)

                    raw_s_at = db_m.get("started_at") or turn.get("startedAt")
                    started_at_ms = 0
                    if isinstance(raw_s_at, (int, float)) and raw_s_at > 0:
                        iv = int(raw_s_at)
                        started_at_ms = iv * 1000 if iv < 10**11 else iv
                    elif min_ts_ms is not None:
                        started_at_ms = min_ts_ms

                    raw_c_at = db_m.get("completed_at") or turn.get("completedAt")
                    completed_at_ms = 0
                    if isinstance(raw_c_at, (int, float)) and raw_c_at > 0:
                        iv = int(raw_c_at)
                        completed_at_ms = iv * 1000 if iv < 10**11 else iv

                    dur_ms = int(db_m.get("duration_ms") or turn.get("durationMs") or 0)
                    if dur_ms <= 0 and completed_at_ms > started_at_ms > 0:
                        dur_ms = completed_at_ms - started_at_ms
                    if dur_ms <= 0 and min_ts_ms is not None and max_ts_ms is not None and max_ts_ms > min_ts_ms:
                        dur_ms = max_ts_ms - min_ts_ms
                    if dur_ms <= 0 and started_at_ms > 0 and max_ts_ms is not None and max_ts_ms > started_at_ms:
                        dur_ms = max_ts_ms - started_at_ms

                    raw_open = (not is_closed) and (idx == len(turns_raw) - 1) and (end_off >= file_size)
                    is_latest_open = bool(
                        raw_open
                        and (
                            (active_turn_ids and tid in active_turn_ids)
                            or (time.time() - file_mtime) <= 180.0
                        )
                    )
                    if raw_open and not is_latest_open and dur_ms <= 0 and started_at_ms > 0:
                        mtime_ms = int(file_mtime * 1000)
                        if mtime_ms > started_at_ms:
                            dur_ms = mtime_ms - started_at_ms
                    turn_model, turn_effort = self._read_turn_context_at(fh, start_off, tid)

                    if not turn_usage:
                        if started_at_ms > 0 or dur_ms > 0 or turn_model:
                            result[tid] = {
                                "turnId": tid,
                                "model": turn_model,
                                "effort": turn_effort,
                                "totalTokens": 0,
                                "tokPerSec": 0.0,
                                "startedAtMs": started_at_ms,
                                "durationMs": dur_ms,
                                "running": is_latest_open,
                            }
                        continue

                    out_toks = turn_usage["output_tokens"]
                    if call_rates:
                        call_rates.sort()
                        tok_per_sec = round(call_rates[len(call_rates) // 2], 1)
                    else:
                        if dur_ms > cmd_ms + 300:
                            gen_s = max(0.5, (dur_ms - cmd_ms) / 1000.0)
                        elif agent_ms > 250 and out_toks / (agent_ms / 1000.0) <= 350.0:
                            gen_s = max(0.5, agent_ms / 1000.0)
                        else:
                            gen_s = 0.0
                        tok_per_sec = round(out_toks / gen_s, 1) if (out_toks > 0 and gen_s > 0) else 0.0
                        if tok_per_sec > 350.0:
                            tok_per_sec = self._last_thread_rate.get(thread_id, 0.0)

                    inp = turn_usage["input_tokens"]
                    cached = turn_usage["cached_input_tokens"]
                    entry = {
                        "turnId": tid,
                        "model": turn_model,
                        "effort": turn_effort,
                        "totalTokens": turn_usage["total_tokens"],
                        "inputTokens": inp,
                        "uncachedInputTokens": max(0, inp - cached),
                        "cachedInputTokens": cached,
                        "outputTokens": out_toks,
                        "cacheHitPct": round(cached / inp * 100.0, 1) if inp > 0 else 0.0,
                        "tokPerSec": tok_per_sec,
                        "startedAtMs": started_at_ms,
                        "durationMs": dur_ms,
                        "running": is_latest_open,
                    }
                    result[tid] = entry
                    if tok_per_sec > 0:
                        with self._lock:
                            self._last_thread_rate[thread_id] = tok_per_sec
                    if is_closed:
                        with self._lock:
                            self._turn_cache[tid] = entry
        except OSError:
            pass
        return result

    def get_turn_start_ms(self, thread_id: str, turn_id: str) -> int:
        """Read exact started_at (ms) for a known turn_id from thread_history_1.sqlite."""
        if not thread_id or not turn_id:
            return 0
        th_conn = _open_ro_sqlite(self._codex_home / "thread_history_1.sqlite")
        if th_conn is None:
            return 0
        try:
            row = th_conn.execute(
                "SELECT started_at FROM thread_turns WHERE thread_id = ? AND turn_id = ? LIMIT 1",
                (thread_id, turn_id),
            ).fetchone()
            if row and row["started_at"]:
                val = int(row["started_at"])
                return val * 1000 if val < 10**11 else val
        except Exception:
            pass
        finally:
            th_conn.close()
        return 0

    def get_external_active_turn(self, thread_id: str, max_idle_sec: float = 180.0) -> dict[str, Any] | None:
        """Detect an active Codex Desktop/CLI turn that started outside this bridge process."""
        if not thread_id:
            return None
        threads = self._list_codex_threads()
        raw_path = ""
        for t in threads:
            if t["id"] == thread_id:
                raw_path = t["rollout_path"]
                break
        if not raw_path:
            return None
        rollout_path = _clean_win_path(raw_path)
        if rollout_path is None or not rollout_path.is_file():
            return None
        try:
            mtime = rollout_path.stat().st_mtime
        except OSError:
            return None
        if (time.time() - mtime) > max_idle_sec:
            return None

        th_conn = _open_ro_sqlite(self._codex_home / "thread_history_1.sqlite")
        if th_conn is None:
            return None
        try:
            row = th_conn.execute(
                """
                SELECT turn_id, status, started_at, completed_at
                FROM thread_turns
                WHERE thread_id = ?
                ORDER BY rollout_byte_offset DESC, started_at DESC
                LIMIT 1
                """,
                (thread_id,),
            ).fetchone()
            if not row:
                return None
            status = str(row["status"] or "")
            if row["completed_at"] is not None or status not in ("inProgress", "in_progress", "running"):
                return None
            tid = str(row["turn_id"] or "")
            s_raw = int(row["started_at"] or 0)
            started_ms = s_raw * 1000 if 0 < s_raw < 10**11 else s_raw
            if not tid or started_ms <= 0:
                return None
            return {"turnId": tid, "startedAtMs": started_ms, "external": True}
        except Exception:
            return None
        finally:
            th_conn.close()

    def get_latest_completed_turn(self, thread_id: str) -> str | None:
        """Return the turn_id of the most recently completed turn for a Codex thread."""
        if not thread_id:
            return None
        th_conn = _open_ro_sqlite(self._codex_home / "thread_history_1.sqlite")
        if th_conn is None:
            return None
        try:
            row = th_conn.execute(
                """
                SELECT turn_id
                FROM thread_turns
                WHERE thread_id = ? AND status = 'completed'
                ORDER BY rollout_byte_offset DESC, completed_at DESC
                LIMIT 1
                """,
                (thread_id,),
            ).fetchone()
            return str(row["turn_id"]) if row and row["turn_id"] else None
        except Exception:
            return None
        finally:
            th_conn.close()

    def _fallback_thread_rate(self, thread_id: str, raw_path: str) -> float:
        with self._lock:
            cached = self._last_thread_rate.get(thread_id)
            if cached and cached > 0:
                return cached
        path = _clean_win_path(raw_path)
        if path is None or not path.is_file():
            return 0.0
        # Quick 1-shot lookup from latest completed turn in thread_turns
        th_conn = _open_ro_sqlite(self._codex_home / "thread_history_1.sqlite")
        if th_conn is not None:
            try:
                row = th_conn.execute(
                    """
                    SELECT turn_id, duration_ms, rollout_byte_offset, rollout_end_byte_offset
                    FROM thread_turns
                    WHERE thread_id = ? AND duration_ms > 500 AND rollout_end_byte_offset IS NOT NULL
                    ORDER BY rollout_byte_offset DESC
                    LIMIT 1
                    """,
                    (thread_id,),
                ).fetchone()
                if row:
                    r_end = int(row["rollout_end_byte_offset"] or 0)
                    r_start = int(row["rollout_byte_offset"] or 0)
                    dur_ms = int(row["duration_ms"] or 0)
                    tid = str(row["turn_id"] or "")
                    if r_end > r_start and dur_ms > 500:
                        with path.open("rb") as fh:
                            read_from = max(r_start, r_end - 262144)
                            fh.seek(read_from)
                            lines = fh.read(r_end - read_from).decode("utf-8", errors="replace").splitlines()
                            if read_from > 0 and lines:
                                lines = lines[1:]
                        rates: list[float] = []
                        prev_ts: float | None = None
                        out_toks = 0
                        for ln in lines:
                            if '"token_usage_record"' not in ln and '"custom_tool_call_output"' not in ln and '"function_call_output"' not in ln:
                                continue
                            try:
                                obj = json.loads(ln)
                            except json.JSONDecodeError:
                                continue
                            otype = obj.get("type")
                            pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                            if otype == "response_item" and pl.get("type") in ("custom_tool_call_output", "function_call_output"):
                                prev_ts = _parse_iso_ts_s(obj.get("timestamp"))
                            elif otype == "token_usage_record" and pl.get("turn_id") == tid:
                                tu = _extract_usage_dict(pl.get("turn_token_usage"))
                                lu = _extract_usage_dict(pl.get("usage"))
                                if tu:
                                    out_toks = tu["output_tokens"]
                                if lu and lu["output_tokens"] >= 15:
                                    rec_ts = _parse_iso_ts_s(obj.get("timestamp"))
                                    if rec_ts and prev_ts:
                                        dt = rec_ts - prev_ts
                                        if 0.25 <= dt <= 60.0:
                                            rates.append(lu["output_tokens"] / dt)
                                    prev_ts = rec_ts
                        if rates:
                            rates.sort()
                            val = round(rates[len(rates) // 2], 1)
                        elif out_toks > 0:
                            val = round(out_toks / max(1.0, dur_ms / 1000.0), 1)
                        else:
                            val = 0.0
                        if val > 0:
                            with self._lock:
                                self._last_thread_rate[thread_id] = val
                            return val
            except Exception:
                pass
            finally:
                th_conn.close()
        return 0.0

    def get_summary(
        self,
        active_thread_id: str,
        room_id: str,
        hub_store: Any,
        live_override: dict[str, Any] | None = None,
        ag_live_override: dict[str, Any] | None = None,
        tz_mode: str = "utc8",
        room: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Compute current session + today + month + per-model breakdown in <5ms warm."""
        if (tz_mode or "utc8").lower() == "utc8":
            now_local = datetime.now(timezone(timedelta(hours=8)))
        else:
            now_local = datetime.now().astimezone()
        today_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        month_local = today_local.replace(day=1)

        today_epoch = int(today_local.timestamp())
        month_epoch = int(month_local.timestamp())
        today_iso = today_local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        month_iso = month_local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")

        threads = self._list_codex_threads()

        # Current session Codex totals
        session_usage = _zero_usage()
        context_used_pct = 0.0
        context_window = 258400
        context_tokens = 0
        current_rate = 0.0
        session_models: dict[str, dict[str, Any]] = {}
        month_models: dict[str, dict[str, Any]] = {}

        def _add_model_bucket(
            buckets: dict[str, dict[str, Any]],
            model_id: str,
            provider: str,
            usage: dict[str, int],
            rate: float = 0.0,
        ) -> None:
            if usage["total_tokens"] <= 0:
                return
            key = f"{provider}:{model_id or 'unknown'}"
            b = buckets.get(key)
            if b is None:
                b = {
                    "model": model_id or "unknown",
                    "displayName": format_model_display(model_id or "unknown"),
                    "provider": provider,
                    "inputTokens": 0,
                    "cachedInputTokens": 0,
                    "outputTokens": 0,
                    "totalTokens": 0,
                    "_rates": [],
                }
                buckets[key] = b
            b["inputTokens"] += usage["input_tokens"]
            b["cachedInputTokens"] += usage["cached_input_tokens"]
            b["outputTokens"] += usage["output_tokens"]
            b["totalTokens"] += usage["total_tokens"]
            if rate > 0:
                b["_rates"].append(rate)

        today_total = 0
        month_total = 0
        quota_info: dict[str, Any] | None = None

        for t in threads:
            tid = t["id"]
            rpath = t["rollout_path"]
            model_id = t["model"] or "codex"
            created_at = t["created_at"]
            updated_at = t["updated_at"]
            is_active = bool(active_thread_id and tid == active_thread_id)

            if not is_active and updated_at < month_epoch:
                continue

            tail = self._read_rollout_tail(rpath) if rpath else {}
            if tail.get("quota") and (is_active or quota_info is None):
                quota_info = tail["quota"]
            tot = tail.get("total") or _zero_usage()
            if tot["total_tokens"] == 0 and t["tokens_used"] > 0:
                tot = {
                    "input_tokens": t["tokens_used"],
                    "cached_input_tokens": 0,
                    "output_tokens": 0,
                    "reasoning_output_tokens": 0,
                    "total_tokens": t["tokens_used"],
                }
            eff_model = tail.get("lastModel") or model_id
            rate = float(tail.get("recentTokPerSec") or 0.0)

            if is_active:
                session_usage = dict(tot)
                last_u = tail.get("last") or _zero_usage()
                context_window = int(tail.get("contextWindow") or 258400)
                context_tokens = int(last_u.get("total_tokens") or 0)
                if context_window > 0 and context_tokens > 0:
                    context_used_pct = round(min(100.0, context_tokens / context_window * 100.0), 1)
                if rate > 0:
                    current_rate = rate
                    with self._lock:
                        self._last_thread_rate[tid] = rate
                elif rpath:
                    fb_rate = self._fallback_thread_rate(tid, rpath)
                    if fb_rate > 0:
                        current_rate = fb_rate
                        rate = fb_rate
                _add_model_bucket(session_models, eff_model, "codex", tot, rate)

            if updated_at >= month_epoch:
                if created_at >= month_epoch:
                    m_delta = tot
                else:
                    m_base = self._usage_before_utc_iso(rpath, month_iso)
                    m_delta = _sub_usage(tot, m_base)
                month_total += m_delta["total_tokens"]
                _add_model_bucket(month_models, eff_model, "codex", m_delta, rate)

            if updated_at >= today_epoch:
                if created_at >= today_epoch:
                    t_delta = tot
                else:
                    t_base = self._usage_before_utc_iso(rpath, today_iso)
                    t_delta = _sub_usage(tot, t_base)
                today_total += t_delta["total_tokens"]

        # Merge Claude & Antigravity ledger entries from hub.sqlite3
        latest_ledger_rate = 0.0
        claude_quota_info: dict[str, Any] | None = None
        recorded_cli_sessions: set[str] = set()
        try:
            claude_quota_info = hub_store.get_claude_quota()
            for rm in hub_store.list_rooms():
                sid = str(rm.get("claudeCliSessionId") or "").strip()
                if sid:
                    recorded_cli_sessions.add(sid)
            room_ledger = hub_store.list_token_ledger(since_ms=0, room_id=room_id)
            for row in room_ledger:
                u = {
                    "input_tokens": row["inputTokens"],
                    "cached_input_tokens": row["cachedInputTokens"],
                    "output_tokens": row["outputTokens"],
                    "reasoning_output_tokens": 0,
                    "total_tokens": row["totalTokens"],
                }
                session_usage["input_tokens"] += u["input_tokens"]
                session_usage["cached_input_tokens"] += u["cached_input_tokens"]
                session_usage["output_tokens"] += u["output_tokens"]
                session_usage["total_tokens"] += u["total_tokens"]
                _add_model_bucket(session_models, row["model"], row["provider"], u, row["tokPerSec"])
                if float(row.get("tokPerSec") or 0) > 0:
                    latest_ledger_rate = float(row["tokPerSec"])

            month_ledger = hub_store.list_token_ledger(since_ms=month_epoch * 1000, room_id=None)
            for row in month_ledger:
                u = {
                    "input_tokens": row["inputTokens"],
                    "cached_input_tokens": row["cachedInputTokens"],
                    "output_tokens": row["outputTokens"],
                    "reasoning_output_tokens": 0,
                    "total_tokens": row["totalTokens"],
                }
                month_total += u["total_tokens"]
                if row["tsMs"] >= today_epoch * 1000:
                    today_total += u["total_tokens"]
                _add_model_bucket(month_models, row["model"], row["provider"], u, row["tokPerSec"])

            # Also include standalone Claude Code CLI sessions outside hub ledger
            cli_t_add, cli_m_add, cli_extra = self._scan_claude_cli_jsonl(month_epoch, today_epoch, recorded_cli_sessions)
            today_total += cli_t_add
            month_total += cli_m_add
            for rec in cli_extra:
                _add_model_bucket(
                    month_models,
                    rec["model"],
                    "claude",
                    {
                        "input_tokens": rec["input_tokens"],
                        "cached_input_tokens": rec["cached_input_tokens"],
                        "output_tokens": rec["output_tokens"],
                        "reasoning_output_tokens": 0,
                        "total_tokens": rec["total_tokens"],
                    },
                    0.0,
                )
        except Exception:
            pass

        if room and room.get("defaultTarget") == "antigravity":
            ag_ctx = int(room.get("agContextTokens") or 0)
            if ag_ctx > 0:
                ag_model_low = str(room.get("agModel") or "").lower()
                ag_win = 200_000 if "claude-" in ag_model_low else 1_000_000
                context_tokens = ag_ctx
                context_window = ag_win
                context_used_pct = round(min(100.0, context_tokens / context_window * 100.0), 1)
            if latest_ledger_rate > 0 and current_rate <= 0:
                current_rate = round(latest_ledger_rate, 1)

        if current_rate <= 0 and latest_ledger_rate > 0:
            current_rate = round(latest_ledger_rate, 1)

        if ag_live_override and float(ag_live_override.get("tokPerSec") or 0) > 0:
            current_rate = round(float(ag_live_override["tokPerSec"]), 1)
        elif live_override and float(live_override.get("tokPerSec") or 0) > 0:
            current_rate = round(float(live_override["tokPerSec"]), 1)

        def _finalize_buckets(buckets: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
            items = sorted(buckets.values(), key=lambda x: x["totalTokens"], reverse=True)
            grand = sum(x["totalTokens"] for x in items) or 1
            out_list: list[dict[str, Any]] = []
            for b in items[:12]:
                inp = b["inputTokens"]
                cached = b["cachedInputTokens"]
                rates_list = b.pop("_rates", [])
                avg_rate = round(sum(rates_list) / len(rates_list), 1) if rates_list else 0.0
                out_list.append(
                    {
                        "model": b["model"],
                        "displayName": b["displayName"],
                        "provider": b["provider"],
                        "totalTokens": b["totalTokens"],
                        "uncachedInputTokens": max(0, inp - cached),
                        "cachedInputTokens": cached,
                        "outputTokens": b["outputTokens"],
                        "cacheHitPct": round(cached / inp * 100.0, 1) if inp > 0 else 0.0,
                        "avgTokPerSec": avg_rate,
                        "sharePct": round(b["totalTokens"] / grand * 100.0, 1),
                    }
                )
            return out_list

        s_inp = session_usage["input_tokens"]
        s_cached = session_usage["cached_input_tokens"]
        s_out = session_usage["output_tokens"]
        s_total = session_usage["total_tokens"]

        ag_quota_info: dict[str, Any] | None = None
        try:
            import agy_bridge
            ag_quota_info = agy_bridge.get_agy_quota_cached(force_refresh=False)
        except Exception:
            ag_quota_info = None

        return {
            "session": {
                "totalTokens": s_total,
                "inputTokens": s_inp,
                "uncachedInputTokens": max(0, s_inp - s_cached),
                "cachedInputTokens": s_cached,
                "outputTokens": s_out,
                "cacheHitPct": round(s_cached / s_inp * 100.0, 1) if s_inp > 0 else 0.0,
                "contextTokens": context_tokens,
                "contextWindow": context_window,
                "contextUsedPct": context_used_pct,
            },
            "currentTokPerSec": current_rate,
            "todayTokens": today_total,
            "monthTokens": month_total,
            "quota": quota_info,
            "agQuota": ag_quota_info,
            "claudeQuota": claude_quota_info,
            "byModelSession": _finalize_buckets(session_models),
            "byModelMonth": _finalize_buckets(month_models),
            "liveTurn": live_override or None,
            "agLiveTurn": ag_live_override or None,
        }
