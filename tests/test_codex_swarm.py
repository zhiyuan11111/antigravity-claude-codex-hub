"""Regression tests for Codex coordinator routing and the MCP kickoff queue.

Run with python -B -m unittest discover -s tests. All databases, views and
workspaces are temporary. No vendor process, live hub or Git worktree is used.
"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from codex_cli_bridge import CodexCliBridge
from hub_store import HubStore
import hub_swarm_mcp as mcp
from server import AppServerBridge, dispatch_tool
from swarm_engine import SwarmEngine, build_agy_worker_command


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.room = "room_fixture"
        self.hub = HubStore(self.root / "isolated.sqlite3")
        self.hub.get_or_create_room(self.room)
        self.hub.update_room(
            self.room, cwd=str(self.root), commander="codex", agExecutor="auto",
            pipelineMode="free", codexEngine="cli", codexSandbox="danger-full-access",
            codexApprovalPolicy="never", codexThreadId="thread-fixture",
        )
        self.cli = CodexCliBridge(self.hub, codex_home=self.root)
        self.engine = SwarmEngine(self.hub, self.cli, is_ui_host_fn=lambda: True)
        self.bridge = AppServerBridge.__new__(AppServerBridge)
        self.bridge.hub = self.hub
        self.bridge.codex_cli = self.cli
        self.threads = self.enterContext(patch("threading.Thread"))
        self.enterContext(patch("codex_cli_bridge.resolve_codex_cli_binary", return_value="codex-stub"))
        self.enterContext(patch("swarm_engine.ensure_worktree", side_effect=AssertionError("unexpected Git")))
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("unexpected process")))

    def panel(self, **options):
        args = dict(roomId=self.room, target="codex", prompt="修复问题", sender="panel", wait_ms=0)
        result = dispatch_tool(self.bridge, "collab_assign_task", {**args, **options})
        self.assertTrue(result["ok"], result)
        call = self.threads.call_args.kwargs
        self.assertTrue(call["name"].startswith("codex-cli-"))
        return result["task"]["kind"], call["args"][4], call["args"][5]

    def kickoff(self, **args):
        wait = mcp._await_swarm_command

        def tick(hub, cmd_id, timeout_sec):
            self.engine._scheduler_tick()
            return wait(hub, cmd_id, timeout_sec=0.2)

        with patch.object(mcp, "_await_swarm_command", tick):
            return mcp.handle_tool_call(
                self.hub, "hub_swarm", {"action": "kickoff", **args},
                default_room=self.room, default_member="coordinator", is_coordinator=True,
            )

    def test_free_commander_gets_room_policy_and_scoped_mcp(self):
        kind, cmd, prompt = self.panel()
        self.assertEqual(kind, "orchestrate")
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", cmd)
        self.assertNotIn("read-only", cmd)
        self.assertIn(self.room, prompt)
        args = next(a for a in cmd if a.startswith("mcp_servers.hub_swarm.args="))
        self.assertIn(self.room, json.loads(args.split("=", 1)[1]))
        self.assertIn("--coordinator", args)

    def test_fresh_cli_respects_explicit_sandbox_and_approval(self):
        self.hub.update_room(self.room, codexSandbox="read-only", codexApprovalPolicy="on-request")
        kind, cmd, _ = self.panel()
        self.assertEqual(kind, "orchestrate")
        self.assertEqual(cmd[cmd.index("-s") + 1], "read-only")
        self.assertIn('approval_policy="on-request"', cmd)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", cmd)

    def test_resume_preserves_workspace_policy(self):
        self.hub.update_room(self.room, codexCliSessionId="previous", codexSandbox="workspace-write",
                             codexApprovalPolicy="untrusted")
        _, cmd, _ = self.panel()
        self.assertIn("resume", cmd)
        self.assertIn('sandbox_mode="workspace-write"', cmd)
        self.assertIn('approval_policy="untrusted"', cmd)

    def test_resume_uses_config_only_for_unset_room_permissions(self):
        (self.root / "config.toml").write_text(
            'sandbox_mode="workspace-write"\napproval_policy="on-request"\n', encoding="utf-8",
        )
        for sandbox in ("", "read-only"):
            with self.subTest(sandbox=sandbox):
                self.bridge.codex_cli = CodexCliBridge(self.hub, codex_home=self.root)
                self.hub.update_room(self.room, codexCliSessionId="previous", codexSandbox=sandbox, codexApprovalPolicy="")
                _, cmd, _ = self.panel()
                self.assertIn('sandbox_mode="' + (sandbox or "workspace-write") + '"', cmd)
                self.assertIn('approval_policy="on-request"', cmd)
                self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", cmd)

    def test_plans_reviews_fixed_workflows_and_delegation_stay_readonly(self):
        for room, args in [
            ({}, {"kind": "plan"}), ({}, {"kind": "review"}), ({}, {"sender": "antigravity"}),
            ({"pipelineMode": "auto_relay_ag"}, {}), ({"pipelineMode": "plan_then_ag"}, {}),
            ({"agExecutor": "antigravity"}, {}),
        ]:
            with self.subTest(room=room, args=args):
                self.bridge.codex_cli = CodexCliBridge(self.hub, codex_home=self.root)
                self.hub.update_room(self.room, **({"pipelineMode": "free", "agExecutor": "auto"} | room))
                kind, cmd, prompt = self.panel(**args)
                self.assertIn(kind, ("plan", "review"))
                self.assertEqual(cmd[cmd.index("-s") + 1], "read-only")
                self.assertIn('approval_policy="never"', cmd)
                self.assertIn("只读", prompt)
                self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", cmd)

    def test_app_server_direct_and_collab_routes(self):
        b = self.bridge
        self.hub.update_room(self.room, codexEngine="app_server", codexSandbox="workspace-write",
                             codexApprovalPolicy="on-request")
        b.ensure_room_codex_thread = lambda rid, cwd: (self.hub.get_room(rid), "thread-fixture")
        b.current_seq = lambda: 0
        b.note_thread_activity = Mock()
        b.ensure_started = lambda: 7
        b.request = Mock(return_value={"turn": {"id": "turn-fixture"}})
        for name in ("codex_send_turn", "collab_assign_task"):
            for kind in (None, "plan", "review"):
                with self.subTest(name=name, kind=kind):
                    args = dict(sender="panel", roomId=self.room, threadId="thread-fixture", target="codex",
                                prompt="test", text="test", wait_ms=0, kind=kind)
                    dispatch_tool(b, name, args)
                    params = b.request.call_args.args[1]
                    self.assertEqual(params["sandboxPolicy"]["type"], "readOnly" if kind else "workspaceWrite")
                    self.assertEqual(params["approvalPolicy"], "never" if kind else "on-request")
                    self.assertIn("只读权限" if kind else self.room, params["input"][0]["text"])

    def test_meeting_queue_launches_once_and_keeps_ticking(self):
        result = self.kickoff(brief="核对接口", title="短会")
        self.assertEqual(result["phase"], "meeting")
        self.assertEqual(self.hub.get_room(self.room)["swarmTitle"], "短会")
        self.assertEqual(result["added"][0]["permMode"], "readonly_plan")
        for _ in range(20):
            self.engine._scheduler_tick()
        launches = [c for c in self.threads.call_args_list if c.kwargs["name"].endswith("-planner")]
        self.assertEqual(len(launches), 1)
        with closing(sqlite3.connect(self.hub.db_path)) as db:
            self.assertEqual(db.execute("SELECT action,error FROM swarm_commands WHERE status!='done'").fetchall(), [])
        live = self.engine._procs
        self.assertIn((self.room, "planner"), live)
        self.assertIn((self.room, "narrator"), live)
        for handle in live.values():
            handle.started_mono -= 301
        with patch.object(self.engine, "_interrupt_member") as interrupt:
            self.engine._reconcile_stuck_members()
            interrupt.assert_called_once_with(self.room, "narrator")

    def test_direct_dispatch_preserves_slices_and_verifier(self):
        self.hub.set_room_swarm_blueprint(self.room, {
            "implementer": {"vendor": "codex", "workspace": "inherit"},
            "helpers": {"autoNarrator": False, "autoMonitor": False},
        })
        result = self.kickoff(goal="实现", tasks=["A", "B"])
        self.assertEqual(result["phase"], "dispatched")
        self.assertEqual([x["name"] for x in result["added"]], ["impl-1", "impl-2", "verifier"])
        self.assertEqual(result["added"][-1]["permMode"], "readonly_plan")
        self.assertEqual(self.cli.running_keys(), {(self.room, "impl-1"), (self.room, "impl-2")})
        self.assertEqual(self.hub.get_swarm_member(self.room, "verifier")["state"], "working")

    def test_planner_is_readonly_even_with_worker_role(self):
        self.hub.set_room_swarm_blueprint(self.room, {
            "planner": {"vendor": "codex", "workspace": "inherit"},
            "helpers": {"autoNarrator": False, "autoMonitor": False},
        })
        with patch.object(self.cli, "send_prompt", return_value={"ok": True}) as send:
            self.kickoff(goal="对齐")
            self.assertEqual(send.call_args.kwargs["sandbox"], "read-only")
            self.assertEqual(send.call_args.kwargs["kind"], "review")
        args = build_agy_worker_command("stub", "stub", role="worker", perm_mode="readonly_plan")
        self.assertNotIn("--dangerously-skip-permissions", args)

    def test_busy_commander_resumes_same_cli_after_meeting(self):
        self.hub.update_room(self.room, codexCliSessionId="commander-session")
        self.kickoff(goal="短会")
        self.engine.post_message(room_id=self.room, author="planner", text="@coordinator [done] 对齐完成")
        wake, = self.hub.pop_next_wake_events()
        self.bridge._dispatch_wake_event(wake)
        item, = self.hub.pop_queued_codex_handoffs()
        self.assertEqual(item["task"]["kind"], "orchestrate")
        with patch.object(self.cli, "send_prompt", return_value={"ok": False, "busy": True}):
            self.bridge._dispatch_handoff_item(item)
        retry, = self.hub.pop_queued_codex_handoffs()
        self.assertEqual(item["task"]["id"], retry["task"]["id"])
        self.bridge._dispatch_handoff_item(retry)
        cmd = self.threads.call_args.kwargs["args"][4]
        self.assertEqual(cmd[-2], "commander-session")
        self.assertNotIn("read-only", cmd)
        self.assertEqual(self.hub.pop_queued_codex_handoffs(), [])
        self.assertEqual(self.hub.get_room(self.room)["relayHopCount"], 1)
        self.assertEqual(self.hub.get_task(item["task"]["id"])["status"], "in_progress")

    def test_queued_meeting_reply_cannot_resume_a_superseded_commander(self):
        self.kickoff(goal="短会")
        for change in ("new_round", "handoff", "manual", "done"):
            with self.subTest(change=change):
                self.hub.update_room(self.room, commander="codex", agOrchestrateMode="auto_orchestrate", swarmDone=False)
                self.engine.post_message(room_id=self.room, author="planner", text="@coordinator [done] 对齐完成")
                wake, = self.hub.pop_next_wake_events()
                self.bridge._dispatch_wake_event(wake)
                item, = self.hub.pop_queued_codex_handoffs()
                if change == "new_round":
                    self.hub.begin_relay_round(self.room)
                elif change == "handoff":
                    self.hub.update_room(self.room, commander="antigravity")
                elif change == "manual":
                    self.hub.update_room(self.room, agOrchestrateMode="confirm_before_dispatch")
                else:
                    self.hub.update_room(self.room, swarmDone=True)
                with patch.object(self.cli, "send_prompt") as send:
                    self.bridge._dispatch_handoff_item(item)
                    send.assert_not_called()
                self.assertEqual(self.hub.get_task(item["task"]["id"])["status"], "cancelled")

    def test_force_direct_skips_meeting(self):
        self.hub.set_room_swarm_blueprint(self.room, {
            "implementer": {"vendor": "codex", "count": 1, "workspace": "inherit"},
            "helpers": {"autoNarrator": False, "autoMonitor": False},
        })
        result = self.kickoff(goal="实施", forceDirect=True)
        self.assertEqual(result["phase"], "dispatched")
        self.assertIsNone(self.hub.get_swarm_member(self.room, "planner"))
        self.assertEqual(self.cli.running_keys(), {(self.room, "impl")})

    def test_hub_approval_protocol_owner_and_generation(self):
        b = self.bridge
        b._lock, b._event_cond = threading.RLock(), threading.Condition()
        b._write_json = Mock()
        for action in ("accept", "decline", "cancel"):
            b._pending_server_requests = {"0": dict(
                requestId=0, connGen=7, method="mcpServer/elicitation/request", roomId=self.room,
                threadId="tid", params={"serverName": "hub_swarm", "mode": "form",
                    "_meta": {"codex_approval_kind": "mcp_tool_call"}, "requestedSchema": {"properties": {}}},
            )}
            args = dict(requestId=0, connGen=7, roomId=self.room, threadId="tid", decision=action)
            for bad in ({"roomId": "wrong"}, {"connGen": 6}, {"decision": "acceptForSession"}):
                with self.assertRaises(ValueError):
                    dispatch_tool(b, "codex_respond_approval", args | bad)
            dispatch_tool(b, "codex_respond_approval", args)
            b._write_json.assert_called_with({"id": 0, "result": {
                "action": action, "content": {} if action == "accept" else None}}, 7)
            self.assertFalse(b._pending_server_requests)
        self.assertEqual(b._write_json.call_count, 3)
