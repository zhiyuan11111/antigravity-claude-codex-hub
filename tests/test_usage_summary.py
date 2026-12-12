"""Room, calendar and ledger parity on disposable, offline fixtures."""
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from hub_store import HubStore
from server import AppServerBridge, dispatch_tool
from token_telemetry import TokenTelemetryCollector, _local_usage_boundaries


def usage(inp, out, cached=0, think=0):
    return dict(input_tokens=inp, cached_input_tokens=cached, output_tokens=out,
                reasoning_output_tokens=think, total_tokens=inp + out)


def triple(report):
    return report["session"]["totalTokens"], report["todayTokens"], report["monthTokens"]


class SummaryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("pathlib.Path.home", return_value=self.root))
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("unexpected process")))
        for target in ("agy_bridge.get_agy_quota_cached", "claude_cli_guard.refresh_claude_oauth_quota_async",
                       "claude_cli_guard.fetch_claude_oauth_quota"):
            self.enterContext(patch(target, return_value=None))
        self.hub = HubStore(self.root / "test.db")
        for rid in ("A", "B"):
            self.hub.get_or_create_room(rid, cwd=str(self.root))
        self.t = TokenTelemetryCollector(self.root)
        self.now = int(time.time())
        self.cl = self.root / ".claude" / "projects" / "p"
        self.cl.mkdir(parents=True)
        self.b = b = AppServerBridge.__new__(AppServerBridge)
        b.hub, b.telemetry, b.agy = self.hub, self.t, Mock()
        b._lock = threading.RLock()
        b._event_cond = threading.Condition()
        b._telemetry_cache, b._telemetry_refreshing = {}, set()
        b._last_active_thread_id = "cx"
        b._active_turns, b._live_stream_stats = {}, {}

    def cx(self, calls, *, created=None, updated=None, index=None, missing=False):
        # (time, turn, model, single call, thread total)
        fp = self.root / "cx.jsonl"
        lines = []
        for ts, turn, model, part, cumulative in calls:
            for kind, payload in [
                ("turn_context", {"turn_id": turn, "model": model}),
                ("token_usage_record", dict(usage=part, turn_id=turn, turn_token_usage=part,
                                            thread_token_usage=cumulative)),
            ]:
                lines.append(json.dumps(dict(timestamp=datetime.fromtimestamp(ts, timezone.utc).isoformat(),
                                             type=kind, payload=payload)))
        if not missing:
            fp.write_text("\n".join(lines) + "\n", encoding="utf8")
        with closing(sqlite3.connect(self.root / "state_5.sqlite")) as conn, conn:
            conn.execute("""CREATE TABLE threads (id TEXT,model TEXT, tokens_used INTEGER, created_at INTEGER,
                         updated_at INTEGER, rollout_path TEXT)""")
            conn.execute("INSERT INTO threads VALUES (?,?,?,?,?,?)",
                         ("cx", "indexed", index or calls[-1][4]["total_tokens"], created or self.now,
                          updated or self.now, str(fp)))
        self.hub.update_room("A", codexThreadId="cx")

    def claude(self, sid, mid, inp, out):
        row = dict(type="assistant", timestamp=datetime.fromtimestamp(self.now, timezone.utc).isoformat(),
                   sessionId=sid, message=dict(id=mid, model="cl", usage=usage(inp, out)))
        with (self.cl / f"{sid}.jsonl").open("a", encoding="utf8") as f:
            f.write(json.dumps(row) + "\n")

    def ag(self, inp, out):
        self.hub.update_room("A", agIdeConversationId="ag1")
        folder = self.root / ".gemini" / "antigravity" / "brain" / "ag1" / ".system_generated" / "logs"
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / "transcript.jsonl").open("a", encoding="utf8") as f:
            f.write(json.dumps(dict(type="PLANNER_RESPONSE", model="ag",
                                    created_at=datetime.fromtimestamp(self.now, timezone.utc).isoformat(),
                                    input_tokens=inp, output_tokens=out)) + "\n")

    def summary(self, rid="A"):
        return self.t.get_summary(self.hub.get_room(rid)["codexThreadId"], rid, self.hub)

    def test_channel_and_calendar_scope_with_cache(self):
        self.hub.record_token_ledger("A", "t1", "codex", "cx", 15, 10, 1100, cached_input_tokens=5, session_id="s")
        self.hub.record_token_ledger("B", "t2", "codex", "cx", 50, 25, 1200, session_id="p")
        a, b = self.summary(), self.summary("B")
        self.assertEqual(triple(a), (25, 100, 100))
        self.assertEqual(triple(b), (75, 100, 100))
        self.assertEqual(a["session"]["uncachedInputTokens"], 10)
        self.assertEqual(a["session"]["cacheHitPct"], 33.3)
        self.assertFalse(a["currentTokPerSecLive"])

    def test_mixed_vendors_do_not_inflate_codex_output(self):
        u = usage(80, 20, 10, 5)
        self.cx([(self.now, "r1", "a", u, u)])
        self.hub.record_token_ledger("A", "t1", "claude", "cl", 50, 70, 1100, session_id="s")
        r = self.summary()
        self.assertEqual(triple(r), (220, 220, 220))
        stats = r["sessionStats"]["byProvider"]["codex"]
        self.assertEqual((stats["textOutputTokens"], stats["thinkingOutputTokens"]), (15, 5))

    def test_model_switch_and_calendar_boundaries_ignore_stale_index(self):
        today = datetime(2026, 12, 11, 16, tzinfo=timezone.utc)
        month = datetime(2026, 11, 30, 16, tzinfo=timezone.utc)
        self.cx([(month.timestamp()-1, "old", "a", usage(10, 1), usage(10, 1)),
                 (month.timestamp(), "r1", "a", usage(100, 10), usage(110, 11)),
                 (today.timestamp(), "r2", "b", usage(200, 20), usage(310, 31))],
                created=month.timestamp()-1, updated=month.timestamp()-1, index=11)
        import os
        os.utime(self.root / "cx.jsonl", (1797200000, 1797200000))
        with patch("token_telemetry._local_usage_boundaries", return_value=(today, month)):
            r = self.summary()
        self.assertEqual(triple(r), (341, 220, 330))
        for key, expected in [("byModelSession", {"a":121, "b":220}), ("byModelMonth", {"a":110, "b":220})]:
            self.assertEqual({x["model"]: x["totalTokens"] for x in r[key]}, expected)

    def test_legacy_partial_rollouts_and_ledgers(self):
        u = usage(15, 10)
        self.cx([(self.now, "r1", "a", u, u)])
        self.hub.update_room("A", claudeCliSessionId="cl1")
        self.claude("cl1", "m1", 15, 10)
        for vendor, sid in (("codex", "cx"), ("claude", "cl1")):
            for idx, (i, o) in enumerate([(15, 10), (50, 25)]):
                self.hub.record_token_ledger("A", f"{vendor}{idx}", vendor, vendor, i, o, 1100, session_id=sid)
        r = self.summary()
        self.assertEqual(triple(r), (200, 200, 200))
        self.assertEqual(sum(b["totalTokens"] for b in r["byModelSession"]), 200)

    def test_partial_call_ids_and_identical_amounts_with_distinct_ids(self):
        self.hub.update_room("A", claudeCliSessionId="cl1")
        self.claude("cl1", "m1", 15, 10)
        self.hub.record_token_ledger("A", "a", "claude", "cl", 65, 35, 800, session_id="cl1",
                                     source_ids=["m1", "m2"])
        self.hub.record_token_ledger("A", "b", "claude", "cl", 15, 10, 300, session_id="cl1", source_ids=["m3"])
        self.assertEqual(triple(self.summary()), (125, 125, 125))
        self.claude("cl1", "m2", 50, 25)
        self.claude("cl1", "m3", 15, 10)
        self.t.invalidate_codex_cache()
        self.assertEqual(triple(self.summary()), (125, 125, 125))

    def test_id_match_clock_skew_and_no_charge_for_redelivery(self):
        u = usage(15, 10)
        self.cx([(self.now, "r1", "a", u, u)])
        for turn in ("r1", "r2", "r2"):
            self.hub.record_token_ledger("A", turn, "codex", "a", 15, 10, 300,
                                         session_id="cx", turn_id=turn, ts_ms=(self.now+3600)*1000)
        self.assertEqual(triple(self.summary()), (50, 50, 50))

    def test_unreadable_old_thread_cannot_be_charged_to_today(self):
        _, month = _local_usage_boundaries("utc8")
        self.cx([], missing=True, created=month.timestamp()-100, index=1110)
        self.hub.record_token_ledger("A", "t", "codex", "a", 100, 10, 10, session_id="cx")
        report = self.summary()
        self.assertEqual(triple(report), (1110, 110, 110))
        self.assertTrue(report["incomplete"])
        self.assertEqual(report["session"]["unclassifiedTokens"], 1000)

    def test_ag_overlap_bad_row_and_other_sources(self):
        self.ag("invalid", 5)
        self.ag(20, 5)
        self.hub.record_token_ledger("A", "t", "antigravity", "ag", 20, 5, 1000, session_id="ag1")
        self.hub.record_token_ledger("A", "u", "codex", "cx", 60, 40, 1000, session_id="sid")
        report = self.summary()
        self.assertEqual(triple(report), (125, 125, 125))
        self.assertTrue(report["warnings"])
        with patch.object(self.t, "_scan_claude_cli_jsonl", side_effect=OSError("bad transcript")):
            self.assertEqual(triple(self.summary()), (125, 125, 125))

    def test_no_200_transcript_or_12_model_truncation(self):
        for i in range(205):
            self.claude(f"cl{i}", f"turn{i}", 8, 2)
        for j in range(13):
            self.hub.record_token_ledger("A", f"t{j}", "codex", f"model{j}", 8, 2, 1000, session_id=f"sid{j}")
        r = self.summary()
        self.assertEqual(triple(r), (130, 2180, 2180))
        self.assertEqual(len(r["byModelSession"]), 13)
        self.assertEqual(sum(x["totalTokens"] for x in r["byModelMonth"]), 2180)

    def test_manual_refresh_is_fresh_and_does_not_inherit_other_thread(self):
        u = usage(4100, 100)
        self.cx([(self.now, "r1", "model", u, u)])
        def refresh(tid=""):
            return dispatch_tool(self.b, "collab_set_pipeline",
                                 {"action":"refresh_quota", "roomId":"B", "threadId":tid})
        first = refresh()["telemetry"]
        self.assertEqual(triple(first), (0, 4200, 4200))
        self.assertEqual((first["roomId"], first["threadId"]), ("B", ""))
        self.hub.record_token_ledger("B", "t", "codex", "m", 50, 20, 1000, session_id="s2")
        self.assertEqual(triple(refresh()["telemetry"]), (70, 4270, 4270))
        with self.assertRaises(ValueError):
            refresh("cx")
        with patch.object(self.t, "get_summary", side_effect=OSError("offline")):
            self.assertFalse(refresh()["ok"])

    def test_older_background_sample_cannot_replace_forced_result(self):
        def delayed(**kwargs):
            with patch.object(self.t, "get_summary", return_value={"session":{"totalTokens":99}}):
                self.b.get_telemetry_summary("", "B", force=True)
            return {"session":{"totalTokens":10}}
        with patch.object(self.t, "get_summary", side_effect=delayed):
            r = self.b._compute_telemetry_summary("", "B", "utc8")
        self.assertEqual(r["session"]["totalTokens"], 99)
        self.assertEqual(self.b.get_telemetry_summary("", "B")["session"]["totalTokens"], 99)

    def test_rollout_and_selected_thread_do_not_reuse_team_totals(self):
        u = usage(90, 10)
        self.cx([(self.now, "r", "a", u, u)])
        self.hub.record_token_ledger("A", "t", "codex", "a", 100, 10, 10, session_id="worker")
        team = self.b.get_telemetry_summary("cx", "A", force=True)
        self.assertEqual(triple(team), (210, 210, 210))
        self.hub.update_room("A", viewMode="rollout")
        with patch("server.tail_rollout", return_value={"sessionMeta":{"id":"cx"}}), patch("threading.Thread"):
            cold = dispatch_tool(self.b, "codex_tail_rollout", {"roomId":"A"})
            self.assertEqual(cold["telemetry"], {})
            self.b.get_telemetry_summary("cx", "A", force=True)
            warm = dispatch_tool(self.b, "codex_tail_rollout", {"roomId":"A"})
            self.assertEqual(triple(warm["telemetry"]), (100, 210, 210))
        self.hub.update_room("B", viewMode="bridge")
        self.hub.record_token_ledger("B", "t2", "codex", "a", 40, 10, 10, session_id="another")
        self.b.read_events = Mock(return_value={})
        self.b.get_telemetry_summary("cx", "B", force=True)
        data = dispatch_tool(self.b, "codex_read_events", {"threadId":"cx", "telemetryRoomId":"B"})
        self.assertEqual(data["telemetry"]["roomId"], "B")
        self.assertEqual(triple(data["telemetry"]), (100, 260, 260))

    def test_estimate_cannot_borrow_old_rate(self):
        self.b._active_turns = {"cx": (1, "new")}
        self.b._live_stream_stats = {"new": {"cjk_chars": 1000}}
        with patch.object(self.t, "get_rollout_tail_info", return_value={"latestTurnId":"old",
                          "recentTokPerSec":33.6, "latestTurnUsage":usage(1000, 500)}):
            turn = self.b.get_live_turn_override("cx")
        self.assertTrue(turn["estimated"])
        self.assertEqual((turn["totalTokens"], turn["tokPerSec"]), (720, 0))
