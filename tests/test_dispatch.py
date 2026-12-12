"""Isolated dispatch tests. Vendor, UI and restart entry points are stubbed."""
import io
import itertools
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from codex_cli_bridge import CodexCliBridge, _CliRun
from dot_bridge import DotBridgeManager
from gemini_web_bridge import GeminiWebBridgeManager
from hub_store import HubStore, plan_handoff_status
from hub_swarm_mcp import handle_tool_call
from server import AppServerBridge, dispatch_tool, _team_roles, _create_dispatch_gate
from token_telemetry import TokenTelemetryCollector


class DispatchTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp)
        self.img = str(self.root / "test.png")
        Path(self.img).write_bytes(b"fixture")
        self.hub = HubStore(self.root / "scratch.sqlite3")
        self.rid = "fixture"
        self.hub.get_or_create_room(self.rid)
        self.hub.update_room(self.rid, cwd=tmp, commander="antigravity", agExecutor="codex",
                             pipelineMode="free", agOrchestrateMode="auto_orchestrate",
                             claudeEngine="cli", codexEngine="cli")
        self.b = b = AppServerBridge.__new__(AppServerBridge)
        b.hub = self.hub
        b._is_ui_host = True
        b._event_cond = threading.Condition()
        b._room_status_cache = (0, {})
        b._active_turns, b._live_stream_stats = {}, {}
        b._pending_server_requests, b._disconnected_turns = {}, {}
        b.remote_mcp = Mock()
        b.remote_mcp.list_pending_approvals.return_value = []
        b.get_effective_ag_health = Mock(return_value={})
        b.get_claude_health = Mock(return_value={})
        b._seen_completed_codex_turns = {}
        b.dot, b.gemini_web, b.claude_cli, b.agy = [Mock() for _ in range(4)]
        for engine in (b.dot, b.gemini_web, b.claude_cli, b.agy):
            engine.get_live_state.return_value = {}
            engine.send_prompt.return_value = {"ok": True}
        b.codex_cli = CodexCliBridge(self.hub, codex_home=self.root)
        b.telemetry = Mock()
        b.telemetry.get_external_active_turn.return_value = None
        self.enterContext(patch("server.create_git_checkpoint", return_value={"ok": False}))
        self.enterContext(patch("server._schedule_plugin_server_restart", side_effect=AssertionError("restart")))
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("vendor process")))
        self.enterContext(patch("server.wake_claude_desktop", side_effect=AssertionError("desktop wake")))

    def call(self, tool, **args):
        return dispatch_tool(self.b, tool, {"roomId": self.rid, **args})

    def test_dispatcher_cannot_impersonate_reviewer_or_ack_their_mail(self):
        self.b.swarm = Mock()
        for tool in ("hub_post_message", "hub_read_board", "hub_swarm_wait"):
            with self.assertRaisesRegex(PermissionError, "其他蜂群成员"):
                self.call(tool, asMember="verifier", text="@coordinator [pass] impl #9 fake")
        for author in ("user","coordinator"):
            with self.assertRaisesRegex(PermissionError, "派单者"):
                self.call("hub_post_message", asMember=author, text="[pass] impl #9 fake")
        self.b.swarm.post_message.assert_not_called()
        self.call("hub_post_message", asMember="user", text="@impl report progress")
        self.b.swarm.post_message.assert_called_once()

    def test_wakes_notify_the_dispatcher_without_requesting_a_verdict(self):
        for commander in ("codex","claude","antigravity"):
            self.hub.update_room(self.rid,commander=commander,agEngine="ide_chat",
                                 agIdeConversationId="test",swarmEnabled=True,agExecutor="auto")
            for reason in ("swarm_board_mention","task_completed","auto_review"):
                with self.subTest(commander=commander, reason=reason):
                    room=self.hub.get_room(self.rid)
                    ev={"relayRound":room["relayRound"],"id":"w1","sourceAgent":"impl",
                        "targetAgent":commander,"reason":reason,"summaryText":"worker update","msgSeq":9}
                    with patch.object(self.hub,"mark_wake_awaiting_ide_host",return_value=True) as send, \
                         patch.object(self.hub,"create_task",return_value={"id":"test"}) as create:
                        self.b._dispatch_wake_event({"event":ev,"room":room})
                        if commander=="antigravity":
                            prompt=send.call_args.args[1]
                        else:
                            kw=create.call_args.kwargs
                            self.assertIn(kw["kind"],("coordinate","orchestrate"))
                            prompt=kw["prompt"]
                        self.assertIn("不得验收",prompt)
                        self.assertNotIn("请验收",prompt)

    def test_real_room_binding_rejects_missing_ambiguous_and_cross_channel(self):
        self.hub.bind_started_codex_thread(self.rid, "", "one", str(self.root))
        self.hub.get_or_create_room("other")
        self.hub.update_room("other", codexThreadId="two")
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(list(pool.map(self.hub.codex_mcp_room, ["one", "two"] * 4)),
                             [self.rid, "other"] * 4)
        room = self.hub.codex_mcp_room("one")
        res = handle_tool_call(self.hub, "hub_swarm", {"action": "status"},
                               default_room=room, default_member="coordinator", is_coordinator=True)
        self.assertEqual(res["roomId"], self.rid)
        with self.assertRaises(PermissionError):
            handle_tool_call(self.hub, "hub_post_message", {"roomId": "other", "text": "test"},
                             default_room=room, default_member="coordinator")
        self.hub.update_room("other", codexThreadId="one")
        for tid in ("", "missing", "one"):
            with self.assertRaises(PermissionError):
                self.hub.codex_mcp_room(tid)
        self.hub.record_codex_turn_room("one", "turn", "other")
        self.assertEqual(self.hub.codex_mcp_room("one", "turn"), "other")
        self.hub.update_room("other", codexThreadId="two")
        with self.assertRaises(PermissionError):
            self.hub.codex_mcp_room("one", "turn")

    def test_restart_guard_and_cli_start_time_ignore_stale_cache(self):
        b = self.b
        state = b.codex_cli._get_state(self.rid)
        state.run = _CliRun("cx", "codex", 1234)
        for engine in (b.agy, b.claude_cli, b.dot, b.gemini_web):
            engine.get_live_state.side_effect = lambda rid: ({"running": True, "activeStartedAtMs": 2345}
                                                            if rid == self.rid else {})
        b._room_status_cache = (time.monotonic(), {self.rid: {"running": False}})
        res = self.call("collab_set_pipeline", action="restart_plugin_server")
        self.assertTrue(res["blocked"])
        self.assertEqual(res["activeCount"], 5)
        for _ in range(2):
            st = b.get_rooms_live_status(force=True)[self.rid]
            self.assertEqual(st["activeStartedAtMs"], 1234)
            self.assertEqual(set(st["runningAgents"]), {"codex", "antigravity", "gemini", "dot", "claude"})
        for engine in (b.agy, b.claude_cli, b.dot, b.gemini_web):
            engine.get_live_state.side_effect = None
        self.assertEqual(self.call("collab_set_pipeline", action="restart_plugin_server")["activeCount"], 1)
        state.run = None
        self.assertFalse(b.get_rooms_live_status(force=True)[self.rid]["running"])

    def test_cloud_confirm_is_atomic_and_preserves_target(self):
        self.hub.update_room(self.rid, agOrchestrateMode="confirm_before_dispatch")
        for target, runner in [("dot", self.b.dot), ("gemini", self.b.gemini_web)]:
            with self.subTest(target=target):
                gate = self.call("director_dispatch_task", target=target, prompt="p", contextFiles=[self.img])
                self.assertEqual(gate["status"], "awaiting_user_approval")
                tid = gate["taskId"]
                runner.send_prompt.assert_not_called()
                self.assertFalse(self.call("collab_approve_dispatch", taskId=tid, roomId="other")["ok"])
                with ThreadPoolExecutor(2) as pool:
                    replies = list(pool.map(lambda _: self.call("collab_approve_dispatch", taskId=tid, extraNote="n"), range(2)))
                self.assertTrue(all(r["ok"] for r in replies))
                runner.send_prompt.assert_called_once()
                self.assertIn("n", runner.send_prompt.call_args.kwargs["prompt"])
                if target == "gemini":
                    self.assertEqual(runner.send_prompt.call_args.kwargs["attachments"], [self.img])
                self.assertEqual(self.hub.get_task(tid)["handoffStatus"], "dispatched_to_" + target)
                self.hub.complete_task(tid, "done")
                self.assertEqual(self.hub.get_task(tid)["status"], "completed")

    def test_cloud_send_failures_leave_no_running_tasks(self):
        for target, runner in [("dot", self.b.dot), ("gemini", self.b.gemini_web)]:
            for route in ("manual", "director", "wake", "approve"):
                with self.subTest(target=target, route=route):
                    runner.send_prompt.side_effect = OSError("offline") if route == "manual" else None
                    runner.send_prompt.return_value = {"ok": False, "error": "disabled"}
                    self.hub.update_room(self.rid, agOrchestrateMode=(
                        "confirm_before_dispatch" if route == "approve" else "auto_orchestrate"))
                    if route == "manual":
                        with patch("server.threading.Thread"):
                            res = self.call("collab_assign_task", sender="panel", target=target, prompt="manual")
                        self.assertEqual(res["task"]["status"], "failed")
                    elif route == "wake":
                        self.hub.enqueue_wake_event(self.rid, "antigravity", target, reason="explicit_mention",
                                                    summary_text="wake", dedup_key="key" + target)
                        self.b._dispatch_wake_event(self.hub.pop_next_wake_events()[0])
                    else:
                        res = self.call("director_dispatch_task", target=target, prompt="test")
                        if route == "approve":
                            res = self.call("collab_approve_dispatch", taskId=res["taskId"])
                        self.assertFalse(res["ok"])
                    self.assertTrue(all(t["status"] == "failed" for t in self.hub.list_recent_tasks(self.rid)))
        self.assertEqual(len(self.hub.list_recent_tasks(self.rid)), 8)

    def test_failed_gemini_thread_start_clears_activity(self):
        gem = GeminiWebBridgeManager.__new__(GeminiWebBridgeManager)
        gem._active, gem._lock, gem.hub = {}, threading.RLock(), self.hub
        gem.get_effective_config = Mock(return_value={"enabled": True, "cdpPort": 0})
        gem._find_gemini_target = Mock(return_value={"webSocketDebuggerUrl": "stub"})
        self.b.gemini_web = gem
        with patch("threading.Thread.start", side_effect=RuntimeError("launch failed")):
            res = self.call("director_dispatch_task", target="gemini", prompt="p")
        self.assertFalse(res["ok"])
        self.assertFalse(gem.get_live_state(self.rid)["running"])
        self.assertEqual(self.hub.get_task(res["taskId"])["status"], "failed")

    def test_confirm_claude_and_ag_each_launch_only_once(self):
        self.hub.update_room(self.rid, agEngine="agy_cli")
        for target, runner in [("claude", self.b.claude_cli), ("antigravity", self.b.agy)]:
            gate = _create_dispatch_gate(self.b, self.hub.get_room(self.rid), target, "review", "check", [])
            for _ in range(2):
                self.assertTrue(self.call("collab_approve_dispatch", taskId=gate["taskId"])["ok"])
            runner.send_prompt.assert_called_once()
        self.hub.update_room(self.rid, agEngine="ide_chat", agIdeConversationId="ide-test")
        gate = _create_dispatch_gate(self.b, self.hub.get_room(self.rid), "antigravity", "review", "check", [])
        tid = gate["taskId"]
        res = self.call("collab_approve_dispatch", taskId=tid)
        self.assertEqual(res["task"]["status"], "awaiting_ide_host")
        wake, = self.hub.list_pending_ide_wakes(self.rid)
        claim = self.hub.ack_ide_wake(wake["id"], self.rid, "ide-test")
        self.hub.ack_ide_wake(wake["id"], self.rid, "ide-test", "dispatched", claim_token=claim["claimToken"])
        self.assertEqual(self.hub.get_task(tid)["status"], "dispatched")
        self.b.agy.send_prompt.assert_called_once()

    def test_cli_and_app_server_context_and_engine_for_all_entrypoints(self):
        b = self.b
        b.note_thread_activity, b.current_seq = Mock(), Mock(return_value=0)
        b.ensure_room_codex_thread = Mock(return_value=(self.hub.get_room(self.rid), "t"))
        b.start_codex_turn = Mock(return_value={"turn": {"id": "turn"}})
        b.codex_cli.send_prompt = Mock(return_value={"ok": True})
        for engine, route in itertools.product(("cli", "app_server"), ("manual", "director", "approve", "wake", "direct")):
            with self.subTest(engine=engine, route=route):
                self.hub.update_room(self.rid, codexEngine=engine, codexThreadId="t", agOrchestrateMode=(
                    "confirm_before_dispatch" if route == "approve" else "auto_orchestrate"))
                b.start_codex_turn.reset_mock()
                b.codex_cli.send_prompt.reset_mock()
                if route in ("manual", "direct"):
                    with patch("threading.Thread"):
                        name = "collab_assign_task" if route == "manual" else "codex_send_turn"
                        self.call(name, target="codex", threadId="t", sender="panel", prompt="p", text="p",
                                  images=[self.img], wait_ms=0)
                else:
                    if route == "wake":
                        origin = self.hub.create_task(self.rid, "antigravity", "plan", "panel", "p", [self.img])
                        self.hub.enqueue_wake_event(self.rid, "antigravity", "codex", reason="explicit_mention",
                                                    summary_text="wake", task_id=origin["id"], dedup_key=engine)
                        b._dispatch_wake_event(self.hub.pop_next_wake_events()[0])
                    else:
                        res = self.call("director_dispatch_task", target="codex", prompt="p", contextFiles=[self.img])
                        if route == "approve":
                            for _ in range(2):
                                self.assertTrue(self.call("collab_approve_dispatch", taskId=res["taskId"])["ok"])
                    item, = self.hub.pop_queued_codex_handoffs()
                    b._dispatch_handoff_item(item)
                if engine == "cli":
                    b.start_codex_turn.assert_not_called()
                    b.codex_cli.send_prompt.assert_called_once()
                    self.assertEqual(b.codex_cli.send_prompt.call_args.kwargs["images"], [self.img])
                else:
                    b.codex_cli.send_prompt.assert_not_called()
                    b.start_codex_turn.assert_called_once()
                    self.assertEqual(b.start_codex_turn.call_args.args[0]["input"][1], {"type": "localImage", "path": self.img})

    def claude_plan(self):
        task = self.hub.create_task(self.rid, "claude", "plan", "panel", "request", [self.img])
        claim = self.hub.claim_cli_task(self.rid, task["id"])
        return self.hub.complete_claude_task(task["id"], "plan text", claim_token=claim["claimToken"])

    def test_claude_handoff_preserves_plan_image_and_revalidates_retry(self):
        self.hub.update_room(self.rid, commander="claude", agExecutor="codex", pipelineMode="plan_then_exec")
        plan = self.claude_plan()
        self.assertEqual(plan["handoffStatus"], "awaiting_approval")
        self.assertTrue(self.call("collab_approve_handoff", taskId=plan["id"], extraNote="notes")["ok"])
        item, = self.hub.pop_queued_codex_handoffs()
        send = self.b.codex_cli.send_prompt = Mock(return_value={"ok": False, "busy": True})
        self.b._dispatch_handoff_item(item)
        params = send.call_args.kwargs
        self.assertEqual(params["images"], [self.img])
        self.assertNotEqual(params["task_id"], plan["id"])
        for part in ("request", "plan text", "notes"):
            self.assertIn(part, params["prompt"])
        self.hub.update_room(self.rid, commander="codex", agExecutor="auto", pipelineMode="free")
        retry, = self.hub.pop_queued_codex_handoffs()
        self.b._dispatch_handoff_item(retry)
        send.assert_called_once()
        self.assertEqual(self.hub.get_task(plan["id"])["resultText"], "plan text")
        self.assertEqual(self.hub.get_task(params["task_id"])["status"], "failed")

    def test_role_matrix_and_stale_approvals(self):
        vendors = ("claude", "codex", "antigravity")
        modes = ("free", "plan_then_exec", "auto_relay", "plan_then_ag", "auto_relay_ag")
        for (cmd, executor), mode in itertools.product(itertools.permutations(vendors, 2), modes):
            room = dict(commander=cmd, agExecutor=executor, pipelineMode=mode)
            roles = _team_roles(room)
            self.assertEqual((roles["commander"], roles["executor"]), (cmd, executor))
            if cmd != "antigravity":
                self.assertIn(cmd.capitalize(), roles["roleDirective"])
                self.assertIn(executor.capitalize(), roles["roleDirective"])
            expected = "none"
            if executor == "antigravity":
                expected = {"plan_then_ag": "awaiting_approval_ag", "auto_relay_ag": "dispatched_to_ag"}.get(mode, "none")
            if (cmd, executor) == ("claude", "codex"):
                expected = {"plan_then_exec": "awaiting_approval", "auto_relay": "queued_for_codex"}.get(mode, "none")
            self.assertEqual(plan_handoff_status(room, cmd), expected)
            self.assertEqual(plan_handoff_status(room, executor), "none")
        self.hub.update_room(self.rid, commander="codex", agExecutor="antigravity", pipelineMode="free")
        def finish(turn):
            self.b._on_codex_turn_completed_wakes("t", turn, None, "ok", room_id=self.rid)
        finish("free")
        self.assertEqual(self.hub.list_recent_tasks(self.rid), [])
        self.hub.update_room(self.rid, pipelineMode="plan_then_ag", defaultTarget="claude")
        finish("plan")
        task, = self.hub.list_recent_tasks(self.rid)
        self.assertEqual(task["handoffStatus"], "awaiting_approval_ag")
        self.assertFalse(self.call("collab_approve_handoff", taskId=task["id"], roomId="other")["ok"])
        self.hub.update_room(self.rid, commander="claude")
        self.assertFalse(self.call("collab_approve_handoff", taskId=task["id"])["ok"])
        self.hub.update_room(self.rid, commander="codex")
        self.assertTrue(self.call("collab_approve_handoff", taskId=task["id"])["ok"])
        self.assertFalse(self.call("collab_approve_handoff", taskId=task["id"])["ok"])
        wake, = self.hub.pop_next_wake_events()
        self.assertEqual(wake["event"]["reason"], "codex_command_ag")

    def cli_result(self, events, rc=0):
        cli = self.b.codex_cli
        task = self.hub.create_task(self.rid, "codex", "implement", "antigravity_director", "do it")
        state = cli._get_state(self.rid)
        state.run = _CliRun(task["id"], "codex", 123)
        proc = Mock(stdin=io.StringIO(), stderr=io.StringIO(), stdout=io.StringIO(
            "\n".join(json.dumps(e) for e in events)))
        proc.wait.return_value = rc
        callback = Mock()
        with patch("codex_cli_bridge.subprocess.Popen", return_value=proc):
            cli._run_worker(state, state.run, self.rid, str(self.root), ["stub"], "p",
                            "implement", True, False, callback)
        callback.assert_called_once()
        self.assertFalse(cli.is_running(self.rid))
        return self.hub.get_task(task["id"]), callback.call_args.args[0]

    def test_partial_cli_output_never_turns_failure_into_success(self):
        msg = {"type": "item.completed", "item": {"type": "agent_message", "text": "partial @claude"}}
        for events, rc in [
            ([msg, {"type": "turn.failed", "error": {"message": "failure"}}], 0),
            ([msg, {"type": "turn.completed"}], 2), ([msg], 0),
            ([msg, {"type": "error", "message": "offline"}], 0),
        ]:
            task, cb = self.cli_result(events, rc)
            self.assertFalse(cb["ok"])
            self.assertEqual(task["status"], "failed")
            self.assertIn("partial", task["resultText"])
            self.assertEqual(self.hub.pop_next_wake_events(), [])

    def test_cli_usage_is_counted_once_in_ledger_and_summary(self):
        done = {"type": "turn.completed", "usage": {"input_tokens": 15, "cached_input_tokens": 5, "output_tokens": 10}}
        task, cb = self.cli_result([{"type": "thread.started", "thread_id": "sid"},
                                    {"type": "error", "message": "retry"}, done, done])
        self.assertTrue(cb["ok"])
        self.assertEqual(task["status"], "completed")
        self.assertEqual(self.hub.get_task_token_map(self.rid)[task["id"]]["totalTokens"], 25)
        self.assertEqual(len(self.hub.list_token_ledger(room_id=self.rid)), 1)
        telemetry = TokenTelemetryCollector.__new__(TokenTelemetryCollector)
        telemetry._probe_freshest_disk_codex_quota = Mock(return_value=(-1, None))
        telemetry._scan_ag_ide_brain_jsonl = Mock(return_value=(0, 0, []))
        telemetry._scan_claude_cli_jsonl = Mock(return_value=(0, 0, [], set()))
        telemetry._sample_codex_context = Mock(return_value=None)
        telemetry._sample_codex_session_stats = Mock(return_value=None)
        self.enterContext(patch("claude_cli_guard.refresh_claude_oauth_quota_async"))
        self.enterContext(patch("agy_bridge.get_agy_quota_cached", return_value=None))
        for n in (0, 25):
            telemetry._list_codex_threads = Mock(return_value=[
                dict(id="sid", rollout_path="", model="cx", created_at=time.time(), updated_at=time.time(), tokens_used=n),
            ])
            res = telemetry.get_summary("", self.rid, self.hub)
            self.assertEqual(res["session"]["totalTokens"], 25)
            self.assertEqual(res["todayTokens"], 25)
            self.assertEqual(res["monthTokens"], 25)

    def test_real_cloud_preflight_failures_are_terminal(self):
        dot = self.b.dot = DotBridgeManager.__new__(DotBridgeManager)
        gem = self.b.gemini_web = GeminiWebBridgeManager.__new__(GeminiWebBridgeManager)
        gem.hub = dot.hub = self.hub
        gem._find_gemini_target = Mock(return_value=None)
        dot._http_json = Mock(return_value={})
        for target, runner, cfg in (
            ("dot", dot, {"enabled": False}),
            ("dot", dot, {"enabled": True, "hasApiKey": False, "bridgeTomlPath": "fixture"}),
            ("dot", dot, {"enabled": True, "hasApiKey": True, "channel": "fixture"}),
            ("gemini", gem, {"enabled": False}),
            ("gemini", gem, {"enabled": True, "cdpPort": 0, "headlessMode": False}),
        ):
            runner.get_effective_config = Mock(return_value=cfg)
            res = self.call("director_dispatch_task", target=target, prompt="hello")
            self.assertFalse(res["ok"])
            self.assertEqual(self.hub.get_task(res["taskId"])["status"], "failed")
        dot._http_json.assert_called_once()
        gem._find_gemini_target.assert_called_once()

    def test_commander_mention_requires_current_owner_on_approval(self):
        self.hub.update_room(self.rid, commander="codex", agExecutor="auto",
                             agOrchestrateMode="confirm_before_dispatch")
        self.hub.enqueue_wake_event(self.rid, "codex", "dot", reason="explicit_mention", summary_text="job")
        self.b._dispatch_wake_event(self.hub.pop_next_wake_events()[0])
        gate, = self.hub.list_recent_tasks(self.rid)
        self.assertEqual(gate["status"], "awaiting_approval")
        self.hub.update_room(self.rid, commander="claude")
        self.assertFalse(self.call("collab_approve_dispatch", taskId=gate["id"])["ok"])
        self.b.dot.send_prompt.assert_not_called()

    def test_tier_follows_user_settings_and_rejects_unknown_values(self):
        cmd = self.b.codex_cli.build_exec_command(binary="stub")
        self.assertFalse(any("service_tier=" in part or "fast_mode" in part for part in cmd))
        self.hub.update_room(self.rid, codexServiceTier="flex")
        self.assertEqual(self.hub.get_room(self.rid)["codexServiceTier"], "flex")
        with self.assertRaises(ValueError):
            self.hub.update_room(self.rid, codexServiceTier="bogus")
        with self.assertRaises(ValueError):
            self.b.codex_cli.build_exec_command(binary="stub", service_tier="bogus")
        with self.assertRaises(ValueError):
            self.call("collab_set_pipeline", codexServiceTier="bogus")
