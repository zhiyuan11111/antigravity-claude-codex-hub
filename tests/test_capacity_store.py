"""Offline persistence, RPC, transactional admission and large roster regressions."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest
from unittest.mock import Mock, patch

from hub_store import HubStore, SWARM_DEFAULT_MAX_WORKERS, SWARM_MAX_WORKERS
from remote_hub_mcp import RemoteHubToolEngine
from server import TOOLS, dispatch_tool
from swarm_engine import SwarmEngine


class CapacityStoreTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "isolated.sqlite3"
        self.hub = HubStore(self.path)
        self.rid = "default"
        self.bridge = Mock(hub=self.hub)
        self.bridge._swarm_status_cache = {}
        self.bridge.swarm = SwarmEngine(self.hub, Mock(), is_ui_host_fn=lambda: True)
        # Keep launches and worktrees queued in this disposable store.
        self.enterContext(patch.object(self.bridge.swarm, "_drain_swarm_commands", return_value=None))
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("unexpected process")))

    def call(self, action, **kw):
        return dispatch_tool(self.bridge, "hub_swarm", {"roomId": self.rid, "action": action, **kw})

    def test_migrate_only_old_eights_once_and_override_sql_defaults(self):
        legacy = self.path.with_name("legacy.db")
        # Minimal old rooms schema, including its persistent DEFAULT 8.
        with closing(sqlite3.connect(legacy)) as db, db:
            db.execute("""CREATE TABLE rooms (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, cwd TEXT NOT NULL DEFAULT '',
                codex_thread_id TEXT NOT NULL DEFAULT '', pipeline_mode TEXT NOT NULL DEFAULT 'plan_then_exec',
                wake_mode TEXT NOT NULL DEFAULT 'auto', claude_standby_until_ms INTEGER NOT NULL DEFAULT 0,
                created_at_ms INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL,
                swarm_max_workers INTEGER NOT NULL DEFAULT 8)""")
            db.executemany("""INSERT INTO rooms(id,name,created_at_ms,updated_at_ms,swarm_max_workers)
                              VALUES (?, 'legacy', 1, 1, ?)""", [("old", 8), ("small", 5), ("custom", 22)])
        old = HubStore(legacy)
        self.assertEqual([old.get_room(rid)["swarmMaxWorkers"] for rid in ("default", "old", "small", "custom")],
                         [32, 32, 5, 22])
        self.assertEqual(old.get_or_create_room("via_lookup")["swarmMaxWorkers"], 32)
        self.assertEqual(old.create_room("new", base_room_id="small")["swarmMaxWorkers"], 32)
        old.update_room("old", swarmMaxWorkers=8)
        self.assertEqual(HubStore(legacy).get_room("old")["swarmMaxWorkers"], 8)

    def test_settings_schema_and_room_isolation(self):
        self.assertEqual((SWARM_DEFAULT_MAX_WORKERS, SWARM_MAX_WORKERS), (32, 64))
        schemas = {t["name"]: t["inputSchema"]["properties"] for t in TOOLS}
        self.assertEqual(schemas["collab_set_pipeline"]["swarmMaxWorkers"]["maximum"], 64)
        self.assertEqual(schemas["hub_swarm"]["n"]["maximum"], 64)
        self.assertNotIn("default", schemas["hub_swarm"]["n"])
        self.assertEqual(schemas["hub_swarm"]["tasks"]["maxItems"], 64)
        self.hub.get_or_create_room("other")
        for limit in (1, 8, 20, 22, 28, 32, 47, 64):
            self.bridge._swarm_status_cache[self.rid] = (1, {})
            result = dispatch_tool(self.bridge, "collab_set_pipeline", {"roomId": self.rid, "swarmMaxWorkers": limit})
            self.assertEqual(result["room"]["swarmMaxWorkers"], limit)
            self.assertEqual(self.call("status")["maxWorkers"], limit)
            self.assertNotIn(self.rid, self.bridge._swarm_status_cache)
        self.assertEqual(HubStore(self.path).get_room(self.rid)["swarmMaxWorkers"], 64)
        self.assertEqual(self.hub.get_room("other")["swarmMaxWorkers"], 32)
        self.assertFalse(self.hub.get_room(self.rid)["swarmEnabled"])
        self.assertIsNone(self.hub.claim_swarm_command(99))

    def test_preset_and_global_blueprints_keep_twenty_after_reload(self):
        data = {"preset": "trio_classic", "implementer": {"count": 20}}
        for save_global in (False, True):
            dispatch_tool(self.bridge, "collab_set_pipeline", {
                "roomId": self.rid, "action": "save_swarm_blueprint",
                "swarmBlueprint": data, "saveAsGlobal": save_global,
            })
            hub = HubStore(self.path)
            bp = hub.resolve_room_swarm_blueprint(self.rid)
            self.assertEqual(bp["effective"]["implementer"]["count"], 20)
            self.assertIn("20×", bp["summary"])
        self.assertEqual(hub.get_global_swarm_blueprint()["implementer"]["count"], 20)
        self.assertIsNone(self.hub.claim_swarm_command(99))

    def test_only_changing_count_preserves_readonly_model_and_workspace(self):
        slot = {"count": 3, "vendor": "claude", "model": "test-model", "workspace": "inherit",
                "permMode": "readonly_plan", "effort": ""}
        self.hub.set_room_swarm_blueprint(self.rid, {"implementer": slot})
        saved = self.hub.set_room_swarm_blueprint(self.rid, {"implementer": {"count": 20}})
        self.assertEqual(saved["effective"]["implementer"], {**slot, "count": 20})

    def test_room_with_eight_seats_used_adds_twenty_and_returns_full_roster(self):
        for name in ["planner", "verifier"] + [f"check-{i}" for i in range(6)]:
            self.hub.upsert_swarm_member(self.rid, name, role="verifier" if name == "verifier" else "worker",
                                         perm_mode="readonly_plan")
        result = self.call("add", name="dev", n=20, brief="isolated " * 220, workspace="inherit")
        self.assertEqual([m["name"] for m in result["added"]], [f"dev-{i}" for i in range(1, 21)])
        remote = RemoteHubToolEngine.__new__(RemoteHubToolEngine)
        remote.hub = self.hub
        info = remote._execute_tool(name="hub_get_status", args={}, cfg={"permissionLevel": "read"},
                                    token_info={}, room_id=self.rid)
        swarm = json.loads(info["content"][0]["text"])["swarm"]
        self.assertEqual((swarm["usedWorkers"], swarm["maxWorkers"], swarm["availableWorkers"]), (28, 32, 4))
        self.assertEqual(len(swarm["activeMembers"]), 31)
        self.assertGreater(len(json.dumps(result)), 32000)
        # Use a different room to avoid consuming a worker startup command.
        self.hub.get_or_create_room("receipt")
        cid = self.hub.enqueue_swarm_command("receipt", "add", "dev")
        self.assertEqual(self.hub.claim_swarm_command(72, "receipt")["id"], cid)
        self.hub.finish_swarm_command(cid, 72, result=result)
        self.assertEqual(self.hub.get_swarm_command(cid)["result"], result)

    def test_kickoff_honors_explicit_count_and_omitted_count(self):
        self.hub.set_room_swarm_blueprint(self.rid, {
            "kickoffMode": "direct_spawn", "implementer": {"count": 20, "workspace": "inherit"},
            "helpers": {"autoNarrator": False, "autoMonitor": False},
        })
        first = self.call("kickoff", goal="test")
        self.assertEqual(len(first["added"]), 25)
        self.assertEqual(sum(m["role"] == "worker" for m in first["added"]), 20)
        self.assertEqual(sum(m["role"] == "verifier" for m in first["added"]), 5)
        second = self.call("kickoff", goal="test", n=3)
        self.assertEqual(len(second["added"]), 3)
        with self.assertRaises(ValueError):
            self.call("add", name="bad", brief="test", n=0)

    def test_partial_failure_leaves_no_members_posts_commands_or_activated_room(self):
        original = self.hub.add_swarm_post

        def write(*args, **kwargs):
            if kwargs.get("startup_member") == "batch-11":
                raise RuntimeError("simulated write failure")
            return original(*args, **kwargs)

        with patch.object(self.hub, "add_swarm_post", side_effect=write), self.assertRaisesRegex(RuntimeError, "failure"):
            self.call("add", name="batch", n=20, brief="test", workspace="inherit")
        self.assertEqual([m["name"] for m in self.hub.list_swarm_members(self.rid)], ["coordinator"])
        self.assertFalse(self.hub.get_room(self.rid)["swarmEnabled"])
        self.assertEqual(self.hub.get_swarm_board_head(self.rid), 0)
        self.assertIsNone(self.hub.claim_swarm_command(9))

    def test_independent_hosts_cannot_both_consume_last_twenty_seats(self):
        stores = [self.hub, HubStore(self.path)]
        barrier = Barrier(2)

        def admit(i):
            hub = stores[i]
            names = [f"dev{i}-{j}" for j in range(20)]
            barrier.wait(timeout=5)
            try:
                with hub.swarm_admission(self.rid, names, "worker") as conn:
                    for name in names:
                        hub.upsert_swarm_member(self.rid, name, _conn=conn)
            except ValueError as exc:
                self.assertIn("席位不足", str(exc))
                return False
            return True

        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(admit, [0, 1]), [True, False])
        workers = [m for m in self.hub.list_swarm_members(self.rid) if m["role"] == "worker"]
        self.assertEqual(len(workers), 20)
        self.assertEqual(len({m["name"].split("-")[0] for m in workers}), 1)
