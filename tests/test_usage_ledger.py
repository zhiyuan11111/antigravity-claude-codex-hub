"""Isolated CLI transcripts on a temporary SQLite store. No credentials or live services."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from agy_bridge import AgyRoomRunner
import claude_cli_bridge as cl
import codex_cli_bridge as cx
from hub_store import HubStore
from swarm_engine import SwarmEngine, _WorkerProcHandle


def proc(*events, rc=0):
    mock = Mock(stdin=io.StringIO(), stderr=io.StringIO(), stdout=io.StringIO(
        "\n".join(json.dumps(event) for event in events)))
    mock.poll.return_value = mock.wait.return_value = rc
    return mock


def claude(sid, n=1, error=""):
    return {"type": "result", "session_id": sid, "result": error or "ok", "is_error": bool(error),
            "usage": {"input_tokens": 10*n, "cache_read_input_tokens": 3*n,
                      "cache_creation_input_tokens": 2*n, "output_tokens": 10*n}}


def ag(sid, n=1, status="SUCCESS"):
    return {"event": "result", "result": {"status": status, "response": "ok", "conversation_id": sid,
            "usage": {"input_tokens": 12*n, "cache_read_tokens": 3*n, "output_tokens": 10*n}}}


class LedgerTests(unittest.TestCase):
    room = "fixture"

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        self.hub = HubStore(self.tmp / "isolated.db")
        self.hub.get_or_create_room(self.room)
        self.hub.update_room(self.room, cwd=str(self.tmp), claudeCliSessionId="old")
        self.cli = cx.CodexCliBridge(self.hub, codex_home=self.tmp)
        self.swarm = SwarmEngine(self.hub, self.cli)
        self.popen = self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("unexpected subprocess")))
        for fn, value in (("resolve_claude_cli_binary", "stub"), ("check_cli_network_guard", {"ready": True}),
                          ("CliIsolationContext.from_guard", Mock()), ("build_isolated_cli_env", {}),
                          ("resolve_agy_binary", "stub"), ("build_agy_worker_command", ["stub"])):
            self.enterContext(patch("swarm_engine." + fn, return_value=value))
        self.enterContext(patch.object(cl, "build_isolated_cli_env", return_value={}))
        self.enterContext(patch.object(cl, "refresh_claude_oauth_quota_async"))
        self.enterContext(patch.object(cl._ClaudeSessionOutputTracker, "get_outputs", return_value={}))
        self.msg = {"type": "assistant", "session_id": "old",
                    "message": {"id": "m1", "model": "mock", "usage": claude("old")["usage"],
                                "content": [{"type": "text", "text": "a"*72}]}}

    def swarm_run(self, vendor, name, child):
        self.popen.side_effect = [child]
        done = Mock()
        member = {"roomId": self.room, "name": name, "model": "mock"}
        handle = _WorkerProcHandle(name, vendor)
        if vendor == "claude":
            self.swarm._run_claude_worker(member, str(self.tmp), "p", ["stub"], handle, done)
        else:
            self.swarm._run_agy_worker(member, str(self.tmp), "p", handle, done)
        done.assert_called_once()
        return done.call_args.args[0]["ok"]

    def commander(self, *children):
        self.popen.side_effect = children
        manager = cl.ClaudeCliBridgeManager(self.hub)
        state = manager._state(self.room)
        run = state.run = cl._CliRun("task", "claim", state.run_gen)
        with patch.object(manager, "_build_room_context_prefix", return_value=""), \
             patch.object(self.hub, "complete_claude_task", return_value={"completionApplied": False}) as complete:
            manager._run_worker(state, run, "stub", "p", "implement", Mock())
            complete.assert_called_once()
        return run.live_usage

    def rows(self):
        return self.hub.list_token_ledger(room_id=self.room)

    def test_claude_swarm_multiple_members_and_failed_usage(self):
        self.assertTrue(self.swarm_run("claude", "a", proc(self.msg, self.msg, claude("old"), claude("old"))))
        self.assertTrue(self.swarm_run("claude", "b", proc(claude("two", 2))))
        self.assertFalse(self.swarm_run("claude", "a", proc(claude("old", error="failed"), rc=1)))
        first, second, failed = self.rows()
        self.assertEqual([r["totalTokens"] for r in self.rows()], [25, 50, 25])
        self.assertEqual([first["sessionId"], second["sessionId"], failed["sessionId"]], ["old", "two", "old"])
        self.assertEqual(first["sourceIds"], ["m1"])
        self.assertEqual((first["inputTokens"], first["cachedInputTokens"]), (15, 3))
        self.assertFalse(first["estimated"])
        self.assertTrue(second["taskId"].startswith("swarm:b:"))

    def test_terminal_claude_usage_wins_even_zero(self):
        live = self.commander(proc(self.msg, self.msg, claude("old"), claude("old")))
        self.assertEqual(live["totalTokens"], 25)
        self.assertFalse(live["estimated"])
        self.assertEqual(self.rows()[0]["sourceIds"], ["m1"])
        self.assertFalse(self.hub.get_task_token_map(self.room)["task"]["estimated"])
        live = self.commander(proc(self.msg, claude("old", 0)))
        self.assertEqual(live["totalTokens"], 0)
        self.assertEqual(len(self.rows()), 1)

    def test_claude_fallback_deduplicated_and_marked_estimated(self):
        live = self.commander(proc(self.msg, self.msg))
        self.assertEqual(live["totalTokens"], 35)
        self.assertTrue(live["estimated"])
        self.assertEqual(self.rows()[0]["totalTokens"], 35)
        self.hub.record_token_ledger(self.room, "task", "claude", "mock", 4, 1, 400)
        task = self.hub.get_task_token_map(self.room)["task"]
        self.assertTrue(task["estimated"])
        self.assertEqual(task["totalTokens"], 40)
        no_fields = {"type": "assistant", "message": {"id": "m2", "content": [{"type": "text", "text": "b"*72}]}}
        self.assertFalse(self.swarm_run("claude", "a", proc(no_fields, no_fields, rc=1)))
        self.assertEqual(self.rows()[-1]["outputTokens"], 20)
        self.assertTrue(self.rows()[-1]["estimated"])

    def test_claude_failed_resume_is_counted_before_retry(self):
        self.commander(proc(claude("old", error="No conversation found"), rc=1), proc(claude("new", 2)))
        self.assertEqual([(r["sessionId"], r["totalTokens"]) for r in self.rows()], [("old", 25), ("new", 50)])
        task = self.hub.get_task_token_map(self.room)["task"]
        self.assertEqual(task["totalTokens"], 75)
        self.assertFalse(task["estimated"])

    def test_codex_failed_and_completed_terminal_frames_are_snapshots(self):
        for i, failed in enumerate((True, False)):
            turn = f"turn-{i}"
            state = self.cli._get_state(self.room, "cx")
            run = state.run = cx._CliRun(f"t{i}", "cx", 123)
            event = {"type": "turn.failed" if failed else "turn.completed",
                     "usage": {"input_tokens": 15, "cached_input_tokens": 3, "output_tokens": 10}}
            self.popen.side_effect = [proc({"type": "thread.started", "thread_id": "sid"},
                                           {"type": "turn.started", "turn_id": turn}, event, event, rc=int(failed))]
            done = Mock()
            self.cli._run_worker(state, run, self.room, str(self.tmp), ["stub"], "p", "implement", False, True, done)
            self.assertEqual(done.call_args.args[0]["ok"], not failed)
        self.assertEqual([(r["sessionId"], r["turnId"], r["totalTokens"]) for r in self.rows()],
                         [("sid", "turn-0", 25), ("sid", "turn-1", 25)])

    def test_ag_anonymous_and_new_sessions_never_subtract_other_members(self):
        for n, sid in enumerate(("", "", "new1", "new2"), start=1):
            self.assertTrue(self.swarm_run("antigravity", str(n), proc(ag(sid, n))))
        self.assertEqual([r["totalTokens"] for r in self.rows()], [25, 50, 75, 100])
        self.assertEqual(self.hub.list_token_ledger(since_ms=1), self.rows())

    def test_ag_replay_out_of_order_and_failed_turn(self):
        for n in [1, 2, 1, 2]:
            self.assertTrue(self.swarm_run("antigravity", "a", proc(ag("one", n))))
        self.assertFalse(self.swarm_run("antigravity", "a", proc(ag("one", 3, "ERROR"), rc=1)))
        self.assertEqual([r["totalTokens"] for r in self.rows()], [25, 25, 25])

    def test_ag_write_failure_rolls_back_high_water_mark(self):
        with patch.object(self.hub, "record_token_ledger", side_effect=sqlite3.OperationalError("mock fault")):
            self.assertTrue(self.swarm_run("antigravity", "a", proc(ag("one"))))
        with closing(self.hub._connect()) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ag_session_usage").fetchone()[0], 0)
        self.assertTrue(self.swarm_run("antigravity", "a", proc(ag("one"))))
        self.assertTrue(self.swarm_run("antigravity", "a", proc(ag("one", 2))))
        self.assertEqual([r["totalTokens"] for r in self.rows()], [25, 25])

    def test_ag_concurrent_same_cumulative_snapshot_once(self):
        def record(n):
            return self.hub.record_ag_usage("shared", room_id=self.room, task_id=str(n), model="mock",
                                            usage=ag("shared")["result"]["usage"], duration_ms=100)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(record, range(8)))
        self.assertEqual(results.count((15, 3, 10)), 1)
        self.assertEqual(results.count((0, 0, 0)), 7)
        self.assertEqual(len(self.rows()), 1)

    def test_ag_live_is_estimated_and_init_links_result_without_session_id(self):
        runner = AgyRoomRunner(self.hub, self.room)
        runner._running = True
        runner._active_task_id = "t"
        runner._other_chars = 72
        runner._interrupted = True
        live = runner.get_live_state()["liveTurnUsage"]
        self.assertTrue(live["estimated"])
        self.assertEqual(live["totalTokens"], 20)
        runner._apply_event_unlocked({"event": "init", "conversation_id": "sid"}, 0)
        runner._apply_event_unlocked(ag("", 1, "ERROR"), 0)
        row, = self.rows()
        self.assertFalse(row["estimated"])
        self.assertEqual((row["sessionId"], row["totalTokens"]), ("sid", 25))

    def test_old_database_migration_retains_counts_and_legacy_delta_behavior(self):
        db = self.tmp / "legacy.db"
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.executescript("""
                CREATE TABLE token_ledger (
                    id INTEGER PRIMARY KEY, room_id TEXT, task_id TEXT, provider TEXT, model TEXT,
                    input_tokens INTEGER, cached_input_tokens INTEGER, output_tokens INTEGER,
                    total_tokens INTEGER, duration_ms INTEGER, tok_per_sec REAL, ts_ms INTEGER);
                INSERT INTO token_ledger VALUES (1,'fixture','a','antigravity','mock',15,3,10,25,100,100,1);
                INSERT INTO token_ledger VALUES (2,'fixture','b','antigravity','mock',30,6,20,50,100,200,2);
            """)
        self.hub = HubStore(db)
        self.hub.record_ag_usage("fresh", room_id=self.room, task_id="c", model="mock",
                                 usage=ag("fresh", 3)["result"]["usage"], duration_ms=100)
        self.assertEqual([r["totalTokens"] for r in self.rows()], [25, 25, 75])
        self.assertEqual([r["totalTokens"] for r in self.hub.list_token_ledger(2, self.room)], [25, 75])
        with closing(self.hub._connect()) as conn:
            raw = conn.execute("SELECT total_tokens FROM token_ledger ORDER BY id").fetchall()
        self.assertEqual([r[0] for r in raw], [25, 50, 75])
