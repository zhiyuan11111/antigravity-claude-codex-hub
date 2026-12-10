#!/usr/bin/env python3
"""Fast, zero-dependency token telemetry collector for Codex + Claude collaboration.

Reads Codex's native SQLite indices (`state_5.sqlite`, `thread_history_1.sqlite`)
and seeks directly to rollout tails / byte-offsets + O(log N) timestamp bisection
so warm queries across gigabytes of rollouts stay under ~5ms.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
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
    "gemini-4-hydrogen-tiered-high": "Gemini 4 Hydrogen Tiered (High)",
    "gemini-pro-orchestrator-neon": "Orchestrator (Neon)",
    "gemini-pro-orchestrator": "Orchestrator (Carbon)",
    "gemini-pro-orchestrator-argon": "Orchestrator (Argon)",
    "claude-opus-5-5": "Claude Opus 5.5",
    "claude-opus-5-5-high": "Claude Opus 5.5 (High)",
    "claude-opus-5-5-medium": "Claude Opus 5.5 (Medium)",
    "claude-opus-5-5-low": "Claude Opus 5.5 (Low)",
    "claude-sonnet-5-5": "Claude Sonnet 5.5",
    "claude-sonnet-5-5-high": "Claude Sonnet 5.5 (High)",
    "claude-sonnet-5-5-medium": "Claude Sonnet 5.5 (Medium)",
    "claude-sonnet-5-5-low": "Claude Sonnet 5.5 (Low)",
    "claude-haiku-5-5": "Claude Haiku 5.5",
}


def format_model_display(model_id: str) -> str:
    clean = (model_id or "").strip()
    if not clean:
        return "Unknown"
    low = clean.lower()
    if low in MODEL_DISPLAY_MAP:
        return MODEL_DISPLAY_MAP[low]
    if low.startswith("claude-"):
        parts = low.split("-")
        # e.g. claude-opus-5-5, claude-sonnet-4-6-high, claude-opus-4-1-20250805
        if len(parts) >= 4 and parts[1] in ("opus", "sonnet", "haiku") and parts[2].isdigit() and parts[3].isdigit():
            fam = parts[1].capitalize()
            ver = f"{parts[2]}.{parts[3]}"
            tail = parts[4:]
            effort_map = {"xhigh": "XHigh", "high": "High", "medium": "Medium", "low": "Low", "max": "Max"}
            if tail and tail[-1] in effort_map:
                return f"Claude {fam} {ver} ({effort_map[tail[-1]]})"
            return f"Claude {fam} {ver}"
        return clean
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


def _probe_rollout_timestamp(fh: Any, offset: int, size: int) -> tuple[int, float] | None:
    fh.seek(max(0, offset - 1))
    if offset and fh.read(1) != b"\n":
        fh.readline()
    for _ in range(12):
        pos = fh.tell()
        if pos >= size:
            break
        try:
            obj = json.loads(fh.readline(size - pos))
        except (ValueError, RecursionError):
            continue
        if isinstance(obj, dict):
            ts = _parse_iso_ts_s(obj.get("timestamp"))
            if ts is not None:
                return pos, ts
    return None


def _local_usage_boundaries(tz_mode: str) -> tuple[datetime, datetime]:
    tz = timezone(timedelta(hours=8)) if (tz_mode or "utc8").lower() == "utc8" else None
    now = datetime.now(tz)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    month = today.replace(day=1)
    # For local time these are naive wall times. Resolve each date's offset independently.
    return today.astimezone(timezone.utc), month.astimezone(timezone.utc)


class TokenTelemetryCollector:
    """Thread-safe incremental token telemetry reader for Codex rollouts + Claude ledger."""

    def __init__(self, codex_home: Path) -> None:
        self._codex_home = codex_home
        self._lock = threading.RLock()
        self._tail_cache: dict[str, tuple[int, int, dict[str, Any]]] = {}
        self._boundary_cache: dict[tuple[str, str], tuple[tuple[int, int], dict[str, int]]] = {}
        self._turn_cache: dict[str, dict[str, Any]] = {}
        self._turn_ctx_cache: dict[str, tuple[str, str]] = {}
        self._last_thread_rate: dict[str, float] = {}
        self._threads_cache: tuple[float, list[dict[str, Any]]] = (0.0, [])
        self._claude_jsonl_cache: dict[str, tuple[int, int, list[dict[str, Any]]]] = {}
        self._ag_jsonl_cache: dict[str, tuple[int, int, list[dict[str, Any]]]] = {}
        self._ag_brain_scan_cache: tuple[float, int, int, tuple[int, int, list[dict[str, Any]]]] | None = None
        self._claude_cli_scan_cache: tuple[float, int, int, tuple[int, int, list[dict[str, Any]], set[str]]] | None = None
        self._ctx_breakdown_cache: dict[str, tuple[int, int, dict[str, Any]]] = {}
        self._session_stats_cache: dict[str, tuple[int, int, dict[str, Any]]] = {}

    @staticmethod
    def _est_tok(text: str) -> int:
        if not text:
            return 0
        return max(1, int(len(text.encode("utf-8", errors="ignore")) * 0.30))

    @staticmethod
    def _infer_claude_window(model: str, ctx_tokens: int) -> int:
        m = (model or "").lower()
        if ctx_tokens > 200_000:
            return 1_000_000
        if any(tag in m for tag in ("opus-5", "sonnet-5", "opus-4-6", "sonnet-4-6", "1m")):
            return 1_000_000
        return 200_000

    @staticmethod
    def _build_context_snapshot(
        *,
        provider: str,
        model: str,
        session_id: str,
        context_tokens: int,
        context_window: int,
        cache_read: int,
        cache_write: int,
        uncached_input: int,
        last_output: int,
        raw_buckets: dict[str, int],
        counts: dict[str, int],
        top_raw: list[tuple[int, str, str]],
        compacted: bool = False,
    ) -> dict[str, Any]:
        ctx_tok = max(0, int(context_tokens))
        ctx_win = max(1, int(context_window))
        used_pct = round(min(100.0, ctx_tok / ctx_win * 100.0), 1) if ctx_tok > 0 else 0.0
        free_tok = max(0, ctx_win - ctx_tok)
        free_pct = round(max(0.0, 100.0 - used_pct), 1)

        raw_sum = sum(max(0, v) for v in raw_buckets.values())
        cat_tokens: dict[str, int] = {}
        scale = 1.0
        if ctx_tok > 0:
            if raw_sum <= 0:
                cat_tokens["system"] = ctx_tok
            elif raw_sum <= ctx_tok:
                for k, v in raw_buckets.items():
                    if v > 0:
                        cat_tokens[k] = int(v)
                overhead = ctx_tok - sum(cat_tokens.values())
                if overhead > 0:
                    cat_tokens["system"] = cat_tokens.get("system", 0) + overhead
            else:
                # Sampled text exceeds API context (e.g. compaction or heuristic drift):
                # keep a modest system/tool-schema baseline and scale sampled buckets proportionally.
                sys_base = min(int(ctx_tok * 0.08), 16_000) if raw_buckets.get("system", 0) == 0 else 0
                target_sum = max(1, ctx_tok - sys_base)
                scale = target_sum / raw_sum
                for k, v in raw_buckets.items():
                    if v > 0:
                        cat_tokens[k] = max(1, int(round(v * scale)))
                if sys_base > 0:
                    cat_tokens["system"] = cat_tokens.get("system", 0) + sys_base
                diff = ctx_tok - sum(cat_tokens.values())
                if diff != 0 and cat_tokens:
                    biggest = max(cat_tokens, key=lambda k: cat_tokens[k])
                    cat_tokens[biggest] = max(0, cat_tokens[biggest] + diff)

        labels = {
            "system": ("系统提示与工具定义", "system"),
            "tool_result": ("工具返回与文件读取", "tool_result"),
            "tool_use": ("工具调用参数", "tool_use"),
            "images": ("图片与视觉输入", "images"),
            "assistant": ("模型回复", "assistant"),
            "thinking": ("深度思考", "thinking"),
            "user": ("用户消息", "user"),
        }
        categories: list[dict[str, Any]] = []
        for k, tok in sorted(cat_tokens.items(), key=lambda kv: kv[1], reverse=True):
            if tok <= 0:
                continue
            lbl, key_id = labels.get(k, (k, k))
            categories.append(
                {
                    "key": key_id,
                    "label": lbl,
                    "tokens": int(tok),
                    "pctOfWindow": round(tok / ctx_win * 100.0, 1),
                    "pctOfUsed": round(tok / ctx_tok * 100.0, 1) if ctx_tok > 0 else 0.0,
                    "count": int(counts.get(k, 0)),
                }
            )

        top_raw.sort(key=lambda x: x[0], reverse=True)
        top_items: list[dict[str, Any]] = []
        for raw_t, cat_k, desc in top_raw[:5]:
            est_t = max(1, int(round(raw_t * scale)))
            top_items.append(
                {
                    "category": cat_k,
                    "label": desc[:72],
                    "tokens": est_t,
                    "pctOfWindow": round(est_t / ctx_win * 100.0, 1),
                }
            )

        gross_in = max(0, uncached_input) + max(0, cache_read) + max(0, cache_write)
        cache_hit = round(cache_read / gross_in * 100.0, 1) if gross_in > 0 else 0.0
        return {
            "provider": provider,
            "model": model,
            "sessionId": session_id,
            "contextTokens": ctx_tok,
            "contextWindow": ctx_win,
            "usedPct": used_pct,
            "freeTokens": free_tok,
            "freePct": free_pct,
            "compacted": compacted,
            "cache": {
                "hitPct": cache_hit,
                "cacheRead": max(0, int(cache_read)),
                "cacheWrite": max(0, int(cache_write)),
                "uncachedInput": max(0, int(uncached_input)),
                "lastOutput": max(0, int(last_output)),
            },
            "categories": categories,
            "topItems": top_items,
        }

    def _sample_claude_context(self, session_id: str) -> dict[str, Any] | None:
        sid = (session_id or "").strip()
        if not sid:
            return None
        projects_dir = Path.home() / ".claude" / "projects"
        if not projects_dir.is_dir():
            return None
        target: Path | None = None
        try:
            for p in projects_dir.glob(f"*/{sid}.jsonl"):
                if p.is_file():
                    target = p
                    break
        except OSError:
            return None
        if target is None:
            return None
        try:
            st = target.stat()
            mtime_ns, size = st.st_mtime_ns, st.st_size
        except OSError:
            return None
        ckey = f"claude:{target}"
        with self._lock:
            cached = self._ctx_breakdown_cache.get(ckey)
        if cached and cached[0] == mtime_ns and cached[1] == size:
            return cached[2]

        last_usage: dict[str, Any] = {}
        last_model = ""
        buckets = {"user": 0, "assistant": 0, "thinking": 0, "tool_use": 0, "tool_result": 0, "images": 0, "system": 0}
        counts = {"user": 0, "assistant": 0, "thinking": 0, "tool_use": 0, "tool_result": 0, "images": 0, "system": 0}
        top_raw: list[tuple[int, str, str]] = []
        tool_names: dict[str, str] = {}
        compacted = False

        try:
            with target.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if obj.get("subtype") == "compact_boundary" or obj.get("isCompactSummary"):
                        # Reset sampled buckets at compaction boundary so breakdown reflects live window
                        buckets = {k: 0 for k in buckets}
                        counts = {k: 0 for k in counts}
                        top_raw = []
                        compacted = True
                        if obj.get("isCompactSummary"):
                            msg_c = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                            s_tok = self._est_tok(str(msg_c.get("content") or ""))
                            buckets["system"] += s_tok
                            counts["system"] += 1
                        continue
                    msg = obj.get("message") if isinstance(obj.get("message"), dict) else None
                    if not msg:
                        continue
                    m_name = str(msg.get("model") or "").strip()
                    if m_name and m_name != "<synthetic>":
                        last_model = m_name
                    u_raw = msg.get("usage")
                    if isinstance(u_raw, dict):
                        u_ctx = (
                            int(u_raw.get("input_tokens") or 0)
                            + int(u_raw.get("cache_read_input_tokens") or 0)
                            + int(u_raw.get("cache_creation_input_tokens") or 0)
                        )
                        if u_ctx > 0:
                            last_usage = u_raw
                    role = str(msg.get("role") or "")
                    content = msg.get("content")
                    if isinstance(content, str):
                        t = self._est_tok(content)
                        k = "user" if role == "user" else "assistant"
                        buckets[k] += t
                        counts[k] += 1
                        if t >= 800:
                            top_raw.append((t, k, f"{'用户指令' if k == 'user' else '模型回复'} · {' '.join(content.split())[:48]}"))
                    elif isinstance(content, list):
                        for b in content:
                            if not isinstance(b, dict):
                                continue
                            bt = str(b.get("type") or "")
                            if bt == "text":
                                txt = str(b.get("text") or "")
                                t = self._est_tok(txt)
                                k = "user" if role == "user" else "assistant"
                                buckets[k] += t
                                counts[k] += 1
                                if t >= 800:
                                    top_raw.append((t, k, f"{'用户指令' if k == 'user' else '模型回复'} · {' '.join(txt.split())[:48]}"))
                            elif bt == "thinking":
                                t = self._est_tok(str(b.get("thinking") or ""))
                                buckets["thinking"] += t
                                counts["thinking"] += 1
                            elif bt == "tool_use":
                                tname = str(b.get("name") or "tool")
                                tid = str(b.get("id") or "")
                                tin = b.get("input") if isinstance(b.get("input"), dict) else {}
                                short_arg = str(tin.get("file_path") or tin.get("path") or tin.get("command") or tin.get("pattern") or "")
                                label = f"{tname}: {' '.join(short_arg.split())[:42]}" if short_arg else tname
                                if tid:
                                    tool_names[tid] = label
                                t = self._est_tok(json.dumps(tin, ensure_ascii=False))
                                buckets["tool_use"] += t
                                counts["tool_use"] += 1
                                if t >= 800:
                                    top_raw.append((t, "tool_use", f"调用 {label}"))
                            elif bt == "tool_result":
                                tid = str(b.get("tool_use_id") or "")
                                label = tool_names.get(tid, "工具返回")
                                rc = b.get("content")
                                res_tok = 0
                                img_cnt = 0
                                if isinstance(rc, list):
                                    for sub in rc:
                                        if isinstance(sub, dict) and sub.get("type") == "image":
                                            img_cnt += 1
                                            buckets["images"] += 1600
                                            counts["images"] += 1
                                        else:
                                            res_tok += self._est_tok(str(sub.get("text") if isinstance(sub, dict) else sub))
                                else:
                                    res_tok = self._est_tok(str(rc or ""))
                                if res_tok > 0:
                                    buckets["tool_result"] += res_tok
                                    counts["tool_result"] += 1
                                    if res_tok >= 800:
                                        top_raw.append((res_tok, "tool_result", f"返回 {label}"))
                                if img_cnt > 0:
                                    top_raw.append((img_cnt * 1600, "images", f"图片 {label} ({img_cnt}张)"))
                            elif bt == "image":
                                buckets["images"] += 1600
                                counts["images"] += 1
        except OSError:
            return None

        inp = int(last_usage.get("input_tokens") or 0)
        c_rd = int(last_usage.get("cache_read_input_tokens") or 0)
        c_wr = int(last_usage.get("cache_creation_input_tokens") or 0)
        out = int(last_usage.get("output_tokens") or 0)
        ctx_tok = inp + c_rd + c_wr
        if ctx_tok <= 0 and sum(buckets.values()) <= 0:
            return None
        ctx_win = self._infer_claude_window(last_model, ctx_tok)
        snap = self._build_context_snapshot(
            provider="claude",
            model=last_model or "Claude CLI",
            session_id=sid,
            context_tokens=ctx_tok,
            context_window=ctx_win,
            cache_read=c_rd,
            cache_write=c_wr,
            uncached_input=inp,
            last_output=out,
            raw_buckets=buckets,
            counts=counts,
            top_raw=top_raw,
            compacted=compacted,
        )
        with self._lock:
            self._ctx_breakdown_cache[ckey] = (mtime_ns, size, snap)
        return snap

    def _sample_codex_context(
        self,
        rpath: str,
        session_id: str,
        model: str,
        context_tokens: int,
        context_window: int,
        last_u: dict[str, int],
    ) -> dict[str, Any] | None:
        if context_tokens <= 0:
            return None
        p = Path(rpath) if rpath else None
        if p is None or not p.is_file():
            return self._build_context_snapshot(
                provider="codex",
                model=model or "Codex",
                session_id=session_id,
                context_tokens=context_tokens,
                context_window=context_window or 258_400,
                cache_read=int(last_u.get("cached_input_tokens") or 0),
                cache_write=0,
                uncached_input=max(0, int(last_u.get("input_tokens") or 0) - int(last_u.get("cached_input_tokens") or 0)),
                last_output=int(last_u.get("output_tokens") or 0),
                raw_buckets={},
                counts={},
                top_raw=[],
            )
        try:
            st = p.stat()
            mtime_ns, size = st.st_mtime_ns, st.st_size
        except OSError:
            return None
        ckey = f"codex:{p}"
        with self._lock:
            cached = self._ctx_breakdown_cache.get(ckey)
        if cached and cached[0] == mtime_ns and cached[1] == size:
            return cached[2]

        buckets = {"user": 0, "assistant": 0, "thinking": 0, "tool_use": 0, "tool_result": 0, "images": 0, "system": 0}
        counts = {"user": 0, "assistant": 0, "thinking": 0, "tool_use": 0, "tool_result": 0, "images": 0, "system": 0}
        top_raw: list[tuple[int, str, str]] = []
        call_names: dict[str, str] = {}
        compacted = False
        try:
            with p.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if '"response_item"' not in line and '"compacted"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    typ = str(obj.get("type") or "")
                    if typ == "compacted":
                        buckets = {k: 0 for k in buckets}
                        counts = {k: 0 for k in counts}
                        top_raw = []
                        compacted = True
                        continue
                    if typ != "response_item":
                        continue
                    pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                    pt = str(pl.get("type") or "")
                    if pt == "message":
                        role = str(pl.get("role") or "")
                        content = pl.get("content")
                        txt_parts: list[str] = []
                        if isinstance(content, list):
                            for b in content:
                                if not isinstance(b, dict):
                                    continue
                                bt = str(b.get("type") or "")
                                if "image" in bt:
                                    buckets["images"] += 1600
                                    counts["images"] += 1
                                else:
                                    t_s = str(b.get("text") or "")
                                    if t_s:
                                        txt_parts.append(t_s)
                        elif isinstance(content, str):
                            txt_parts.append(content)
                        joined = "\n".join(txt_parts)
                        t = self._est_tok(joined)
                        k = "system" if role in ("developer", "system") else ("user" if role == "user" else "assistant")
                        buckets[k] += t
                        counts[k] += 1
                        if t >= 800 and k != "system":
                            top_raw.append((t, k, f"{'用户指令' if k == 'user' else '模型回复'} · {' '.join(joined.split())[:46]}"))
                    elif pt == "reasoning":
                        summary = pl.get("summary")
                        rtxt = json.dumps(summary, ensure_ascii=False) if summary else ""
                        t = self._est_tok(rtxt)
                        buckets["thinking"] += t
                        counts["thinking"] += 1
                    elif pt in ("function_call", "custom_tool_call"):
                        cname = str(pl.get("name") or "tool")
                        cid = str(pl.get("call_id") or "")
                        raw_args = str(pl.get("arguments") or pl.get("input") or "")
                        lbl = f"{cname}: {' '.join(raw_args.split())[:40]}"
                        if cid:
                            call_names[cid] = lbl
                        t = self._est_tok(raw_args)
                        buckets["tool_use"] += t
                        counts["tool_use"] += 1
                        if t >= 800:
                            top_raw.append((t, "tool_use", f"调用 {lbl}"))
                    elif pt in ("function_call_output", "custom_tool_call_output"):
                        cid = str(pl.get("call_id") or "")
                        lbl = call_names.get(cid, "命令输出")
                        raw_out = str(pl.get("output") or "")
                        t = self._est_tok(raw_out)
                        buckets["tool_result"] += t
                        counts["tool_result"] += 1
                        if t >= 800:
                            top_raw.append((t, "tool_result", f"返回 {lbl}"))
        except OSError:
            return None

        c_rd = int(last_u.get("cached_input_tokens") or 0)
        inp_tot = int(last_u.get("input_tokens") or 0)
        out = int(last_u.get("output_tokens") or 0)
        snap = self._build_context_snapshot(
            provider="codex",
            model=model or "Codex",
            session_id=session_id,
            context_tokens=context_tokens,
            context_window=context_window or 258_400,
            cache_read=c_rd,
            cache_write=0,
            uncached_input=max(0, inp_tot - c_rd),
            last_output=out,
            raw_buckets=buckets,
            counts=counts,
            top_raw=top_raw,
            compacted=compacted,
        )
        with self._lock:
            self._ctx_breakdown_cache[ckey] = (mtime_ns, size, snap)
        return snap

    def _sample_ag_ide_context(self, conv_id: str, fallback_model: str = "") -> dict[str, Any] | None:
        cid = (conv_id or "").strip()
        if not cid:
            return None
        tp = Path.home() / ".gemini" / "antigravity" / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
        if not tp.is_file():
            return None
        try:
            st = tp.stat()
            mtime_ns, size = st.st_mtime_ns, st.st_size
        except OSError:
            return None
        ckey = f"ag:{tp}"
        with self._lock:
            cached = self._ctx_breakdown_cache.get(ckey)
        if cached and cached[0] == mtime_ns and cached[1] == size:
            return cached[2]

        buckets = {"user": 0, "assistant": 0, "thinking": 0, "tool_use": 0, "tool_result": 0, "images": 0, "system": 0}
        counts = {"user": 0, "assistant": 0, "thinking": 0, "tool_use": 0, "tool_result": 0, "images": 0, "system": 0}
        top_raw: list[tuple[int, str, str]] = []
        last_model = fallback_model
        last_in = 0
        last_cr = 0
        last_out = 0
        compacted = False

        try:
            with tp.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    typ = str(obj.get("type") or "")
                    content = str(obj.get("content") or "")
                    if typ == "CONTEXT_SUMMARY" or "<CONTEXT_SUMMARY>" in content:
                        buckets = {k: 0 for k in buckets}
                        counts = {k: 0 for k in counts}
                        top_raw = []
                        compacted = True
                        t = self._est_tok(content)
                        buckets["system"] += t
                        counts["system"] += 1
                        continue
                    if typ == "USER_INPUT":
                        clean_u = content.replace("<USER_REQUEST>", "").replace("</USER_REQUEST>", "").strip()
                        t = self._est_tok(clean_u)
                        buckets["user"] += t
                        counts["user"] += 1
                        if t >= 800:
                            top_raw.append((t, "user", f"用户指令 · {' '.join(clean_u.split())[:46]}"))
                    elif typ == "PLANNER_RESPONSE":
                        if obj.get("model"):
                            last_model = str(obj["model"])
                        inp = int(obj.get("input_tokens") or 0)
                        crd = int(obj.get("cache_read_tokens") or 0)
                        out = int(obj.get("output_tokens") or 0)
                        if inp + crd > 0:
                            last_in, last_cr, last_out = inp, crd, out
                        t = self._est_tok(content)
                        buckets["assistant"] += t
                        counts["assistant"] += 1
                        th = str(obj.get("thinking") or "")
                        if th:
                            buckets["thinking"] += self._est_tok(th)
                            counts["thinking"] += 1
                    elif typ == "GENERIC" or "TOOL" in typ or "COMMAND" in typ or "FILE" in typ:
                        t = self._est_tok(content)
                        if ".png" in content.lower() or ".jpg" in content.lower() or "image" in content.lower():
                            buckets["images"] += 1600
                            counts["images"] += 1
                        buckets["tool_result"] += t
                        counts["tool_result"] += 1
                        if t >= 800:
                            top_raw.append((t, "tool_result", f"工具步骤 · {' '.join(content.split())[:44]}"))
        except OSError:
            return None

        ctx_tok = last_in + last_cr
        if ctx_tok <= 0:
            return None
        m_low = (last_model or "").lower()
        ctx_win = 200_000 if ("claude-" in m_low and "5-5" not in m_low and ctx_tok <= 200_000) else 1_000_000
        snap = self._build_context_snapshot(
            provider="antigravity",
            model=last_model or "Antigravity",
            session_id=cid,
            context_tokens=ctx_tok,
            context_window=ctx_win,
            cache_read=last_cr,
            cache_write=0,
            uncached_input=last_in,
            last_output=last_out,
            raw_buckets=buckets,
            counts=counts,
            top_raw=top_raw,
            compacted=compacted,
        )
        with self._lock:
            self._ctx_breakdown_cache[ckey] = (mtime_ns, size, snap)
        return snap

    def _read_claude_jsonl_records(self, path: Path) -> list[dict[str, Any]]:
        """Read exact per-API-call usage records from a Claude Code CLI JSONL (last-write-wins by message.id)."""
        try:
            st = path.stat()
            mtime_ns, size = st.st_mtime_ns, st.st_size
        except OSError:
            return []
        key = str(path)
        with self._lock:
            cached = self._claude_jsonl_cache.get(key)
        if cached and cached[0] == mtime_ns and cached[1] == size:
            return cached[2]

        by_id: dict[tuple[str, str], dict[str, Any]] = {}
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if '"usage"' not in line or '"assistant"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(obj, dict) or obj.get("type") != "assistant":
                        continue
                    msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                    model_name = str(msg.get("model") or "Claude CLI")
                    if model_name == "<synthetic>":
                        continue
                    u = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
                    if not u:
                        continue
                    try:
                        inp, c_rd, c_wr, out = (
                            max(0, int(u.get(key) or 0)) for key in (
                                "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens"
                            )
                        )
                    except (ValueError, TypeError, OverflowError):
                        continue
                    gross_in = inp + c_rd + c_wr
                    tot = gross_in + out
                    if tot <= 0:
                        continue
                    session_id = str(obj.get("sessionId") or obj.get("session_id") or path.stem).strip()
                    # The same assistant API message can occur in multiple transcript copies.
                    ident = str(msg.get("id") or obj.get("requestId") or obj.get("uuid") or "").strip()
                    if not ident:
                        contents = (obj.get("timestamp"), model_name, u, msg.get("content"))
                        digest = hashlib.sha256(json.dumps(contents, sort_keys=True).encode("utf-8")).hexdigest()
                        ident = f"content:{digest}"
                    ts_s = _parse_iso_ts_s(obj.get("timestamp"))
                    by_id[(session_id, ident)] = {
                        "sessionId": session_id,
                        "usageId": ident,
                        "ts": int(ts_s if ts_s is not None else st.st_mtime),
                        "tsMs": int((ts_s if ts_s is not None else st.st_mtime) * 1000),
                        "model": model_name,
                        "input_tokens": gross_in,
                        "cached_input_tokens": c_rd,
                        "cache_write_tokens": c_wr,
                        "output_tokens": out,
                        "total_tokens": tot,
                    }
        except OSError:
            return []

        recs = list(by_id.values())
        with self._lock:
            self._claude_jsonl_cache[key] = (mtime_ns, size, recs)
        return recs

    def _find_claude_cli_jsonl_path(self, session_id: str) -> Path | None:
        sid = (session_id or "").strip()
        if not sid:
            return None
        projects_dir = Path.home() / ".claude" / "projects"
        if not projects_dir.is_dir():
            return None
        try:
            for p in projects_dir.glob(f"*/{sid}.jsonl"):
                if p.is_file():
                    return p
        except OSError:
            pass
        return None

    def _scan_claude_cli_jsonl(
        self, month_epoch: int, today_epoch: int,
    ) -> tuple[int, int, list[dict[str, Any]], set[str]]:
        """Merge usage from the most recently modified Claude CLI transcripts (15s TTL cached)."""
        now_m = time.monotonic()
        with self._lock:
            cc = self._claude_cli_scan_cache
            if cc is not None and (now_m - cc[0]) < 15.0 and cc[1] == month_epoch and cc[2] == today_epoch:
                return cc[3]
        projects_dir = Path.home() / ".claude" / "projects"
        files: list[tuple[int, Path]] = []
        try:
            for path in projects_dir.glob("*/*.jsonl"):
                try:
                    files.append((path.stat().st_mtime_ns, path))
                except OSError:
                    continue
        except OSError:
            pass
        files.sort(key=lambda row: (row[0], str(row[1])), reverse=True)
        by_id: dict[tuple[str, str], dict[str, Any]] = {}
        covered: set[str] = set()
        for _, path in files[:200]:
            for rec in self._read_claude_jsonl_records(path):
                key = (rec["sessionId"], rec["usageId"])
                covered.add(key[0])
                saved = by_id.get(key)
                if saved is None or (rec["tsMs"], rec["total_tokens"]) > (saved["tsMs"], saved["total_tokens"]):
                    by_id[key] = rec
        entries = list(by_id.values())
        month = sum(rec["total_tokens"] for rec in entries if rec["ts"] >= month_epoch)
        today = sum(rec["total_tokens"] for rec in entries if rec["ts"] >= today_epoch)
        result = (today, month, entries, covered)
        with self._lock:
            self._claude_cli_scan_cache = (time.monotonic(), month_epoch, today_epoch, result)
        return result

    @staticmethod
    def _covered_legacy_claude_rows(
        ledger: list[dict[str, Any]], entries: list[dict[str, Any]],
    ) -> set[int]:
        """Match old per-turn ledger totals to contiguous, unclaimed calls from a single session."""
        legacy = [row for row in ledger if row["provider"].lower() == "claude" and not row.get("sessionId")]
        if not legacy:
            return set()
        earliest = min(row["tsMs"] - max(120_000, int(row.get("durationMs") or 0) + 30_000) for row in legacy)
        sessions: dict[str, list[dict[str, Any]]] = {}
        for rec in entries:
            if rec["tsMs"] >= earliest:
                sessions.setdefault(rec["sessionId"], []).append(rec)
        ends: list[tuple[int, str, int]] = []
        for sid, records in sessions.items():
            records.sort(key=lambda rec: rec["tsMs"])
            ends.extend((rec["tsMs"], sid, idx) for idx, rec in enumerate(records))
        ends.sort()
        times = [end[0] for end in ends]
        claimed: set[tuple[str, int]] = set()
        covered: set[int] = set()
        for row in legacy:
            span = max(120_000, int(row.get("durationMs") or 0) + 30_000)
            wanted = (row["inputTokens"], row["cachedInputTokens"], row["outputTokens"])
            ts = row["tsMs"]
            near = ends[bisect_left(times, ts - span):bisect_right(times, ts + 15_000)]
            for _, sid, end in sorted(near, key=lambda entry: abs(entry[0] - ts)):
                total = [0, 0, 0]
                for index in range(end, -1, -1):
                    rec = sessions[sid][index]
                    if (sid, index) in claimed or rec["tsMs"] < ts - span:
                        break
                    for n, key in enumerate(("input_tokens", "cached_input_tokens", "output_tokens")):
                        total[n] += rec[key]
                    if tuple(total) == wanted:
                        covered.add(row["id"])
                        claimed.update((sid, i) for i in range(index, end + 1))
                        break
                    if any(actual > expected for actual, expected in zip(total, wanted)):
                        break
                if row["id"] in covered:
                    break
        return covered

    @staticmethod
    def _parse_iso_float(raw: Any) -> float:
        if not isinstance(raw, str) or not raw:
            return 0.0
        s = raw.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(s).timestamp()
        except ValueError:
            return 0.0

    def _sample_claude_session_stats(self, session_id: str) -> dict[str, Any] | None:
        sid = (session_id or "").strip()
        if not sid:
            return None
        projects_dir = Path.home() / ".claude" / "projects"
        if not projects_dir.is_dir():
            return None
        target: Path | None = None
        try:
            for p in projects_dir.glob(f"*/{sid}.jsonl"):
                if p.is_file():
                    target = p
                    break
        except OSError:
            return None
        if target is None:
            return None
        try:
            st = target.stat()
            mtime_ns, size = st.st_mtime_ns, st.st_size
        except OSError:
            return None
        ckey = f"claude_stats:{target}"
        with self._lock:
            cached = self._session_stats_cache.get(ckey)
        if cached and cached[0] == mtime_ns and cached[1] == size:
            return cached[2]

        turns = 0
        steps = 0
        model_time = 0.0
        tool_time = 0.0
        ttft_list: list[float] = []
        tps_samples = 0
        tps_out_sum = 0.0
        tps_dur_sum = 0.0
        latest_tps = 0.0
        text_out_tok = 0
        think_out_tok = 0

        msg_stats: dict[str, dict[str, Any]] = {}
        msg_order: list[str] = []
        pending_req_ts = 0.0
        pending_tool_ts = 0.0

        try:
            with target.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    ts = self._parse_iso_float(obj.get("timestamp"))
                    typ = str(obj.get("type") or "")
                    msg = obj.get("message") if isinstance(obj.get("message"), dict) else None
                    if not msg:
                        continue
                    role = str(msg.get("role") or "")
                    content = msg.get("content")

                    if typ == "user" or role == "user":
                        is_tool_res = False
                        if isinstance(content, list):
                            is_tool_res = any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
                        if is_tool_res:
                            steps += 1
                            if pending_tool_ts > 0 and ts > pending_tool_ts:
                                dt = ts - pending_tool_ts
                                if 0.02 <= dt <= 600.0:
                                    tool_time += dt
                                pending_tool_ts = 0.0
                            if ts > 0:
                                pending_req_ts = ts
                        else:
                            turns += 1
                            pending_tool_ts = 0.0
                            if ts > 0:
                                pending_req_ts = ts
                    elif typ == "assistant" or role == "assistant":
                        mid = str(msg.get("id") or f"anon_{steps}_{ts}")
                        rec = msg_stats.get(mid)
                        if rec is None:
                            rec = {
                                "req_ts": pending_req_ts,
                                "first_ts": ts,
                                "last_ts": ts,
                                "out_tok": 0,
                                "think_tok": 0,
                                "est_think": 0,
                                "est_text": 0,
                            }
                            msg_stats[mid] = rec
                            msg_order.append(mid)
                            if pending_req_ts > 0 and ts > pending_req_ts:
                                dt_first = ts - pending_req_ts
                                if 0.05 <= dt_first <= 300.0:
                                    ttft_list.append(dt_first)
                            pending_req_ts = 0.0
                        else:
                            if ts > rec["last_ts"]:
                                rec["last_ts"] = ts

                        if isinstance(content, list):
                            for b in content:
                                if not isinstance(b, dict):
                                    continue
                                bt = str(b.get("type") or "")
                                if bt == "thinking":
                                    rec["est_think"] += self._est_tok(str(b.get("thinking") or ""))
                                elif bt == "text":
                                    rec["est_text"] += self._est_tok(str(b.get("text") or ""))
                                elif bt == "tool_use":
                                    steps += 1
                                    rec["est_text"] += self._est_tok(json.dumps(b.get("input") or {}, ensure_ascii=False))
                                    if ts > 0:
                                        pending_tool_ts = ts
                        u = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
                        if u:
                            out_t = int(u.get("output_tokens") or 0)
                            if out_t > rec["out_tok"]:
                                rec["out_tok"] = out_t
                            det = u.get("output_tokens_details") if isinstance(u.get("output_tokens_details"), dict) else {}
                            th_t = int(det.get("thinking_tokens") or 0)
                            if th_t > rec["think_tok"]:
                                rec["think_tok"] = th_t
        except OSError:
            return None

        for mid in msg_order:
            rec = msg_stats[mid]
            out_t = int(rec["out_tok"])
            if out_t > 0:
                if rec["think_tok"] > 0:
                    th = min(out_t, int(rec["think_tok"]))
                    tx = max(0, out_t - th)
                elif rec["est_think"] > 0 or rec["est_text"] > 0:
                    tot_est = rec["est_think"] + rec["est_text"]
                    th = int(round(out_t * (rec["est_think"] / tot_est))) if tot_est > 0 else 0
                    tx = max(0, out_t - th)
                else:
                    th, tx = 0, out_t
                think_out_tok += th
                text_out_tok += tx

            req_ts = float(rec["req_ts"] or 0.0)
            first_ts = float(rec["first_ts"] or 0.0)
            last_ts = float(rec["last_ts"] or 0.0)
            span = (last_ts - req_ts) if (req_ts > 0 and last_ts > req_ts) else (last_ts - first_ts if last_ts > first_ts else 0.0)
            if 0.05 <= span <= 600.0:
                model_time += span
            stream_dur = (last_ts - first_ts) if (last_ts - first_ts) >= 1.5 else span
            if out_t >= 10 and 0.3 <= stream_dur <= 600.0:
                tps = out_t / stream_dur
                if 0.5 <= tps <= 220.0:
                    tps_samples += 1
                    tps_out_sum += out_t
                    tps_dur_sum += stream_dur
                    latest_tps = round(tps, 1)

        if turns == 0 and steps == 0 and text_out_tok == 0 and think_out_tok == 0:
            return None
        avg_ttft = round(sum(ttft_list) / len(ttft_list), 2) if ttft_list else 0.0
        session_tps = round(tps_out_sum / tps_dur_sum, 1) if tps_dur_sum > 0 else 0.0
        res = {
            "provider": "claude",
            "turns": turns,
            "steps": steps,
            "samples": tps_samples,
            "modelTimeSec": round(model_time, 1),
            "toolTimeSec": round(tool_time, 1),
            "avgTtftSec": avg_ttft,
            "sessionTps": session_tps,
            "latestTps": latest_tps,
            "textOutputTokens": text_out_tok,
            "thinkingOutputTokens": think_out_tok,
        }
        with self._lock:
            self._session_stats_cache[ckey] = (mtime_ns, size, res)
        return res

    def _sample_codex_session_stats(self, rpath: str, session_tot: dict[str, int]) -> dict[str, Any] | None:
        if not rpath:
            return None
        p = Path(rpath)
        if not p.is_file():
            return None
        try:
            st = p.stat()
            mtime_ns, size = st.st_mtime_ns, st.st_size
        except OSError:
            return None
        ckey = f"codex_stats:{p}"
        with self._lock:
            cached = self._session_stats_cache.get(ckey)
        if cached and cached[0] == mtime_ns and cached[1] == size:
            return cached[2]

        turns = 0
        steps = 0
        model_time = 0.0
        tool_time = 0.0
        ttft_list: list[float] = []
        tps_samples = 0
        tps_out_sum = 0.0
        tps_dur_sum = 0.0
        latest_tps = 0.0
        prev_out_total = 0
        prev_tok_ts = 0.0
        pending_req_ts = 0.0
        pending_tool_ts = 0.0
        got_first_after_req = False

        try:
            with p.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if '"response_item"' not in line and '"token_count"' not in line and '"task_started"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    ts = self._parse_iso_float(obj.get("timestamp"))
                    typ = str(obj.get("type") or "")
                    pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                    pt = str(pl.get("type") or "")

                    if typ == "event_msg" and pt == "task_started":
                        turns += 1
                        pending_req_ts = ts
                        pending_tool_ts = 0.0
                        got_first_after_req = False
                    elif typ == "event_msg" and pt == "token_count":
                        info = pl.get("info") if isinstance(pl.get("info"), dict) else {}
                        tot_u = info.get("total_token_usage") if isinstance(info.get("total_token_usage"), dict) else {}
                        cur_out = int(tot_u.get("output_tokens") or 0)
                        if cur_out > prev_out_total and prev_tok_ts > 0 and ts > prev_tok_ts:
                            dt = ts - prev_tok_ts
                            d_out = cur_out - prev_out_total
                            if 0.2 <= dt <= 300.0 and d_out >= 15:
                                tps = d_out / dt
                                if 0.5 <= tps <= 400.0:
                                    tps_samples += 1
                                    tps_out_sum += d_out
                                    tps_dur_sum += dt
                                    latest_tps = round(tps, 1)
                        if cur_out > 0:
                            prev_out_total = cur_out
                            prev_tok_ts = ts
                    elif typ == "response_item":
                        if pt == "message":
                            role = str(pl.get("role") or "")
                            if role == "user":
                                if turns == 0:
                                    turns += 1
                                pending_req_ts = ts
                                got_first_after_req = False
                            elif role == "assistant":
                                steps += 1
                                if pending_req_ts > 0 and ts > pending_req_ts:
                                    dt = ts - pending_req_ts
                                    if 0.05 <= dt <= 600.0:
                                        model_time += dt
                                        if not got_first_after_req and dt <= 300.0:
                                            ttft_list.append(dt)
                                            got_first_after_req = True
                                    pending_req_ts = 0.0
                        elif pt == "reasoning":
                            steps += 1
                            if pending_req_ts > 0 and ts > pending_req_ts and not got_first_after_req:
                                dt = ts - pending_req_ts
                                if 0.05 <= dt <= 300.0:
                                    ttft_list.append(dt)
                                    got_first_after_req = True
                        elif pt in ("function_call", "custom_tool_call"):
                            steps += 1
                            if pending_req_ts > 0 and ts > pending_req_ts:
                                dt = ts - pending_req_ts
                                if 0.05 <= dt <= 600.0:
                                    model_time += dt
                                    if not got_first_after_req and dt <= 300.0:
                                        ttft_list.append(dt)
                                        got_first_after_req = True
                                pending_req_ts = 0.0
                            if ts > 0:
                                pending_tool_ts = ts
                        elif pt in ("function_call_output", "custom_tool_call_output"):
                            steps += 1
                            if pending_tool_ts > 0 and ts > pending_tool_ts:
                                dt = ts - pending_tool_ts
                                if 0.02 <= dt <= 600.0:
                                    tool_time += dt
                                pending_tool_ts = 0.0
                            if ts > 0:
                                pending_req_ts = ts
                                got_first_after_req = False
        except OSError:
            return None

        tot_out = max(int(session_tot.get("output_tokens") or 0), prev_out_total)
        reas_out = min(tot_out, int(session_tot.get("reasoning_output_tokens") or 0))
        text_out = max(0, tot_out - reas_out)
        avg_ttft = round(sum(ttft_list) / len(ttft_list), 2) if ttft_list else 0.0
        session_tps = round(tps_out_sum / tps_dur_sum, 1) if tps_dur_sum > 0 else 0.0
        res = {
            "provider": "codex",
            "turns": turns,
            "steps": steps,
            "samples": tps_samples,
            "modelTimeSec": round(model_time, 1),
            "toolTimeSec": round(tool_time, 1),
            "avgTtftSec": avg_ttft,
            "sessionTps": session_tps,
            "latestTps": latest_tps,
            "textOutputTokens": text_out,
            "thinkingOutputTokens": reas_out,
        }
        with self._lock:
            self._session_stats_cache[ckey] = (mtime_ns, size, res)
        return res

    def _sample_ag_session_stats(self, conv_id: str) -> dict[str, Any] | None:
        cid = (conv_id or "").strip()
        if not cid:
            return None
        tp = Path.home() / ".gemini" / "antigravity" / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
        if not tp.is_file():
            return None
        try:
            st = tp.stat()
            mtime_ns, size = st.st_mtime_ns, st.st_size
        except OSError:
            return None
        ckey = f"ag_stats:{tp}"
        with self._lock:
            cached = self._session_stats_cache.get(ckey)
        if cached and cached[0] == mtime_ns and cached[1] == size:
            return cached[2]

        turns = 0
        steps = 0
        model_time = 0.0
        tool_time = 0.0
        ttft_list: list[float] = []
        tps_samples = 0
        tps_out_sum = 0.0
        tps_dur_sum = 0.0
        latest_tps = 0.0
        text_out_tok = 0
        think_out_tok = 0
        prev_ts = 0.0
        prev_kind = ""

        try:
            with tp.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    typ = str(obj.get("type") or "")
                    ts = self._parse_iso_float(obj.get("created_at"))
                    if typ == "USER_INPUT":
                        turns += 1
                        prev_ts = ts
                        prev_kind = "user"
                    elif typ == "PLANNER_RESPONSE":
                        steps += 1
                        out_t = int(obj.get("output_tokens") or 0)
                        th_est = self._est_tok(str(obj.get("thinking") or ""))
                        tx_est = self._est_tok(str(obj.get("content") or ""))
                        if out_t > 0:
                            if th_est > 0 or tx_est > 0:
                                tot_e = th_est + tx_est
                                th = int(round(out_t * (th_est / tot_e)))
                                tx = max(0, out_t - th)
                            else:
                                th, tx = 0, out_t
                            think_out_tok += th
                            text_out_tok += tx
                        if prev_ts > 0 and ts > prev_ts and prev_kind in ("user", "tool"):
                            dt = ts - prev_ts
                            if 0.1 <= dt <= 600.0:
                                model_time += dt
                                if dt <= 300.0:
                                    ttft_list.append(dt)
                                if out_t >= 10 and dt >= 0.3:
                                    tps = out_t / dt
                                    if 0.5 <= tps <= 220.0:
                                        tps_samples += 1
                                        tps_out_sum += out_t
                                        tps_dur_sum += dt
                                        latest_tps = round(tps, 1)
                        prev_ts = ts
                        prev_kind = "model"
                    elif typ == "GENERIC":
                        steps += 1
                        if prev_ts > 0 and ts > prev_ts and prev_kind in ("model", "tool"):
                            dt = ts - prev_ts
                            if 0.02 <= dt <= 600.0:
                                tool_time += dt
                        prev_ts = ts
                        prev_kind = "tool"
        except OSError:
            return None

        if turns == 0 and steps == 0:
            return None
        avg_ttft = round(sum(ttft_list) / len(ttft_list), 2) if ttft_list else 0.0
        session_tps = round(tps_out_sum / tps_dur_sum, 1) if tps_dur_sum > 0 else 0.0
        res = {
            "provider": "antigravity",
            "turns": turns,
            "steps": steps,
            "samples": tps_samples,
            "modelTimeSec": round(model_time, 1),
            "toolTimeSec": round(tool_time, 1),
            "avgTtftSec": avg_ttft,
            "sessionTps": session_tps,
            "latestTps": latest_tps,
            "textOutputTokens": text_out_tok,
            "thinkingOutputTokens": think_out_tok,
        }
        with self._lock:
            self._session_stats_cache[ckey] = (mtime_ns, size, res)
        return res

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

    def invalidate_codex_cache(self) -> None:
        """Force next telemetry summary to re-read Codex threads and plan expiry."""
        global _CODEX_PLAN_EXPIRY_CACHE
        with self._lock:
            self._threads_cache = (0.0, [])
        _CODEX_PLAN_EXPIRY_CACHE = (0.0, None)

    def _probe_freshest_disk_codex_quota(self, best_ts: int) -> tuple[int, dict[str, Any] | None]:
        """Inspect the newest 1-3 rollout files in today/yesterday UTC session dirs so active CLI runs update quota immediately."""
        sessions_root = self._codex_home / "sessions"
        if not sessions_root.is_dir():
            return best_ts, None
        now_utc = datetime.now(timezone.utc)
        candidates: list[tuple[int, Path]] = []
        for delta_days in (0, 1):
            day = now_utc - timedelta(days=delta_days)
            day_dir = sessions_root / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}"
            if not day_dir.is_dir():
                continue
            try:
                for p in day_dir.iterdir():
                    if not (p.name.startswith("rollout-") and p.name.endswith(".jsonl")):
                        continue
                    try:
                        m = int(p.stat().st_mtime)
                    except OSError:
                        continue
                    if m > best_ts:
                        candidates.append((m, p))
            except OSError:
                continue
        if not candidates:
            return best_ts, None
        candidates.sort(key=lambda pair: pair[0], reverse=True)
        best_q: dict[str, Any] | None = None
        for mtime_s, p in candidates[:3]:
            tail = self._read_rollout_tail(str(p))
            q = tail.get("quota")
            if not isinstance(q, dict):
                continue
            q_ts = int(q.get("sampledAt") or mtime_s or 0)
            if q_ts > best_ts:
                best_ts = q_ts
                best_q = q
        return best_ts, best_q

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
                                rl_ts = _parse_iso_ts_s(obj.get("timestamp"))
                                sampled_at = int(rl_ts) if rl_ts is not None else int(mtime_ns // 1_000_000_000)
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
                                    "sampledAt": sampled_at,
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

            if total_usage is not None and recent_rate > 0 and latest_turn_usage is not None and rate_limits_info is not None:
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
        cutoff = _parse_iso_ts_s(cutoff_iso)
        if path is None or cutoff is None:
            return _zero_usage()
        cache_key = (str(path), cutoff_iso)
        baseline = _zero_usage()
        try:
            with path.open("rb") as fh:
                stat = os.fstat(fh.fileno())
                identity = (stat.st_mtime_ns, stat.st_size)
                with self._lock:
                    cached = self._boundary_cache.get(cache_key)
                    if cached is not None and cached[0] == identity:
                        return cached[1]
                # Use only a confirmed at/after-cutoff timestamp as the upper bound.
                lo, hi = 0, stat.st_size
                end = hi
                while hi - lo > 4096:
                    mid = (lo + hi) // 2
                    probe = _probe_rollout_timestamp(fh, mid, stat.st_size)
                    if probe is None or probe[0] >= hi:
                        hi = mid
                        continue
                    pos, ts = probe
                    if ts < cutoff:
                        lo = pos + 1
                    else:
                        end = hi = pos

                fragment = b""
                while end > 0:
                    start = max(0, end - 98304)
                    fh.seek(start)
                    lines = (fh.read(end - start) + fragment).split(b"\n")
                    fragment = lines.pop(0) if start else b""
                    end = start
                    for line in reversed(lines):
                        if b'"token_count"' not in line and b'"token_usage_record"' not in line:
                            continue
                        try:
                            obj = json.loads(line)
                            if not isinstance(obj, dict):
                                continue
                            ts = _parse_iso_ts_s(obj.get("timestamp"))
                            payload = obj.get("payload")
                            if ts is None or ts >= cutoff or not isinstance(payload, dict):
                                continue
                            raw = None
                            if obj.get("type") == "event_msg" and payload.get("type") == "token_count":
                                info = payload.get("info")
                                raw = info.get("total_token_usage") if isinstance(info, dict) else None
                            elif obj.get("type") == "token_usage_record":
                                raw = payload.get("thread_token_usage")
                            usage = _extract_usage_dict(raw)
                        except (ValueError, TypeError, OverflowError, RecursionError):
                            continue
                        if usage:
                            baseline = usage
                            end = 0
                            break
        except OSError:
            return baseline

        with self._lock:
            self._boundary_cache[cache_key] = (identity, baseline)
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

    def _read_ag_transcript_usage_records(self, tp: Path) -> list[dict[str, Any]]:
        """Read per-step token records from an Antigravity IDE transcript.jsonl (mtime+size cached)."""
        if not tp.is_file():
            return []
        try:
            st = tp.stat()
            mtime_ns, size = st.st_mtime_ns, st.st_size
        except OSError:
            return []
        ckey = str(tp)
        with self._lock:
            cached = self._ag_jsonl_cache.get(ckey)
        if cached and cached[0] == mtime_ns and cached[1] == size:
            return cached[2]

        records: list[dict[str, Any]] = []
        try:
            with tp.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if '"PLANNER_RESPONSE"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict) or obj.get("type") != "PLANNER_RESPONSE":
                        continue
                    uncached = int(obj.get("input_tokens") or 0)
                    cache_rd = int(obj.get("cache_read_tokens") or 0)
                    out_tok = int(obj.get("output_tokens") or 0)
                    gross_inp = uncached + cache_rd
                    tot = gross_inp + out_tok
                    if tot <= 0:
                        continue
                    model = str(obj.get("model") or "").strip() or "antigravity"
                    ts_epoch = _parse_iso_ts_s(obj.get("created_at")) or 0.0
                    records.append(
                        {
                            "model": model,
                            "input_tokens": gross_inp,
                            "cached_input_tokens": cache_rd,
                            "output_tokens": out_tok,
                            "total_tokens": tot,
                            "ts": ts_epoch,
                        }
                    )
        except OSError:
            return []

        with self._lock:
            self._ag_jsonl_cache[ckey] = (mtime_ns, size, records)
        return records

    def _scan_ag_ide_brain_jsonl(
        self,
        month_epoch: int,
        today_epoch: int,
    ) -> tuple[int, int, list[dict[str, Any]]]:
        """Scan ~/.gemini/antigravity/brain/* transcripts modified this month (mtime+size + 5s TTL cached)."""
        now_m = time.monotonic()
        with self._lock:
            bc = self._ag_brain_scan_cache
            if bc is not None and (now_m - bc[0]) < 20.0 and bc[1] == month_epoch and bc[2] == today_epoch:
                return bc[3]
        brain_root = Path.home() / ".gemini" / "antigravity" / "brain"
        if not brain_root.is_dir():
            return 0, 0, []
        today_add = 0
        month_add = 0
        by_model: dict[str, dict[str, Any]] = {}
        try:
            for entry in brain_root.iterdir():
                if not entry.is_dir():
                    continue
                tp = entry / ".system_generated" / "logs" / "transcript.jsonl"
                if not tp.is_file():
                    continue
                try:
                    if int(tp.stat().st_mtime) < month_epoch:
                        continue
                except OSError:
                    continue
                recs = self._read_ag_transcript_usage_records(tp)
                conv_models: set[str] = set()
                for r in recs:
                    ts = float(r.get("ts") or 0.0)
                    tot = int(r["total_tokens"])
                    if ts >= month_epoch:
                        month_add += tot
                        if ts >= today_epoch:
                            today_add += tot
                        m = r["model"]
                        conv_models.add(m)
                        b = by_model.get(m)
                        if b is None:
                            b = {
                                "model": m,
                                "input_tokens": 0,
                                "cached_input_tokens": 0,
                                "output_tokens": 0,
                                "total_tokens": 0,
                                "_tps_sum": 0.0,
                                "_tps_cnt": 0,
                            }
                            by_model[m] = b
                        b["input_tokens"] += int(r["input_tokens"])
                        b["cached_input_tokens"] += int(r["cached_input_tokens"])
                        b["output_tokens"] += int(r["output_tokens"])
                        b["total_tokens"] += tot
                if conv_models:
                    try:
                        ags = self._sample_ag_session_stats(entry.name) or {}
                        ag_tps = float(ags.get("sessionTps") or ags.get("latestTps") or 0.0)
                        if ag_tps > 0:
                            for m in conv_models:
                                b = by_model.get(m)
                                if b is not None:
                                    b["_tps_sum"] += ag_tps
                                    b["_tps_cnt"] += 1
                    except Exception:
                        pass
        except OSError:
            pass
        out_rows: list[dict[str, Any]] = []
        for b in by_model.values():
            cnt = int(b.pop("_tps_cnt", 0))
            tps_sum = float(b.pop("_tps_sum", 0.0))
            b["avg_tps"] = round(tps_sum / cnt, 1) if cnt > 0 else 0.0
            out_rows.append(b)
        result = (today_add, month_add, out_rows)
        with self._lock:
            self._ag_brain_scan_cache = (time.monotonic(), month_epoch, today_epoch, result)
        return result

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
        if room is None and hub_store is not None and room_id:
            try:
                room = hub_store.get_or_create_room(room_id)
            except Exception:
                room = None
        today_utc, month_utc = _local_usage_boundaries(tz_mode)
        today_epoch = int(today_utc.timestamp())
        month_epoch = int(month_utc.timestamp())
        today_iso = today_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        month_iso = month_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z")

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

        view_mode = str(room.get("viewMode") or "collab") if room else "collab"
        include_codex_session = view_mode != "claude"
        include_claude_session = view_mode not in ("bridge", "rollout")
        include_ag_session = view_mode != "rollout"

        # Collect all session IDs belonging to this room, including active & retired Swarm sub-agents.
        swarm_members: list[dict[str, Any]] = []
        if hub_store is not None and room_id:
            try:
                swarm_members = hub_store.list_swarm_members(room_id, include_killed=True, ensure=False)
            except Exception:
                swarm_members = []
        room_codex_sids: set[str] = set()
        if active_thread_id:
            room_codex_sids.add(str(active_thread_id).strip())
        if room:
            cli_cx_sid = str(room.get("codexCliSessionId") or "").strip()
            if cli_cx_sid:
                room_codex_sids.add(cli_cx_sid)
        active_cl_sid = str((room or {}).get("claudeCliSessionId") or "").strip()
        room_claude_sids: list[str] = [active_cl_sid] if active_cl_sid else []
        for sm in swarm_members:
            sm_sid = str(sm.get("sessionRef") or "").strip()
            if not sm_sid:
                continue
            sm_vendor = str(sm.get("vendor") or "").lower()
            if sm_vendor == "codex":
                room_codex_sids.add(sm_sid)
            elif sm_vendor == "claude" and sm_sid not in room_claude_sids:
                room_claude_sids.append(sm_sid)
        counted_codex_sids: set[str] = set()

        today_total = 0
        month_total = 0
        quota_info: dict[str, Any] | None = None
        best_quota_ts = -1
        codex_rpath = ""
        codex_last_u: dict[str, int] = _zero_usage()
        codex_eff_model = ""

        for t in threads:
            tid = t["id"]
            rpath = t["rollout_path"]
            model_id = t["model"] or "codex"
            created_at = t["created_at"]
            updated_at = t["updated_at"]
            is_active = bool(active_thread_id and tid == active_thread_id)
            is_room_codex = tid in room_codex_sids

            if not is_active and not is_room_codex and updated_at < month_epoch:
                continue

            tail = self._read_rollout_tail(rpath) if rpath else {}
            tail_q = tail.get("quota")
            if isinstance(tail_q, dict):
                q_ts = int(tail_q.get("sampledAt") or updated_at or 0)
                if quota_info is None or q_ts > best_quota_ts or (q_ts == best_quota_ts and is_active):
                    quota_info = tail_q
                    best_quota_ts = q_ts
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
                last_u = tail.get("last") or _zero_usage()
                codex_rpath = rpath
                codex_last_u = dict(last_u)
                codex_eff_model = eff_model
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

            if include_codex_session and is_room_codex:
                session_usage["input_tokens"] += tot["input_tokens"]
                session_usage["cached_input_tokens"] += tot["cached_input_tokens"]
                session_usage["output_tokens"] += tot["output_tokens"]
                session_usage["reasoning_output_tokens"] += tot["reasoning_output_tokens"]
                session_usage["total_tokens"] += tot["total_tokens"]
                _add_model_bucket(session_models, eff_model, "codex", tot, rate)
                counted_codex_sids.add(tid)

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

        # Account-level Codex rate_limits may be newer in an actively-writing CLI/Swarm rollout on disk.
        best_quota_ts, disk_q = self._probe_freshest_disk_codex_quota(best_quota_ts)
        if disk_q is not None:
            quota_info = disk_q

        # Merge Claude & Antigravity ledger entries from hub.sqlite3
        latest_ledger_rate = 0.0
        claude_quota_info: dict[str, Any] | None = None
        recorded_cli_sessions: set[str] = set()
        try:
            claude_quota_info = hub_store.get_claude_quota()
            try:
                from claude_cli_guard import refresh_claude_oauth_quota_async

                refresh_claude_oauth_quota_async(hub_store, min_interval_sec=180.0)
            except Exception:
                pass
            cli_t_add, cli_m_add, cli_extra, claude_jsonl_sids = self._scan_claude_cli_jsonl(month_epoch, today_epoch)
            covered_claude_sids: set[str] = set()
            claude_session_groups: list[tuple[str, list[dict[str, Any]]]] = []
            if include_claude_session:
                for csid in room_claude_sids:
                    cpath = self._find_claude_cli_jsonl_path(csid)
                    if cpath is None:
                        continue
                    crecs = [rec for rec in self._read_claude_jsonl_records(cpath) if rec["sessionId"] == csid]
                    if crecs:
                        covered_claude_sids.add(csid)
                        claude_session_groups.append((csid, crecs))

            room_ledger = hub_store.list_token_ledger(since_ms=0, room_id=room_id)
            for row in room_ledger:
                if str(row.get("model") or "").strip() == "<synthetic>":
                    continue
                prov = str(row.get("provider") or "").lower()
                row_sid = str(row.get("sessionId") or "").strip()
                if prov == "claude" and not include_claude_session:
                    continue
                if prov == "claude" and (
                    (row_sid and row_sid in covered_claude_sids)
                    or (not row_sid and active_cl_sid and active_cl_sid in covered_claude_sids)
                ):
                    if float(row.get("tokPerSec") or 0) > 0:
                        latest_ledger_rate = float(row["tokPerSec"])
                    continue
                if prov == "antigravity" and not include_ag_session:
                    continue
                if prov == "codex" and (not include_codex_session or (row_sid and row_sid in counted_codex_sids)):
                    continue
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

            for csid, crecs in claude_session_groups:
                cl_stats_tmp = self._sample_claude_session_stats(csid) or {}
                cl_tps_val = float(cl_stats_tmp.get("sessionTps") or cl_stats_tmp.get("latestTps") or latest_ledger_rate or 0.0)
                cl_by_m: dict[str, dict[str, int]] = {}
                for r in crecs:
                    m = r["model"]
                    bm = cl_by_m.get(m)
                    if bm is None:
                        bm = _zero_usage()
                        cl_by_m[m] = bm
                    bm["input_tokens"] += int(r["input_tokens"])
                    bm["cached_input_tokens"] += int(r["cached_input_tokens"])
                    bm["output_tokens"] += int(r["output_tokens"])
                    bm["total_tokens"] += int(r["total_tokens"])
                for m, u in cl_by_m.items():
                    session_usage["input_tokens"] += u["input_tokens"]
                    session_usage["cached_input_tokens"] += u["cached_input_tokens"]
                    session_usage["output_tokens"] += u["output_tokens"]
                    session_usage["total_tokens"] += u["total_tokens"]
                    _add_model_bucket(session_models, m, "claude", u, cl_tps_val)

            # Also include active room's Antigravity IDE conversation (transcript.jsonl) in current session!
            if include_ag_session and room and str(room.get("agEngine") or "ide_chat") != "agy_cli":
                ag_ide_cid_s = str(room.get("agIdeConversationId") or "").strip()
                if ag_ide_cid_s:
                    ag_tp = Path.home() / ".gemini" / "antigravity" / "brain" / ag_ide_cid_s / ".system_generated" / "logs" / "transcript.jsonl"
                    ag_recs = self._read_ag_transcript_usage_records(ag_tp)
                    if ag_recs:
                        ag_stats_tmp = self._sample_ag_session_stats(ag_ide_cid_s) or {}
                        ag_tps_val = float(ag_stats_tmp.get("sessionTps") or ag_stats_tmp.get("latestTps") or 0.0)
                        ag_by_m: dict[str, dict[str, int]] = {}
                        for r in ag_recs:
                            m = r["model"]
                            bm = ag_by_m.get(m)
                            if bm is None:
                                bm = _zero_usage()
                                ag_by_m[m] = bm
                            bm["input_tokens"] += int(r["input_tokens"])
                            bm["cached_input_tokens"] += int(r["cached_input_tokens"])
                            bm["output_tokens"] += int(r["output_tokens"])
                            bm["total_tokens"] += int(r["total_tokens"])
                        for m, u in ag_by_m.items():
                            session_usage["input_tokens"] += u["input_tokens"]
                            session_usage["cached_input_tokens"] += u["cached_input_tokens"]
                            session_usage["output_tokens"] += u["output_tokens"]
                            session_usage["total_tokens"] += u["total_tokens"]
                            _add_model_bucket(session_models, m, "antigravity", u, ag_tps_val)

            month_ledger = hub_store.list_token_ledger(since_ms=month_epoch * 1000, room_id=None)
            covered_legacy = self._covered_legacy_claude_rows(month_ledger, cli_extra)
            for row in month_ledger:
                if str(row.get("model") or "").strip() == "<synthetic>":
                    continue
                if row["provider"].lower() == "claude" and (
                    row.get("sessionId") in claude_jsonl_sids or row["id"] in covered_legacy
                ):
                    continue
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

            today_total += cli_t_add
            month_total += cli_m_add
            cli_month_by_m: dict[str, dict[str, Any]] = {}
            cli_month_sids_by_m: dict[str, set[str]] = {}
            for rec in cli_extra:
                if rec["ts"] < month_epoch:
                    continue
                m_key = rec["model"]
                bm = cli_month_by_m.get(m_key)
                if bm is None:
                    bm = _zero_usage()
                    cli_month_by_m[m_key] = bm
                bm["input_tokens"] += int(rec["input_tokens"])
                bm["cached_input_tokens"] += int(rec["cached_input_tokens"])
                bm["output_tokens"] += int(rec["output_tokens"])
                bm["total_tokens"] += int(rec["total_tokens"])
                sid_val = str(rec.get("sessionId") or "").strip()
                if sid_val:
                    cli_month_sids_by_m.setdefault(m_key, set()).add(sid_val)
            for m_key, u in cli_month_by_m.items():
                tps_vals: list[float] = []
                for sid_val in cli_month_sids_by_m.get(m_key, set()):
                    try:
                        cs = self._sample_claude_session_stats(sid_val) or {}
                        ct = float(cs.get("sessionTps") or cs.get("latestTps") or 0.0)
                        if ct > 1.5:
                            tps_vals.append(ct)
                    except Exception:
                        pass
                avg_cl_tps = round(sum(tps_vals) / len(tps_vals), 1) if tps_vals else 0.0
                _add_model_bucket(month_models, m_key, "claude", u, avg_cl_tps)

            # Also include Antigravity IDE conversations across ~/.gemini/antigravity/brain/* in today/month totals
            ag_t_add, ag_m_add, ag_extra = self._scan_ag_ide_brain_jsonl(month_epoch, today_epoch)
            today_total += ag_t_add
            month_total += ag_m_add
            for rec in ag_extra:
                _add_model_bucket(
                    month_models,
                    rec["model"],
                    "antigravity",
                    {
                        "input_tokens": rec["input_tokens"],
                        "cached_input_tokens": rec["cached_input_tokens"],
                        "output_tokens": rec["output_tokens"],
                        "reasoning_output_tokens": 0,
                        "total_tokens": rec["total_tokens"],
                    },
                    float(rec.get("avg_tps") or 0.0),
                )
        except Exception:
            pass

        # Build per-provider real context breakdown snapshots (cached by file mtime+size)
        ctx_by_provider: dict[str, dict[str, Any]] = {}
        try:
            codex_snap = self._sample_codex_context(
                codex_rpath,
                active_thread_id or "",
                codex_eff_model,
                context_tokens,
                context_window,
                codex_last_u,
            )
            if codex_snap:
                ctx_by_provider["codex"] = codex_snap
        except Exception:
            pass

        if room:
            try:
                cl_sid = str(room.get("claudeCliSessionId") or "").strip()
                if cl_sid:
                    cl_snap = self._sample_claude_context(cl_sid)
                    if cl_snap:
                        ctx_by_provider["claude"] = cl_snap
            except Exception:
                pass
            try:
                ag_eng = str(room.get("agEngine") or "ide_chat")
                ag_ide_cid = str(room.get("agIdeConversationId") or "").strip()
                if ag_eng != "agy_cli" and ag_ide_cid:
                    ag_snap = self._sample_ag_ide_context(ag_ide_cid, str(room.get("agModel") or ""))
                    if ag_snap:
                        ctx_by_provider["antigravity"] = ag_snap
                else:
                    ag_ctx = int(room.get("agContextTokens") or 0)
                    if ag_ctx > 0:
                        ag_model_low = str(room.get("agModel") or "").lower()
                        ag_win = 200_000 if ("claude-" in ag_model_low and "5-5" not in ag_model_low and ag_ctx <= 200_000) else 1_000_000
                        ctx_by_provider["antigravity"] = self._build_context_snapshot(
                            provider="antigravity",
                            model=str(room.get("agModel") or "Antigravity"),
                            session_id=str(room.get("agConversationId") or ""),
                            context_tokens=ag_ctx,
                            context_window=ag_win,
                            cache_read=0,
                            cache_write=0,
                            uncached_input=ag_ctx,
                            last_output=0,
                            raw_buckets={},
                            counts={},
                            top_raw=[],
                        )
            except Exception:
                pass

        # Choose active context provider matching room viewMode & defaultTarget!
        def_target = str(room.get("defaultTarget") or "antigravity") if room else "antigravity"
        ag_exec = str(room.get("agExecutor") or "codex") if room else "codex"
        if view_mode == "claude":
            preferred_order = ["claude", "antigravity"]
        elif view_mode in ("bridge", "rollout"):
            preferred_order = ["codex", "antigravity"]
        elif def_target == "claude":
            preferred_order = ["claude", "antigravity", "codex"]
        elif def_target == "codex":
            preferred_order = ["codex", "antigravity", "claude"]
        else:
            preferred_order = ["antigravity", "claude" if ag_exec == "claude" else "codex", "codex", "claude"]

        active_ctx_provider = ""
        active_ctx_snap: dict[str, Any] | None = None
        for p_key in preferred_order:
            if p_key in ctx_by_provider:
                active_ctx_provider = p_key
                active_ctx_snap = ctx_by_provider[p_key]
                break

        if active_ctx_snap:
            context_tokens = int(active_ctx_snap["contextTokens"])
            context_window = int(active_ctx_snap["contextWindow"])
            context_used_pct = float(active_ctx_snap["usedPct"])
        elif view_mode == "claude":
            # In Claude solo without an active CLI session yet, never display stale Codex context!
            context_tokens = 0
            context_window = 1_000_000
            context_used_pct = 0.0
            active_ctx_provider = "claude"

        # Build per-provider Session Stats (model/tool duration, TTFT, weighted TPS, text/thinking output)
        stats_by_provider: dict[str, dict[str, Any]] = {}
        try:
            if codex_rpath:
                cs = self._sample_codex_session_stats(codex_rpath, session_usage)
                if cs:
                    stats_by_provider["codex"] = cs
        except Exception:
            pass
        if room:
            try:
                cl_sid = str(room.get("claudeCliSessionId") or "").strip()
                if cl_sid:
                    cls = self._sample_claude_session_stats(cl_sid)
                    if cls:
                        stats_by_provider["claude"] = cls
            except Exception:
                pass
            try:
                ag_ide_cid = str(room.get("agIdeConversationId") or "").strip()
                if ag_ide_cid:
                    ags = self._sample_ag_session_stats(ag_ide_cid)
                    if ags:
                        stats_by_provider["antigravity"] = ags
            except Exception:
                pass

        if view_mode == "claude" and "claude" in stats_by_provider:
            cl_tps = float(stats_by_provider["claude"].get("latestTps") or stats_by_provider["claude"].get("sessionTps") or 0)
            if cl_tps > 0:
                current_rate = cl_tps

        if room and def_target == "antigravity":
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

        if quota_info is not None:
            codex_plan_exp = _read_codex_plan_expiry()
            if codex_plan_exp is not None:
                quota_info = dict(quota_info)
                quota_info["planExpiresAt"] = codex_plan_exp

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
                "contextProvider": active_ctx_provider,
            },
            "contextBreakdown": {
                "activeProvider": active_ctx_provider,
                "byProvider": ctx_by_provider,
            },
            "sessionStats": {
                "activeProvider": active_ctx_provider,
                "byProvider": stats_by_provider,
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


_CODEX_PLAN_EXPIRY_CACHE: tuple[float, int | None] = (0.0, None)


def _read_codex_plan_expiry() -> int | None:
    """Read chatgpt_subscription_active_until from ~/.codex/auth.json id_token JWT (cached 60s)."""
    global _CODEX_PLAN_EXPIRY_CACHE
    now = time.time()
    ts, cached = _CODEX_PLAN_EXPIRY_CACHE
    if now - ts < 60.0:
        return cached
    result: int | None = None
    try:
        auth_path = Path.home() / ".codex" / "auth.json"
        if auth_path.exists():
            data = json.loads(auth_path.read_text(encoding="utf-8"))
            tokens = data.get("tokens") if isinstance(data, dict) else None
            id_tok = tokens.get("id_token") if isinstance(tokens, dict) else None
            if isinstance(id_tok, str) and id_tok.count(".") >= 2:
                seg = id_tok.split(".")[1]
                seg += "=" * (-len(seg) % 4)
                payload = json.loads(base64.urlsafe_b64decode(seg.encode("ascii")).decode("utf-8"))
                auth_claim = payload.get("https://api.openai.com/auth") if isinstance(payload, dict) else None
                raw_until = auth_claim.get("chatgpt_subscription_active_until") if isinstance(auth_claim, dict) else None
                if isinstance(raw_until, (int, float)) and raw_until > 86400:
                    result = int(raw_until)
                elif isinstance(raw_until, str) and raw_until.strip():
                    iso = raw_until.strip().replace("Z", "+00:00")
                    dt = datetime.fromisoformat(iso)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    ep = int(dt.timestamp())
                    if ep > 86400:
                        result = ep
    except Exception:
        result = None
    _CODEX_PLAN_EXPIRY_CACHE = (now, result)
    return result
