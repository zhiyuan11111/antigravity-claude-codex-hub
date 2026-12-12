"""Isolated regressions for Swarm launch permissions, dispatch and worker lifecycle."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from codex_cli_bridge import CodexCliBridge
from hub_store import HubStore
import hub_swarm_mcp as mcp
from swarm_engine import SwarmEngine, _build_claude_worker_command, build_agy_worker_command


class SwarmReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.hub = HubStore(self.root / "isolated.db")
        self.room = "fixture"
        self.hub.get_or_create_room(self.room)
        self.hub.update_room(self.room, cwd=str(self.root), swarmEnabled=True, commander="codex",
                             codexSandbox="danger-full-access", codexApprovalPolicy="never",
                             agPermMode="full_access", claudePermMode="full_access")
        self.hub.set_room_swarm_blueprint(self.room, {
            "implementer": {"workspace": "inherit", "vendor": "codex"},
            "helpers": {"autoNarrator": False, "autoMonitor": False},
        })
        self.cli = CodexCliBridge(self.hub, codex_home=self.root)
        self.engine = SwarmEngine(self.hub, self.cli, is_ui_host_fn=lambda: True)
        self.threads = self.enterContext(patch("threading.Thread"))
        self.enterContext(patch("codex_cli_bridge.resolve_codex_cli_binary", return_value="codex-stub"))
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("unexpected subprocess")))
        self.enterContext(patch("swarm_engine.ensure_worktree", side_effect=AssertionError("unexpected Git")))

    def add(self, name="alpha", **kwargs):
        return self.engine.add_workers(room_id=self.room, name=name, brief="test", workspace="inherit",
                                       auto_spawn_helpers=False, **kwargs)

    def coordinator(self, **args):
        wait = mcp._await_swarm_command

        def tick(hub, cmd_id, timeout_sec):
            self.engine._scheduler_tick()
            return wait(hub, cmd_id, timeout_sec=0.2)

        with patch.object(mcp, "_await_swarm_command", tick):
            return mcp.handle_tool_call(self.hub, "hub_swarm", args, default_room=self.room,
                                        default_member="coordinator", is_coordinator=True)

    def test_three_vendors_respect_role_member_and_room_restrictions(self):
        for vendor, restriction in (("codex", {"codexSandbox": "read-only"}),
                                    ("claude", {"claudePermMode": "readonly_plan"}),
                                    ("antigravity", {"agPermMode": "readonly_commander"})):
            for role, perm, restricted in (("worker", "readonly_plan", False),
                                            ("verifier", "full_access", False),
                                            ("monitor", "full_access", False),
                                            ("worker", "full_access", True)):
                with self.subTest(vendor=vendor, role=role, perm=perm, room_restricted=restricted):
                    if restricted:
                        self.hub.update_room(self.room, **restriction)
                    name = f"w{self.threads.call_count}"
                    self.hub.upsert_swarm_member(self.room, name, role=role, vendor=vendor,
                                                perm_mode=perm, workspace_path=str(self.root))
                    self.assertTrue(self.engine._launch_member_turn(self.room, name, startup=True))
                    args = self.threads.call_args.kwargs["args"]
                    if vendor == "codex":
                        cmd, prompt = args[4:6]
                        self.assertEqual(cmd[cmd.index("-s") + 1], "read-only")
                        self.assertIn('approval_policy="never"', cmd)
                        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", cmd)
                        self.assertNotIn("--coordinator", " ".join(cmd))
                    else:
                        member, _, prompt = args[:3]
                        self.assertEqual(member["permMode"], "readonly_plan")
                        mode = dict(role=member["role"], perm_mode=member["permMode"])
                        if vendor == "antigravity":
                            cmd = build_agy_worker_command("stub", "stub", **mode)
                            policy = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]
                            self.assertIn("write_file(*)", policy["deny"])
                            self.assertIn("command(*)", policy["deny"])
                            self.assertNotIn("mcp(*)", policy["allow"])
                        else:
                            cmd = _build_claude_worker_command("stub", self.root / "stub.json", **mode)
                            self.assertIn("--strict-mcp-config", cmd)
                            self.assertIn("Bash", cmd[cmd.index("--disallowedTools") + 1])
                            self.assertNotIn("Bash", cmd[cmd.index("--allowedTools") + 1])
                            self.assertIn("hub_post_message", cmd[cmd.index("--allowedTools") + 1])
                        self.assertNotIn("--dangerously-skip-permissions", cmd)
                    self.assertIn("只读", prompt)
                    self.assertNotIn("仅修改 brief", prompt)

    def test_planner_reuse_must_still_be_readonly(self):
        self.add("planner")
        self.hub.set_room_swarm_blueprint(self.room, {
            "kickoffMode": "meeting_then_spawn",
            "planner": {"enabled": True, "vendor": "codex", "workspace": "inherit"},
            "helpers": {"autoNarrator": False, "autoMonitor": False},
        })
        result = self.coordinator(action="kickoff", goal="plan")
        self.assertFalse(result["reusedPlanner"])
        self.assertEqual(result["planner"], "planner-2")
        self.assertEqual(result["added"][0]["permMode"], "readonly_plan")

    def test_both_coordinators_add_and_merge_match_direct_dispatch(self):
        for vendor in ("claude", "codex"):
            with self.subTest(vendor=vendor):
                self.hub.update_room(self.room, commander=vendor)
                name = f"impl-{vendor}"
                result = self.coordinator(action="add", name=name, brief="audit", vendor="codex",
                                          permMode="readonly_plan", workspace="inherit")
                self.assertEqual(result["added"][0]["permMode"], "readonly_plan")
                self.hub.update_swarm_member(self.room, name, workspaceMode="share",
                                             workspacePath=str(self.root), workspaceBranch="test-branch")
                with self.assertRaisesRegex(RuntimeError, "仍在工作"):
                    self.engine.merge_member_worktree(room_id=self.room, name=name, mode="merge")
                self.threads.call_args.kwargs["args"][-1]({"ok": True})
                self.cli._get_state(self.room, name).run = None
                with self.assertRaisesRegex(RuntimeError, "验收"):
                    self.coordinator(action="merge", name=name, mergeMode="merge")
                with self.hub._swarm_write(self.room) as db:
                    db.execute("INSERT INTO swarm_reviews(room_id,worker,verifier,status,head_sha) VALUES (?,?,?,'approved','hash')",
                               (self.room, name, "coordinator"))
                with self.assertRaisesRegex(PermissionError, "独立只读"):
                    self.engine.merge_member_worktree(room_id=self.room, name=name, mode="merge")
                self.hub.upsert_swarm_member(self.room, "qa", role="verifier", perm_mode="readonly_plan")
                room = self.hub.get_room(self.room)
                review = self.engine._reviews
                ticket = review.request(room, self.hub.get_swarm_member(self.room, name), "qa", "hash",
                                        "ready", manual=True)["reviewTicket"]
                self.hub.acknowledge_swarm_posts(self.room, "qa", self.hub.pending_swarm_posts(self.room, "qa", limit=20))
                self.hub.add_swarm_post(self.room, "qa", f"@coordinator [pass] {name} #{ticket} verified")
                self.assertTrue(review.decide(room, "qa", "pass", name, ticket, "verified"))
                with patch("swarm_engine.validate_worktree", return_value={"headSha": "hash"}), \
                     patch("swarm_engine.inspect_worktree_status", return_value={"dirtyCount": 0}), \
                     patch("swarm_engine.integrate_worktree", return_value={"ok": True, "mergedCommits": 1}) as merge:
                    direct = self.engine.merge_member_worktree(room_id=self.room, name=name, mode="merge")
                    with self.hub._swarm_write(self.room) as db:
                        db.execute("UPDATE swarm_reviews SET status='approved' WHERE room_id=? AND worker=?", (self.room, name))
                    queued = self.coordinator(action="merge", name=name, mergeMode="merge")
                    self.assertEqual(queued, direct)
                    self.assertEqual(merge.call_count, 2)
                    self.assertEqual(merge.call_args_list[0], merge.call_args_list[1])
                with patch("swarm_engine.inspect_worktree_status", return_value={"dirtyCount": 0}), \
                     patch("swarm_engine.integrate_worktree") as merge:
                    self.assertEqual(self.coordinator(action="merge", name=name)["dirtyCount"], 0)
                    merge.assert_not_called()

    def test_failed_worktree_cleanup_keeps_binding(self):
        self.add()
        self.hub.update_swarm_member(self.room, "alpha", workspaceMode="share",
                                     workspacePath=str(self.root), workspaceBranch="test-branch")
        with patch("swarm_engine.remove_worktree", return_value={"ok": False, "error": "locked"}):
            with self.assertRaisesRegex(RuntimeError, "locked"):
                self.engine.kill_member(room_id=self.room, name="alpha", force=True)
        m = self.hub.get_swarm_member(self.room, "alpha")
        self.assertNotEqual(m["state"], "killed")
        self.assertEqual((m["workspacePath"], m["workspaceBranch"]), (str(self.root), "test-branch"))

    def test_busy_mentions_survive_own_replies_restart_and_prompt_limit(self):
        with patch.object(self.cli, "send_prompt", return_value={"ok": True}) as send:
            self.add()
            initial = self.hub.get_swarm_member(self.room, "alpha")["lastReadSeq"]
            for i in range(14):
                self.hub.add_swarm_post(self.room, "user", f"@alpha todo-{i:02}", mentions=["alpha"])
            self.hub.add_swarm_post(self.room, "alpha", "my own report")
            self.hub.add_swarm_post(self.room, "user", "unrelated")
            self.engine._scheduler_tick()
            self.assertEqual(send.call_count, 1)
            self.assertEqual(self.hub.get_swarm_member(self.room, "alpha")["lastReadSeq"], initial)
            send.call_args.kwargs["on_complete"]({"ok": True})
            self.engine = SwarmEngine(HubStore(self.hub.db_path), self.cli, is_ui_host_fn=lambda: True)
            for count in (2, 3):
                self.engine._scheduler_tick()
                self.assertEqual(send.call_count, count)
                send.call_args.kwargs["on_complete"]({"ok": True})
            self.engine._scheduler_tick()
            self.assertEqual(send.call_count, 3)
            prompts = "".join(c.kwargs["prompt"] for c in send.call_args_list[1:])
            for i in range(14):
                self.assertEqual(prompts.count(f"todo-{i:02}"), 1)
            self.assertNotIn("unrelated", prompts)
            self.assertNotIn("my own report", prompts)
            self.assertFalse(self.hub.pending_swarm_workers(self.room))

    def test_filtered_read_before_dispatch_does_not_ack_other_channels(self):
        with patch.object(self.cli, "send_prompt", return_value={"ok": True}) as send:
            self.add(channels=["side"])
            self.hub.add_swarm_post(self.room, "user", "@alpha unread", channel="main", mentions=["alpha"])
            self.hub.add_swarm_post(self.room, "user", "@alpha consumed", channel="side", mentions=["alpha"])
            self.engine.read_board(room_id=self.room, channel="side", as_member="alpha")
            send.call_args.kwargs["on_complete"]({"ok": True})
            self.engine._scheduler_tick()
            self.assertEqual(send.call_count, 2)
            self.assertIn("unread", send.call_args.kwargs["prompt"])
            self.assertNotIn("consumed", send.call_args.kwargs["prompt"])
            self.assertFalse(self.hub.pending_swarm_workers(self.room))

    def test_wake_claim_cannot_replay_acknowledged_batch(self):
        with patch.object(self.cli, "send_prompt", return_value={"ok": True}) as send:
            self.add()
            post = self.hub.add_swarm_post(self.room, "user", "@alpha next", mentions=["alpha"])
            send.call_args.kwargs["on_complete"]({"ok": True})
            self.hub.acknowledge_swarm_posts(self.room, "alpha", [post])
            self.assertFalse(self.hub.start_swarm_member_turn(self.room, "alpha", 1, 0, wake_seqs=(post["seq"],)))
            self.engine._scheduler_tick()
            self.assertEqual(send.call_count, 1)

    def test_explicit_read_interrupt_kill_and_round_end_suppress_stale_mentions(self):
        with patch.object(self.cli, "send_prompt", return_value={"ok": True}) as send:
            for i, action in enumerate(("read", "interrupt", "kill", "done", "disable")):
                with self.subTest(action=action):
                    name = f"w{i}"
                    self.add(name)
                    finish = send.call_args.kwargs["on_complete"]
                    self.engine.post_message(room_id=self.room, text=f"@{name} next")
                    self.assertEqual(self.hub.pending_swarm_workers(self.room), {name})
                    if action == "read":
                        mcp.handle_tool_call(self.hub, "hub_read_board", {}, default_member=name, default_room=self.room)
                    elif action == "interrupt":
                        self.engine.interrupt_member(self.room, name)
                    elif action == "kill":
                        self.engine.kill_member(room_id=self.room, name=name)
                    elif action == "done":
                        self.coordinator(action="done")
                    else:
                        self.hub.update_room(self.room, swarmEnabled=False)
                    finish({"ok": True})
                    self.hub.update_room(self.room, swarmEnabled=True, swarmDone=False)
                    self.engine._scheduler_tick()
                    self.assertFalse(self.hub.pending_swarm_workers(self.room))
                    self.assertEqual(send.call_count, i + 1)

    def test_active_members_and_watchdog_300_ticks(self):
        self.add("worker-a")
        self.add("worker-b", vendor="claude")
        self.add("monitor", role="monitor", vendor="antigravity")
        self.engine._wake_monitor_async(self.room, "monitor")
        self.assertEqual(len(self.engine._live_working_keys()), 3)
        for handle in self.engine._procs.values():
            handle.started_mono -= 301
        with patch("swarm_engine._log") as log:
            for i in range(300):
                if i == 149:
                    cmd = self.hub.enqueue_swarm_command(self.room, "interrupt", "worker-b")
                self.engine._scheduler_tick()
            self.assertFalse([c for c in log.call_args_list if "error" in c.args[0].lower()])
        self.assertEqual(self.hub.get_swarm_command(cmd)["status"], "done")
        self.assertTrue(self.engine._procs[self.room, "worker-b"].interrupted)
        self.assertEqual(self.hub.get_swarm_member(self.room, "monitor")["state"], "waiting")
        self.assertNotIn((self.room, "monitor"), self.engine._live_working_keys())
        self.assertIn((self.room, "worker-a"), self.cli.running_keys())
        self.assertFalse(self.engine._procs[self.room, "worker-a"].interrupted)

    def test_watchdog_failure_does_not_block_new_commands(self):
        self.add("alpha")
        cmd = self.hub.enqueue_swarm_command(self.room, "interrupt", "alpha")
        with patch.object(self.engine, "_reconcile_stuck_members", side_effect=RuntimeError("fault")):
            self.engine._scheduler_tick()
        self.assertEqual(self.hub.get_swarm_command(cmd)["status"], "done")
        self.assertTrue(self.engine._procs[self.room, "alpha"].interrupted)

    def test_legacy_database_upgrade_preserves_old_rows(self):
        self.add()
        before = self.hub.get_swarm_member(self.room, "alpha")
        post = self.hub.add_swarm_post(self.room, "user", "@alpha queued", mentions=["alpha"])
        with closing(sqlite3.connect(self.hub.db_path)) as db:
            db.execute("DROP TABLE swarm_pending_wakes")
            db.execute("UPDATE swarm_commands SET payload_json = ? WHERE id = ?",
                       (json.dumps({"seq": post["seq"]}), post["commandId"]))
            db.commit()
        upgraded = HubStore(self.hub.db_path)
        self.assertEqual(upgraded.get_swarm_member(self.room, "alpha"), before)
        self.assertFalse(upgraded.pending_swarm_workers(self.room))
        self.engine._scheduler_tick()
        self.assertEqual(upgraded.pending_swarm_workers(self.room), {"alpha"})
