"""Reconcile provider call records with per-turn receipts without writing to the ledger."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from typing import Any, Iterable, Iterator

Record = dict[str, Any]


def _amounts(r: Record) -> tuple[int, int, int]:
    return r["input_tokens"], r["cached_input_tokens"], r["output_tokens"]


def _match_legacy(
    row: Record, calls: list[Record], times: list[int], claimed: set[int],
) -> list[int]:
    """Pre-ID receipts must match an entire contiguous group in the same session."""
    ts = row["tsMs"]
    lo = bisect_left(times, ts - max(120_000, int(row.get("durationMs") or 0) + 30_000))
    hi = bisect_right(times, ts + 15_000)
    expected = (row["inputTokens"], row["cachedInputTokens"], row["outputTokens"])
    for end in sorted(range(lo, hi), key=lambda i: abs(times[i] - ts)):
        total = [0, 0, 0]
        for i in range(end, lo - 1, -1):
            if i in claimed:
                break
            for k, n in enumerate(_amounts(calls[i])):
                total[k] += n
            if tuple(total) == expected:
                return list(range(i, end + 1))
            if any(actual > target for actual, target in zip(total, expected)):
                break
    return []


def ledger_remainders(
    records: dict[tuple[str, str], list[Record]], ledger: Iterable[Record], warnings: set[str],
) -> Iterator[Record]:
    """Yield only the part of each receipt not already in the native usage stream.

    Providers may publish multiple calls for one turn. Match real IDs first, then
    consume matching pre-ID receipts at most once. Never skip a whole session
    because its first call has appeared. All inputs already include cached reads.
    """
    groups: dict[tuple[str, str], list[Record]] = defaultdict(list)
    for row in ledger:
        if row.get("model") != "<synthetic>" and row["totalTokens"] > 0:
            groups[(row["provider"].lower(), row.get("sessionId") or "")].append(row)

    claimed: dict[tuple[str, str], set[int]] = defaultdict(set)
    ordered: dict[tuple[str, str], tuple[list[Record], list[int]]] = {}

    def timeline(key: tuple[str, str]) -> tuple[list[Record], list[int]]:
        if key not in ordered:
            calls = sorted(records.get(key, ()), key=lambda rec: rec["tsMs"])
            ordered[key] = calls, [c["tsMs"] for c in calls]
        return ordered[key]

    # Process identified sessions before matching historical unbound receipts.
    for key in sorted(groups, key=lambda k: not k[1]):
        provider, sid = key
        calls, times = timeline(key)
        by_id: dict[str, list[int]] = defaultdict(list)
        for i, rec in enumerate(calls):
            ident = rec.get("turnId") if provider == "codex" else rec.get("usageId")
            if ident:
                by_id[ident].append(i)
        seen_ids: set[str] = set()
        rows = sorted(groups[key], key=lambda row: not (row.get("turnId") or row.get("sourceIds")))
        for row in rows:
            ids = set(row.get("sourceIds") or ())
            if provider == "codex" and row.get("turnId"):
                ids = {row["turnId"]}
            if not sid:
                ids.clear()
            if ids and ids <= seen_ids:
                continue
            seen_ids.update(ids)
            matched = {i for ident in ids for i in by_id.get(ident, ())}
            if matched:
                claimed[key].update(matched)
                if all(ident in by_id for ident in ids) and (
                    row.get("estimated") or sum(calls[i]["total_tokens"] for i in matched) >= row["totalTokens"]
                ):
                    continue
                # A transcript may be one API call behind a completed turn.
                inp = max(0, row["inputTokens"] - sum(calls[i]["input_tokens"] for i in matched))
                cached = max(0, row["cachedInputTokens"] - sum(calls[i]["cached_input_tokens"] for i in matched))
                out = max(0, row["outputTokens"] - sum(calls[i]["output_tokens"] for i in matched))
                if not inp + out:
                    continue
                row = {**row, "inputTokens": inp, "cachedInputTokens": min(cached, inp),
                       "outputTokens": out, "totalTokens": inp + out}
            elif not ids or not by_id:
                # Older AG receipts without an ID are already normalized by HubStore.
                candidates = (key,) if sid or provider != "claude" else (
                    k for k in records if k[0] == provider
                )
                for candidate in candidates:
                    recs, stamps = timeline(candidate)
                    indices = _match_legacy(row, recs, stamps, claimed[candidate])
                    if indices:
                        claimed[candidate].update(indices)
                        break
                else:
                    indices = []
                if indices:
                    continue
            if row.get("estimated"):
                warnings.add("部分任务只有估算用量。")
            yield row
