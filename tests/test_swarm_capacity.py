"""Swarm seat limits, atomic admission and coordinator parity. No real worker or Git process."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest
from unittest.mock import Mock, patch

from hub_store import HubStore, SWARM_DEFAULT_MAX_WORKERS, SWARM_MAX_WORKERS
import hub_swarm_mcp as mcp
from swarm_engine import SwarmEngine


class SwarmCapacityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.hub = HubStore(self.root / "isolated.db")
        self.room = "capacity"
        self.hub.get_or_create_room(self.room, cwd=str(self.root))
        self.hub.update_room(self.room, commander="codex")
        self.blueprint(2)
        self.cli = Mock()
        self.cli.running_keys.return_value = set()
        self.cli.send_prompt.return_value = {"ok": True}
        self.engine = SwarmEngine(self.hub, self.cli, is_ui_host_fn=lambda: True)
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("unexpected process")))
        self.enterContext(patch("swarm_engine.ensure_worktree", side_effect=AssertionError("unexpected Git")))

    def blueprint(self, count, verifier=True):
        self.hub.set_room_swarm_blueprint(self.room, {
            "kickoffMode": "direct_spawn",
            "implementer": {"vendor": "codex", "count": count, "workspace": "inherit"},
            "verifier": {"enabled": verifier, "vendor": "codex", "workspace": "inherit"},
            "helpers": {"autoNarrator": False, "autoMonitor": False},
        })

    def coordinator(self, tool="hub_swarm", **args):
        wait = mcp._await_swarm_command

        def tick(hub, command_id, timeout_sec):
            self.engine._scheduler_tick()
            return wait(hub, command_id, timeout_sec=0.2)

        with patch.object(mcp, "_await_swarm_command", tick):
            return mcp.handle_tool_call(self.hub, tool, args, default_member="coordinator",
                                        default_room=self.room, is_coordinator=True)

    def test_default_32_accepts_twenty_more_with_eight_seated(self):
        self.assertEqual((SWARM_DEFAULT_MAX_WORKERS, SWARM_MAX_WORKERS), (32, 64))
        for name, role in [("planner", "worker"), ("verifier", "verifier"), ("monitor", "monitor"),
                           ("narrator", "narrator")] + [(f"check-{i}", "worker") for i in range(6)]:
            self.hub.upsert_swarm_member(self.room, name, role=role, state="waiting")
        self.hub.upsert_swarm_member(self.room, "old", role="worker", state="killed")
        self.assertEqual(self.engine.get_status(self.room)["usedWorkers"], 8)
        with patch.object(self.engine, "_wake_narrator_async", return_value=False):
            result = self.coordinator(action="kickoff", goal="run", n=20)
        self.assertEqual(len(result["added"]), 24)  # 20 authors and four additional reviewers
        self.assertEqual(len(result["reviewers"]), 5)
        self.assertEqual(self.cli.send_prompt.call_count, 24)
        for status in (self.engine.get_status(self.room), self.coordinator(action="status"),
                       self.coordinator(tool="director_get_team_state")):
            self.assertEqual((status["usedWorkers"], status["maxWorkers"], status["availableWorkers"]), (32, 32, 0))

    def test_blueprint_count_and_verifier_fit_exactly(self):
        self.hub.update_room(self.room, swarmMaxWorkers=21)
        self.blueprint(20)
        result = self.engine.kickoff_default_swarm(room_id=self.room, goal="run")
        self.assertEqual(len(result["added"]), 21)
        self.assertIn("席位有限", result["warning"])
        verifier = result["added"][-1]
        self.assertEqual((verifier["role"], verifier["groupName"], verifier["permMode"]),
                         ("verifier", "", "readonly_plan"))
        self.assertEqual(self.cli.send_prompt.call_count, 21)

    def test_no_partial_kickoff_when_verifier_would_overflow(self):
        self.hub.update_room(self.room, swarmMaxWorkers=20, swarmTitle="before", swarmDone=True)
        with self.assertRaisesRegex(RuntimeError, "验收员.*还缺 1 席"):
            self.coordinator(action="kickoff", title="after", goal="run", tasks=[str(i) for i in range(20)])
        self.assertEqual(self.hub.get_room(self.room)["swarmTitle"], "before")
        self.assertTrue(self.hub.get_room(self.room)["swarmDone"])
        self.assertEqual(self.hub.get_swarm_board_head(self.room), 0)
        self.assertEqual(self.engine.get_status(self.room)["usedWorkers"], 0)
        self.cli.send_prompt.assert_not_called()

    def test_64_mcp_members_and_full_result_across_queue(self):
        self.hub.update_room(self.room, swarmMaxWorkers=64)
        tools = mcp._build_tools(self.room, "coordinator", is_coordinator=True)
        props = next(t for t in tools if t["name"] == "hub_swarm")["inputSchema"]["properties"]
        self.assertEqual((props["n"]["maximum"], props["tasks"]["maxItems"]), (64, 64))
        result = self.coordinator(action="add", name="batch", brief="test " * 120, n=64,
                                  vendor="codex", workspace="inherit")
        self.assertEqual(len(result["added"]), 64)
        self.assertEqual(result["added"][-1]["name"], "batch-64")
        self.assertEqual(self.cli.send_prompt.call_count, 64)
        with closing(sqlite3.connect(self.hub.db_path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM swarm_commands WHERE status!='done'").fetchone()[0], 0)
        with self.assertRaisesRegex(ValueError, "64"):
            self.engine.add_workers(room_id=self.room, name="overflow", brief="test", n=65)
        with self.assertRaisesRegex(ValueError, "席位不足"):
            self.engine.add_workers(room_id=self.room, name="overflow", brief="test")
        self.assertEqual(self.hub.get_swarm_board_head(self.room), 64)

    def test_rollback_when_verifier_insert_fails(self):
        original = self.hub.add_swarm_post

        def insert(*args, **kwargs):
            if kwargs.get("startup_member") == "verifier":
                raise RuntimeError("fixture failure")
            return original(*args, **kwargs)

        with patch.object(self.hub, "add_swarm_post", side_effect=insert):
            with self.assertRaisesRegex(RuntimeError, "fixture failure"):
                self.engine.kickoff_default_swarm(room_id=self.room, goal="run")
        self.assertEqual(self.engine.get_status(self.room)["usedWorkers"], 0)
        self.assertEqual(self.hub.get_swarm_board_head(self.room), 0)
        with closing(sqlite3.connect(self.hub.db_path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM swarm_commands").fetchone()[0], 0)
        self.cli.send_prompt.assert_not_called()

    def test_concurrent_hosts_cannot_both_take_last_two_seats(self):
        self.hub.update_room(self.room, swarmMaxWorkers=2)
        gate = Barrier(2)

        def add(name):
            hub = HubStore(self.hub.db_path)
            engine = SwarmEngine(hub, self.cli, is_ui_host_fn=lambda: True)
            admit = hub.swarm_admission

            def synchronized(*args, **kwargs):
                gate.wait(timeout=10)
                return admit(*args, **kwargs)

            with patch.object(hub, "swarm_admission", side_effect=synchronized):
                try:
                    engine.add_workers(room_id=self.room, name=name, vendor="codex", brief="test", n=2)
                    return True
                except ValueError as exc:
                    self.assertIn("席位不足", str(exc))
                    return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(add, ["red", "blue"]))
        self.assertCountEqual(outcomes, [True, False])
        self.assertEqual(self.engine.get_status(self.room)["usedWorkers"], 2)
        self.assertEqual(self.cli.send_prompt.call_count, 2)
