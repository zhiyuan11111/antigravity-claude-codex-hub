"""Codex telemetry regressions with generated JSONL and isolated thread indices."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from token_telemetry import TokenTelemetryCollector


BEFORE = "2026-11-30T23:59:59.999+08:00"
MIDNIGHT = "2026-12-01T00:00:00.000+08:00"
AFTER = "2026-11-30T16:00:02.000Z"


def usage(n):
    return dict(input_tokens=n * 100, cached_input_tokens=n * 50, output_tokens=n * 20,
                reasoning_output_tokens=n * 5, total_tokens=n * 120)


def event(kind, ts, **payload):
    return (json.dumps(dict(type=kind, timestamp=ts, payload=payload)) + "\n").encode()


def context(turn, model, ts=BEFORE):
    return event("turn_context", ts, turn_id=turn, model=model, effort="high")


def count(total, last, ts=MIDNIGHT):
    return event("event_msg", ts, type="token_count", info=dict(
        total_token_usage=usage(total), last_token_usage=usage(last), model_context_window=200000,
    ))


def record(turn, total, last, ts=MIDNIGHT, turn_total=None):
    return event("token_usage_record", ts, turn_id=turn, thread_token_usage=usage(total),
                 usage=usage(last), turn_token_usage=usage(turn_total) if turn_total else None)


class CodexUsageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.root / "synthetic.jsonl"
        self.raw = str(self.path)
        self.collector = TokenTelemetryCollector(self.root)
        with closing(sqlite3.connect(self.root / "state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE threads(id, model, tokens_used, created_at, updated_at, rollout_path)")
            db.execute("INSERT INTO threads VALUES ('thread','model',0,0,0,?)", (self.raw,))

    def rows(self):
        return self.collector._codex_usage_records(self.raw)

    def tail(self):
        return self.collector.get_rollout_tail_info("thread")

    def turns(self, *names):
        return self.collector.get_turns_usage(
            "thread", [dict(id=name, status="completed", durationMs=1000) for name in names]
        )

    def test_model_attribution_and_paired_cumulative_events(self):
        self.path.write_bytes(
            context("A", "first") + count(1, 1, BEFORE) + record("A", 1, 1, BEFORE, 1)
            + context("B", "second") + record("B", 3, 2, MIDNIGHT, 2) + count(3, 2)
            + count(3, 2, AFTER) + record("B", 4, 1, AFTER, 3)
        )
        rows = self.rows()
        self.assertEqual([(r["model"], r["turnId"], r["total_tokens"]) for r in rows],
                         [("first", "A", 120), ("second", "B", 240), ("second", "B", 120)])
        self.assertEqual(self.tail()["total"], usage(4))
        self.assertEqual(self.tail()["latestTurnUsage"], usage(3))
        self.assertEqual(self.tail()["contextWindow"], 200000)
        turns = self.turns("A", "B")
        self.assertEqual(turns["B"]["cachedInputTokens"], 150)
        self.assertEqual(turns["B"]["cacheHitPct"], 50.0)
        self.assertEqual(self.collector.get_turns_model_map("thread", ["A", "B"])["A"]["model"], "first")
        self.assertEqual(self.collector._usage_before_utc_iso(self.raw, "2026-11-30T16:00:00Z"), usage(1))
        self.assertEqual(rows[1]["tsMs"] - rows[0]["tsMs"], 1)

    def test_legacy_counters_and_exact_sqlite_byte_offsets(self):
        head = event("session_meta", BEFORE, id="t")
        first = count(1, 1, BEFORE)
        second = count(3, 2)
        self.path.write_bytes(head + first + second)
        with closing(sqlite3.connect(self.root / "thread_history_1.sqlite")) as db, db:
            db.execute("CREATE TABLE thread_turns(thread_id, turn_id, status, started_at, completed_at,"
                       "duration_ms, rollout_byte_offset, rollout_end_byte_offset)")
            db.executemany("INSERT INTO thread_turns VALUES ('thread',?,'completed',1,2,1000,?,?)", [
                ("A", len(head), len(head + first)),
                ("B", len(head + first), len(head + first + second)),
            ])
        turns = self.turns("A", "B")
        self.assertEqual([turns[k]["totalTokens"] for k in ("A", "B")], [120, 240])

    def test_legacy_count_turn_context_without_history_db(self):
        self.path.write_bytes(context("A", "first") + count(1, 1) + context("B", "second") + count(3, 2))
        self.assertEqual(self.turns("A", "B")["B"]["totalTokens"], 240)

    def test_long_tool_payload_preserves_usage_and_turn(self):
        self.path.write_bytes(context("A", "first") + record("A", 2, 2, BEFORE, 2)
                              + event("response_item", AFTER, type="function_call_output", output="X" * 9_000_000))
        self.assertEqual(self.tail()["last"], usage(2))
        self.assertEqual(self.tail()["latestTurnUsage"], usage(2))
        self.assertEqual(self.turns("A")["A"]["outputTokens"], 40)
        self.assertEqual(self.collector._usage_before_utc_iso(self.raw, MIDNIGHT), usage(2))

    def test_new_turn_no_implicit_previous_usage_or_speed(self):
        self.path.write_bytes(context("A", "one") + record("A", 1, 1, BEFORE, 1)
                              + record("A", 2, 1, AFTER, 2))
        self.assertGreater(self.tail()["recentTokPerSec"], 0)
        with self.path.open("ab") as stream:
            stream.write(context("B", "two", AFTER))
        self.assertEqual(self.tail()["latestTurnId"], "B")
        self.assertIsNone(self.tail()["latestTurnUsage"])
        self.assertEqual(self.tail()["recentTokPerSec"], 0)
        self.assertEqual(self.collector.get_last_rate("thread"), 0)
        with self.path.open("ab") as stream:
            stream.write(record("B", 5, 3, AFTER))
        self.assertEqual(self.tail()["latestTurnUsage"], usage(3))

    def test_incomplete_line_incremental_append_and_refresh(self):
        first = context("A", "one") + record("A", 1, 1, BEFORE, 1)
        final = record("A", 3, 2, AFTER, 3)
        self.path.write_bytes(first + final[:15])
        original = self.collector._index_codex_event
        with patch.object(self.collector, "_index_codex_event", wraps=original) as index:
            self.assertEqual(self.turns("A")["A"]["totalTokens"], 120)
            self.assertEqual(len(self.rows()), 1)
            self.assertEqual(index.call_count, 2)
            with self.path.open("ab") as stream:
                stream.write(final[15:])
            self.assertEqual(self.turns("A")["A"]["totalTokens"], 360)
            self.assertEqual(index.call_count, 3)
        self.collector.invalidate_codex_cache()
        self.assertEqual(self.turns("A")["A"]["totalTokens"], 360)
        self.path.write_bytes(context("B", "new") + count(1, 1))
        self.assertEqual(self.tail()["latestTurnId"], "B")
        self.assertEqual(self.tail()["total"], usage(1))

    def test_partial_history_and_bad_lines(self):
        self.path.write_bytes(b'{"type":"token_usage_record",bad}\n' + b'null\n'
                              + context("A", "one") + record("A", 25, 2, BEFORE, 2)
                              + event("event_msg", MIDNIGHT, type="token_count",
                                      info={"total_token_usage": {"input_tokens": "not numeric"}})
                              + count(26, 1))
        self.assertTrue(self.rows()[0]["partialStart"])
        self.assertEqual([r["total_tokens"] for r in self.rows()], [240, 120])
        self.assertEqual(self.tail()["total"], usage(26))
        self.assertTrue(self.collector._usage_read_errors)

    def test_turn_only_and_counter_pair_in_either_order(self):
        direct = event("token_usage_record", MIDNIGHT, turn_id="A", turn_token_usage=usage(2))
        for order in (direct + count(25, 2), count(25, 2) + direct):
            with self.subTest(order=order[:60]):
                self.collector.invalidate_codex_cache()
                self.path.write_bytes(order + record("A", 26, 1, AFTER, 3))
                self.assertEqual([r["total_tokens"] for r in self.rows()], [240, 120])
                self.assertTrue(self.rows()[0]["partialStart"])
                self.assertEqual(self.rows()[0]["turnId"], "A")
                self.assertEqual(self.tail()["total"], usage(26))
                self.assertEqual(self.turns("A")["A"]["totalTokens"], 360)

    def test_mid_rollout_gap_is_not_billed_as_a_single_new_call(self):
        self.path.write_bytes(context("A", "old") + count(3, 3, BEFORE)
                              + context("B", "new") + count(100, 2) + record("B", 100, 2, MIDNIGHT, 2))
        self.assertEqual([r["total_tokens"] for r in self.rows()], [360, 240])
        self.assertTrue(self.rows()[1]["partialStart"])
        self.assertEqual(self.tail()["total"], usage(100))
        self.assertEqual(self.tail()["latestTurnUsage"], usage(2))

    def test_same_size_usage_different_turns_not_deduplicated(self):
        self.path.write_bytes(context("A", "one") + count(2, 2)
                              + context("B", "two") + record("B", 4, 2, MIDNIGHT, 2))
        self.assertEqual([r["total_tokens"] for r in self.rows()], [240, 240])

    def test_quota_only_event_does_not_create_a_charge(self):
        self.path.write_bytes(context("A", "one") + count(1, 1)
                              + event("event_msg", AFTER, type="token_count", info=None,
                                      rate_limits={"primary": {"used_percent": 12.3}}))
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.tail()["quota"]["remainingPct"], 87.7)
