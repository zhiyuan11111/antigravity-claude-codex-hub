"""Local desktop pairing, dispatch-only callbacks and approvals. No live providers."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from codex_cli_bridge import CodexCliBridge
import hub_store as store
import hub_swarm_mcp as mcp
from server import _apply_codex_task_kind


class SharedCoordination(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "hub.sqlite3"
        self.hub = store.HubStore(self.db)
        self.rid = "coord_fixture"
        self.hub.get_or_create_room(self.rid)
        self.hub.update_room(self.rid, commander="codex", cwd=str(self.root),
                             swarmMaxWorkers=32, agOrchestrateMode="confirm_before_dispatch",
                             pipelineMode="free", agExecutor="auto", codexEngine="cli",
                             codexApprovalPolicy="on-request", codexSandbox="workspace-write",
                             swarmEnabled=True)
        self.room = self.hub.get_room(self.rid)

    def call(self, tool, **args):
        return mcp.handle_tool_call(
            self.hub, tool, args, default_room=self.rid, default_member="coordinator",
            is_coordinator=True, commander_vendor="codex", dispatch_tools=True,
            commander_generation=self.room["commanderGeneration"])

    def test_pair_checks_identity_and_single_consumer(self):
        original = self.root / "plugin" / "hub.sqlite3"
        original.parent.mkdir()
        self.assertEqual(store.resolve_hub_database(original), original)
        with sqlite3.connect(self.db) as conn:
            conn.execute("CREATE TABLE shared_store_identity (id INTEGER PRIMARY KEY,store_id TEXT)")
            conn.execute("INSERT INTO shared_store_identity VALUES(1,'expected')")
        conn.close()
        marker = original.with_name("desktop-link.json")
        for path, key in [(self.root / "lost" / "hub.sqlite3", "expected"), (self.db, "other")]:
            marker.write_text(json.dumps(dict(database=str(path), storeId=key)), "utf-8")
            with self.assertRaises(RuntimeError):
                store.resolve_hub_database(original)
            self.assertEqual(store.resolve_hub_database(original, str(self.root)), self.db)
        self.assertFalse((self.root / "lost").exists())
        marker.write_text(json.dumps(dict(database=str(self.db), storeId="expected")), "utf-8")
        peer = store.HubStore(store.resolve_hub_database(original, override=str(original)))
        self.assertEqual(peer.get_room(self.rid)["swarmMaxWorkers"], 32)
        self.assertEqual(peer.get_room(self.rid)["agOrchestrateMode"], "confirm_before_dispatch")
        self.call("hub_post_message", text="update")
        self.assertEqual(peer.get_swarm_board_head(self.rid), 1)
        self.assertTrue(self.hub.touch_ui_bridge_heartbeat(100))
        self.assertFalse(peer.touch_ui_bridge_heartbeat(200))
        peer.enqueue_swarm_command(self.rid, "kickoff", "coordinator", goal="fixture")
        self.assertIsNone(peer.claim_swarm_command(200))
        self.assertIsNotNone(self.hub.claim_swarm_command(100))
        self.assertIsNone(self.hub.claim_swarm_command(100))
        self.assertFalse(original.exists())

    def test_desktop_new_channel_uses_coordinator(self):
        with patch.object(store, "DESKTOP_DEFAULTS", True):
            new = self.hub.get_or_create_room("fresh")
        self.assertEqual(new["swarmMaxWorkers"], 32)
        self.assertEqual(new["agOrchestrateMode"], "confirm_before_dispatch")
        self.assertEqual(store.default_task_kind(new, "codex", coordinator_turn=True), "orchestrate")

    def test_no_pointing_no_self_acceptance_no_management_through_dispatch(self):
        for content in ("@worker start", "[done]", "[pass] worker #1 ok", "[rework] worker #2 fix"):
            with self.subTest(content=content), self.assertRaises(PermissionError):
                self.call("hub_post_message", text=content)
        for action in ("merge", "kill", "done", "model", "interrupt"):
            with self.assertRaises(PermissionError):
                self.call("hub_swarm", action=action)
        for action in ("kickoff", "add", "retry"):
            item = self.call("hub_swarm", action=action, goal="test", name="worker")
            self.assertEqual(item["phase"], "awaiting_approval")
            self.assertEqual(item["approvalId"], self.call("hub_swarm", action=action, goal="test", name="worker")["approvalId"])
        self.assertEqual(self.hub.get_swarm_board_head(self.rid), 0)
        self.assertIsNone(self.hub.claim_swarm_command(1))
        with self.assertRaises(PermissionError):
            self.call("hub_read_board", roomId="another")
        self.hub.update_room(self.rid, commander="claude")
        with self.assertRaises(PermissionError):
            self.call("hub_post_message", text="stale")

    def command(self, kind):
        cli = CodexCliBridge(self.hub, codex_home=self.root)
        with patch("codex_cli_bridge.resolve_codex_cli_binary", return_value="stub"), patch("threading.Thread") as start:
            result = cli.send_prompt(room_id=self.rid, prompt="report", kind=kind)
            self.assertTrue(result["ok"], result)
            return start.call_args.kwargs["args"][4]

    def test_callback_keeps_room_policy_and_only_enables_local_coordination(self):
        for kind in ("coordinate", "orchestrate", "plan", "review"):
            with self.subTest(kind=kind):
                cmd = self.command(kind)
                params = dict(input=[{"text":"test"}], sandboxPolicy={"type":"workspaceWrite"}, approvalPolicy="on-request")
                _apply_codex_task_kind(params, kind)
                self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", cmd)
                if kind in ("plan", "review"):
                    self.assertIn("read-only", cmd)
                    self.assertEqual(params["sandboxPolicy"]["type"], "readOnly")
                    self.assertFalse(any("hub_swarm.tools" in x for x in cmd))
                else:
                    self.assertEqual(params["sandboxPolicy"]["type"], "workspaceWrite")
                    self.assertEqual(params["approvalPolicy"], "on-request")
                    self.assertIn("workspace-write", cmd)
                    self.assertIn('approval_policy="on-request"', cmd)
                    for name in ("hub_swarm", "director_get_team_state", "hub_read_board", "hub_post_message"):
                        self.assertIn(f'mcp_servers.hub_swarm.tools.{name}.approval_mode="approve"', cmd)
                    self.assertIn('mcp_servers.hub_swarm.tools.hub_swarm_manage.approval_mode="prompt"', cmd)
        self.hub.update_room(self.rid, codexSandbox="read-only", codexApprovalPolicy="never", codexCliSessionId="fixture")
        cmd = self.command("coordinate")
        self.assertIn('sandbox_mode="read-only"', cmd)
        self.assertIn('approval_policy="never"', cmd)

    def test_desktop_host_renews_lease_and_resumes_claude_report_once(self):
        import threading
        from unittest.mock import Mock
        import standalone_app
        from server import AppServerBridge

        bridge = AppServerBridge.__new__(AppServerBridge)
        bridge.hub = self.hub
        bridge._handoff_stop = threading.Event()
        bridge._lock = threading.RLock()
        bridge._event_cond = threading.Condition()
        bridge._handoff_thread = None
        bridge._check_external_codex_completions = Mock()
        bridge.swarm = Mock()
        bridge.codex_cli = Mock()
        sent = threading.Event()

        def capture(**kwargs):
            sent.set()
            return {"ok": True}

        bridge.codex_cli.send_prompt.side_effect = capture
        bridge._dispatch_wake_event(dict(room=self.room, event=dict(
            id="fixture-wake", sourceAgent="claude", targetAgent="codex", reason="task_completed",
            relayRound=self.room["relayRound"], summaryText="progress")))
        lease = self.hub.touch_ui_bridge_heartbeat

        def window(*args, **kwargs):
            self.assertTrue(sent.wait(5))
            self.assertFalse(self.hub.touch_ui_bridge_heartbeat(os.getpid()+1))

        with patch("server.AppServerBridge", return_value=bridge), \
             patch("standalone_app.HubStandaloneServer"), patch("standalone_app._has_pywebview",return_value=True), \
             patch("standalone_app.get_standalone_runtime_info",return_value={"localUrl":"fixture"}), \
             patch("standalone_app._run_native_webview_window",side_effect=window), \
             patch("signal.signal"), patch.dict(sys.modules,win_tray=Mock()), \
             patch.object(self.hub,"touch_ui_bridge_heartbeat",wraps=lease) as beat:
            standalone_app.run_standalone_native("127.0.0.1", 0)
            bridge._handoff_thread.join(3)
            self.assertFalse(bridge._handoff_thread.is_alive())
            self.assertGreaterEqual(beat.call_count, 3)
        bridge.codex_cli.send_prompt.assert_called_once()
        sent_args = bridge.codex_cli.send_prompt.call_args.kwargs
        self.assertEqual(sent_args["kind"], "coordinate")
        self.assertIn("不得验收", sent_args["prompt"])
        self.assertFalse(self.hub.pop_queued_codex_handoffs())

    def test_slow_worktree_is_off_poll_path_and_never_replaces_live_diff(self):
        from threading import Event
        from swarm_engine import SwarmEngine
        engine = SwarmEngine(self.hub, CodexCliBridge(self.hub, codex_home=self.root))
        self.hub.upsert_swarm_member(self.rid, "impl", vendor="codex", engine="cli",
                                      workspace_mode="share", workspace_path=str(self.root / "one"),
                                      workspace_branch="feature", base_commit="old")
        entered, resume = Event(), Event()

        def slow(*args):
            entered.set()
            resume.wait(5)
            return {"dirtyCount": 1}

        def poll():
            members = engine.get_status(self.rid, poll=True)["members"]
            return next(m for m in members if m["name"] == "impl")["worktreeStatus"]

        with patch("swarm_engine.inspect_worktree_status", side_effect=slow) as inspect:
            try:
                self.assertIsNone(poll())
                self.assertTrue(entered.wait(2))
                reader = engine._tree_reader
                self.assertIsNone(poll())
                self.assertEqual(inspect.call_count, 1)
            finally:
                resume.set()
            reader.join(3)
            self.assertEqual(poll()["dirtyCount"], 1)
        with patch("swarm_engine.inspect_worktree_status", return_value={"dirtyCount": 2}) as inspect:
            self.assertEqual(engine.merge_member_worktree(room_id=self.rid, name="impl", mode="diff")["dirtyCount"], 2)
            inspect.assert_called_once()

    def test_app_server_nested_turn_ownership(self):
        self.hub.update_room(self.rid, codexThreadId="thread")
        task = self.hub.create_task(self.rid, "codex", "coordinate", "wake:claude", "progress",
                                    relay_round=self.room["relayRound"])
        self.hub.mark_task_in_progress(task["id"])
        self.hub.record_codex_turn_room("thread", "turn", self.rid, self.room["relayRound"], task["id"])
        meta = {"threadId": "thread", "x-codex-turn-metadata": {"thread_id":"thread","turn_id":"turn"}}
        self.assertEqual(mcp._codex_invocation(meta), ("thread", "turn"))
        self.assertEqual(mcp._codex_invocation({"threadId":"thread","turnId":"turn"}), ("thread", "turn"))
        cases = [meta, dict(meta, threadId="other"), dict(meta, turnId="stale"),
                 {"threadId":"thread"}, {"threadId":"thread","turnId":"stale"}]
        requests = [dict(id=i, jsonrpc="2.0", method="tools/call",
                         params=dict(name="hub_post_message",arguments={"text":"report"},_meta=m))
                    for i,m in enumerate(cases,1)]
        def run():
            proc = subprocess.run([sys.executable, "-B", mcp.__file__, "--db", str(self.db),
                                   "--codex-thread-context", "--dispatch-tools", "--coordinator",
                                   "--member", "coordinator"], encoding="utf-8", capture_output=True,
                                  input="".join(json.dumps(q)+"\n" for q in requests), timeout=20,
                                  env=dict(os.environ, COLLAB_HUB_DB=str(self.db)))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return [json.loads(json.loads(line)["result"]["content"][0]["text"])["ok"]
                    for line in proc.stdout.splitlines()]
        self.assertEqual(run(), [True, False, False, False, False])
        self.hub.complete_task(task["id"], "done")
        self.assertEqual(run(), [False] * len(cases))
        self.assertEqual(self.hub.get_swarm_board_head(self.rid), 1)

    def test_actual_stdio_four_tools_and_approval(self):
        cmd = self.command("coordinate")
        args = json.loads(next(a for a in cmd if a.startswith("mcp_servers.hub_swarm.args=")).split("=", 1)[1])
        calls = [("director_get_team_state", {}), ("hub_swarm", {"action":"status"}),
                 ("hub_post_message", {"text":"fixture progress"}), ("hub_read_board", {}),
                 ("hub_swarm", {"action":"kickoff","goal":"test"})]
        requests = [dict(id=i, jsonrpc="2.0", method="tools/call", params=dict(name=n, arguments=a))
                    for i,(n,a) in enumerate(calls,1)]
        proc = subprocess.run([sys.executable, "-B", *args], encoding="utf-8", capture_output=True,
                              input="".join(json.dumps(q)+"\n" for q in requests), timeout=20,
                              env=dict(os.environ, COLLAB_HUB_DB=str(self.db)))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        results = [json.loads(line)["result"] for line in proc.stdout.splitlines()]
        self.assertEqual(len(results), 5)
        self.assertFalse(any(r.get("isError") for r in results), results)
        self.assertIn("fixture progress", results[3]["content"][0]["text"])
        self.assertIn("awaiting_approval", results[4]["content"][0]["text"])
        self.assertIsNone(self.hub.claim_swarm_command(1))
