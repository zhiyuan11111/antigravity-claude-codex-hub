"""Cross-boundary regressions for the panel, store, Git and coordinator queue."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from hub_store import HubStore
import server
from swarm_engine import SwarmEngine
from terminal_host import TerminalPool


class Integration(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.h = h = HubStore(self.root / "local.sqlite")
        self.rid = "room1"
        h.get_or_create_room(self.rid, cwd=str(self.root))
        h.update_room(self.rid, commander="codex", codexSandbox="workspace-write", swarmEnabled=True)
        h.set_room_swarm_blueprint(self.rid, {
            "kickoffMode": "direct_spawn",
            "implementer": {"vendor":"codex", "workspace":"inherit"},
            "verifier": {"vendor":"codex", "workspace":"inherit", "enabled": True},
            "helpers": {"autoNarrator": False, "autoMonitor": False},
        })
        self.cli = Mock()
        self.cli.running_keys.return_value = set()
        self.cli.send_prompt.return_value = {"ok":True}
        self.b = SimpleNamespace(hub=h, _swarm_status_cache={},
            swarm=SwarmEngine(h, self.cli, is_ui_host_fn=lambda:True))
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("unexpected process")))

    def sw(self, action, **kw):
        return server.dispatch_tool(self.b, "hub_swarm", {"roomId": self.rid, "action":action, **kw})

    def panel(self, action, **kw):
        return server.dispatch_tool(self.b, "collab_set_pipeline", {"roomId":self.rid, "action":action, **kw})

    def test_compact_poll_only_skips_acknowledged_room_data(self):
        def snapshot(room="a", stamp=1, live="first", approvals=None, posts=None):
            return dict(taskTokenMap={"task":{"totalTokens":14}}, swarm=dict(
                roomId=room, boardHead=5, members=[{"name":"worker","state":"working"}],
                overview={"source":"fallback","view":{"updated_at":stamp,"headline":"same"}},
                pendingApprovals=approvals or [], posts=posts or [], liveItems=[{"text":live}]))
        full = snapshot()
        server._compact_poll(full, {})
        request = dict(afterSeq=6, swarmRevision=full["swarm"]["revision"],
                       liveRevision=full["swarm"]["liveRevision"], taskTokenRevision=full["taskTokenRevision"])
        delta = snapshot(stamp=9)
        server._compact_poll(delta, request)
        self.assertEqual(delta, {})
        delta = snapshot(live="second")
        server._compact_poll(delta, request)
        self.assertEqual(delta["swarmStream"]["liveItems"], [{"text":"second"}])
        for new in [snapshot(room="b"), snapshot(approvals=[{"id":123}]), snapshot(posts=[{"seq":5}])]:
            server._compact_poll(new, request)
            self.assertIn("swarm", new)
        # A new client, a reset, or an approval disappearing must never get a stale card.
        for req in [dict(afterSeq=6), dict(request, afterSeq=0), dict(request, swarmRevision="old")]:
            new = snapshot()
            server._compact_poll(new, req)
            self.assertIn("members",new["swarm"])
        new = snapshot()
        new["taskTokenMap"]["task"]["totalTokens"] += 1
        server._compact_poll(new,request)
        self.assertEqual(new["taskTokenMap"]["task"]["totalTokens"], 15)

    def test_request_scoped_poll_reads_are_fresh_and_thread_local(self):
        h = self.h
        import sqlite3
        def other():
            with h.poll_reads(), h._reading() as reader:
                return id(reader)
        with patch.object(h, "_connect", wraps=h._connect) as connect:
            with h.poll_reads(), h._reading() as reader:
                h.list_rooms()
                h.get_rooms_summary_meta()
                h.read_messages(self.rid)
                h.list_recent_tasks(self.rid, compact=True)
                h.pending_swarm_approvals(self.rid)
                h.get_ui_prefs()
                h.list_pending_ide_wakes()
                self.assertEqual(connect.call_count, 1)
                with self.assertRaises(sqlite3.OperationalError):
                    reader.execute("UPDATE rooms SET name='unexpected'")
                with ThreadPoolExecutor(max_workers=1) as pool:
                    self.assertNotEqual(id(reader), pool.submit(other).result())
                h.update_room(self.rid, swarmMaxWorkers=23)
                self.assertEqual(h.get_room(self.rid)["swarmMaxWorkers"],23)
            with self.assertRaises(sqlite3.ProgrammingError):
                reader.execute("SELECT 1")
        with self.assertRaisesRegex(RuntimeError,"intentional"), h.poll_reads():
            raise RuntimeError("intentional")
        self.assertIsNone(getattr(h._poll, "reader", None))

    def test_background_room_indicators_do_not_include_member_briefs(self):
        self.h.ensure_default_swarm_state(self.rid)
        with closing(self.h._connect()) as db:
            db.execute("""UPDATE swarm_members SET role='worker',state='working', active_started_ms=1234,
                       brief='a long task description' WHERE room_id=?""", (self.rid,))
        sig, = self.h.get_rooms_summary_meta()[self.rid]["swarmSignals"]
        self.assertNotIn("brief", sig)
        self.assertEqual((sig["state"],sig["activeStartedMs"]),("working",1234))
        with closing(self.h._connect()) as db:
            db.execute("UPDATE swarm_members SET state='waiting' WHERE room_id=?", (self.rid,))
        self.assertEqual(self.h.get_rooms_summary_meta()[self.rid]["swarmSignals"], [])

    def test_no_work_scheduler_connections_do_not_scale_with_rooms(self):
        h = self.h
        for idx in range(6):
            rid = "idle" + str(idx)
            h.get_or_create_room(rid, cwd=str(self.root))
            h.update_room(rid, swarmEnabled=True)
            h.ensure_default_swarm_state(rid)
        with patch.object(h, "_connect", wraps=h._connect) as connect:
            self.b.swarm._scheduler_tick()
            # One scoped reader and one independent orphan reconciliation transaction.
            self.assertLessEqual(connect.call_count, 2)
        self.assertFalse(self.cli.send_prompt.called)

    def test_policy_change_preserves_pending_card_and_only_affects_new_requests(self):
        self.h.update_room(self.rid, agOrchestrateMode="confirm_before_dispatch", swarmMaxWorkers=32)
        old_id = self.sw("kickoff",goal="existing",n=1)["approvalId"]
        other = self.h.get_or_create_room("other")["dispatchPolicy"]
        with self.assertRaises(PermissionError):
            self.panel("update", dispatchPolicy="auto")
        result = self.panel("update", dispatchPolicy="auto", uiIntent=server._UI_INTENT)
        self.assertEqual(result["room"]["dispatchPolicy"], "auto")
        self.assertEqual(result["room"]["swarmMaxWorkers"], 32)
        self.assertEqual(self.h.get_room("other")["dispatchPolicy"], other)
        self.assertEqual(result["keptPending"], 1)
        self.assertFalse(self.cli.send_prompt.called)
        old, = self.h.pending_swarm_approvals(self.rid)
        self.assertEqual(old["id"], old_id)
        self.assertEqual(self.sw("kickoff",goal="existing",n=1)["approvalId"], old_id)
        self.assertFalse(self.cli.send_prompt.called)
        for action in ("kickoff", "retry", "add"):
            self.assertIsNone(self.h.request_swarm_approval(self.rid, action, {"goal":"new"}))
        self.assertEqual(self.h.take_swarm_approval(self.rid, old_id, approve=True)["goal"], "existing")
        for policy in ("step", "critical"):
            room = self.panel("update", dispatchPolicy=policy, uiIntent=server._UI_INTENT)["room"]
            self.assertEqual(room["dispatchPolicy"], policy)
            self.assertEqual(room["agOrchestrateMode"], "confirm_before_dispatch")

    def test_confirmation_bound_once_to_original_payload_and_panel(self):
        self.h.update_room(self.rid,agOrchestrateMode="confirm_before_dispatch")
        result = self.sw("kickoff",goal="build",tasks=["alpha","beta"],acceptanceCriteria="run tests")
        self.assertEqual(result["phase"],"awaiting_approval")
        key = result["approvalId"]
        self.assertEqual(self.cli.send_prompt.call_count,0)
        entry, = self.sw("status")["pendingApprovals"]
        self.assertEqual(entry["reviewers"],["verifier"])
        self.assertEqual(entry["tasks"],["alpha","beta"])
        self.assertEqual(entry["cwd"],str(self.root))
        with self.assertRaises(PermissionError):
            self.sw("approve",approvalId=key)
        with self.assertRaises(ValueError):
            self.h.take_swarm_approval("default",key,approve=True)
        def approve(_):
            try:
                return self.sw("approve",uiIntent=server._UI_INTENT,approvalId=key,goal="changed",n=55)["ok"]
            except ValueError:
                return False
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(approve,range(2))),1)
        self.assertEqual(self.cli.send_prompt.call_count,3)
        self.assertNotIn("changed", self.h.get_swarm_member(self.rid,"impl-1")["brief"])
        self.assertEqual(self.h.pending_swarm_approvals(self.rid),[])

    def test_switch_reject_and_stale_configuration(self):
        self.h.update_room(self.rid, agOrchestrateMode="confirm_before_dispatch")
        result = self.sw("add",name="audit",role="verifier",brief="review")
        entry, = self.h.pending_swarm_approvals(self.rid)
        self.assertEqual(entry["permMode"],"readonly_plan")
        self.sw("reject",approvalId=result["approvalId"],uiIntent=server._UI_INTENT)
        k = self.sw("add",name="audit",brief="review")["approvalId"]
        self.h.update_room(self.rid,codexSandbox="read-only")
        with self.assertRaises(ValueError):
            self.sw("approve",approvalId=k,uiIntent=server._UI_INTENT)
        k = self.sw("add",name="audit",brief="review")["approvalId"]
        self.h.update_room(self.rid,commander="claude")
        self.h.update_room(self.rid,commander="codex")
        self.assertEqual(self.h.pending_swarm_approvals(self.rid),[])
        with self.assertRaises(ValueError):
            self.sw("approve",approvalId=k,uiIntent=server._UI_INTENT)
        self.cli.send_prompt.assert_not_called()

    def test_rollback_cancels_hidden_orders_and_sessions_not_normal_turns(self):
        rid = self.rid
        self.h.update_room(rid, codexThreadId="thread-old", agIdeConversationId="ide-old",
                           agConversationId="ag-old", claudeCliSessionId="cl-old", codexCliSessionId="cx-old")
        self.h.begin_relay_round(rid)
        self.assertEqual(self.h.get_room(rid)["codexThreadId"],"thread-old")
        self.h.upsert_swarm_member(rid,"alpha",role="worker",vendor="codex",session_ref="session-old")
        seq = self.h.add_message(rid,"panel","user","user","","baseline")["seq"]
        task = self.h.create_task(rid,"claude","implement","panel","discard")
        self.h.add_swarm_post(rid,"user","@alpha DIRTY_INSTRUCTION",mentions=["alpha"])
        self.assertIn("alpha",self.h.pending_swarm_workers(rid))
        with patch("server.get_git_status_and_summary",return_value={}):
            result = self.panel("checkpoint_rollback",toSeq=seq)
        self.assertTrue(result["ok"],result)
        self.assertEqual(self.h.get_task(task["id"])["status"],"cancelled")
        self.assertFalse(self.h.pending_swarm_workers(rid))
        self.assertFalse(self.h.get_swarm_member(rid,"alpha")["sessionRef"])
        self.assertNotIn("DIRTY_INSTRUCTION",str(self.h.read_swarm_board(rid)))
        room = self.h.get_room(rid)
        self.assertTrue(room["rewindAtMs"])
        for key in ("agIdeConversationId","codexThreadId","agConversationId","claudeCliSessionId","codexCliSessionId"):
            self.assertEqual(room[key],"")
        self.b.swarm._scheduler_tick()
        self.cli.send_prompt.assert_not_called()

    def test_busy_and_maintenance_block_new_dispatch_and_delete(self):
        rid = self.rid
        self.h.upsert_swarm_member(rid,"a",role="worker",state="working")
        self.assertFalse(self.panel("delete_room")["ok"])
        self.assertFalse(self.panel("checkpoint_rollback",toSeq=0)["ok"])
        self.assertIsNotNone(self.h.get_room(rid))
        self.h.update_swarm_member(rid,"a",state="waiting")
        with self.h.room_maintenance(rid):
            with self.assertRaises(ValueError):
                self.h.create_task(rid,"claude","implement","panel","test")
            with self.assertRaises(ValueError):
                self.sw("add",name="b",brief="new")
            self.assertFalse(self.h.start_swarm_member_turn(rid,"a",100,0))
        self.h.add_swarm_post(rid,"user","@a stale",mentions=["a"])
        self.h.delete_room(rid)
        with closing(self.h._connect()) as db:
            for table in ("swarm_members","swarm_board_posts","swarm_channels","swarm_commands",
                          "swarm_reviews","swarm_plans","swarm_approvals","swarm_pending_wakes"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table} WHERE room_id=?", (rid,)).fetchone()[0],0)

    def test_task_receipt_identity_deduplicates_not_equal_amounts(self):
        for turn in ("r1","r2","r2"):
            self.h.record_token_ledger(self.rid,turn,"codex","m",15,10,300,session_id="cx",turn_id=turn)
        self.assertEqual([t["totalTokens"] for t in self.h.get_task_token_map(self.rid).values()],[25,25])
        for _ in range(2):
            self.h.record_token_ledger(self.rid,"cl","claude","m",15,10,300,session_id="s",source_ids=["u1"])
        self.assertEqual(self.h.get_task_token_map(self.rid)["cl"]["totalTokens"],25)

    def test_helper_switches_survive_count_only_save_and_autospawn(self):
        for reset in (True, False):
            self.h.set_room_swarm_blueprint(self.rid,{"helpers":{"autoNarrator":True,"autoMonitor":True}},
                                             reset_to_global=reset)
            self.h.update_room(self.rid,swarmAutoMonitor=False,swarmAutoNarrator=False)
            bp = self.h.set_room_swarm_blueprint(self.rid,{"implementer":{"count":3}})["effective"]
            for flag in ("autoNarrator","autoMonitor"):
                self.assertFalse(bp["helpers"][flag])
        self.assertEqual(self.sw("add",name="dog",vendor="codex",workspace="inherit",brief="check")["autoAttachedHelpers"],[])

    def test_native_route_prepares_only_and_binds_ide(self):
        self.h.update_room(self.rid,agEngine="ide_chat",agIdeConversationId="fixture")
        args = {"goal":"demo 'workspace'", "tasks":["part-1","part-2"],"uiIntent":server._UI_INTENT}
        result = self.sw("native_swarm",**args)
        self.assertTrue(result["idePrompt"].startswith("/swarm "))
        self.assertEqual(result["ideConversationId"],"fixture")
        self.h.update_room(self.rid, agEngine="agy_cli")
        self.assertTrue(self.sw("native_swarm", **args)["deliverViaIdeHost"])
        with patch("server.shutil.which",return_value="stub"):
            cmd = server.dispatch_tool(self.b,"hub_swarm",dict(args,action="native_swarm",roomId=self.rid),
                                       request_meta={"standalone":True})
            self.assertIn("''workspace''",cmd["terminalCommand"])
            self.assertEqual(cmd["phase"],"prepared")
        self.cli.send_prompt.assert_not_called()
        for a in ("workspace_editor","terminal","git_publish"):
            with self.assertRaises(PermissionError):
                self.panel(a)

    def test_terminal_handles_bound_to_original_room_and_path(self):
        pool = TerminalPool()
        with patch("terminal_host.Console") as console:
            console.return_value.cwd = str(self.root)
            token = pool.handle(self.h,{"op":"open","roomId":self.rid})["session"]
            with self.assertRaises(ValueError):
                pool.handle(self.h,{"op":"exchange","roomId":"default","session":token})
            self.h.update_room(self.rid,cwd=str(self.root/"new"))
            with self.assertRaises(ValueError):
                pool.handle(self.h,{"op":"exchange","roomId":self.rid,"session":token})
            console.return_value.close.assert_called_once()

    def test_terminal_blocks_rewind_delete_restart_and_reconnect_rotates_handle(self):
        pool = TerminalPool()
        self.b.get_rooms_live_status = lambda **_: {}
        req = {"op":"open", "roomId":self.rid}
        with patch("terminal_host.Console") as console:
            console.return_value.cwd = str(self.root)
            with self.h.room_maintenance(self.rid), self.assertRaises(ValueError):
                pool.handle(self.h,req)
            console.side_effect = OSError("launch failed")
            with self.assertRaises(OSError):
                pool.handle(self.h,req)
            self.assertFalse(self.h.terminal_rooms())
            console.side_effect = None
            first = pool.handle(self.h,req)["session"]
            other = HubStore(self.root / "local.sqlite")
            with self.assertRaises(ValueError):
                TerminalPool().handle(other,req)
            self.assertEqual(other.terminal_rooms(), {self.rid})
            self.assertIn("终端",self.panel("delete_room")["error"])
            self.assertIn("终端",self.panel("checkpoint_rollback",toSeq=0)["error"])
            self.assertTrue(self.panel("restart_plugin_server")["blocked"])
            self.assertTrue(pool.handle(self.h,req)["canReconnect"])
            second = pool.handle(self.h,dict(req,reconnect=True))["session"]
            self.assertNotEqual(first,second)
            with self.assertRaises(ValueError):
                pool.handle(self.h,dict(req,op="close",session=first))
            pool.handle(self.h,dict(req,op="close",session=second))
            self.assertFalse(other.terminal_rooms())
            console.return_value.close.assert_called_once()
            pool.handle(self.h,req)
            new = self.root / "other"
            new.mkdir()
            self.h.update_room(self.rid, cwd=str(new))
            stale = pool.handle(self.h,req)
            self.assertEqual(stale["previousCwd"], str(self.root))
            self.assertTrue(pool.handle(self.h,dict(req,closePreviousCwd=str(self.root)))["closedPrevious"])
            self.assertFalse(other.terminal_rooms())

    def test_app_server_snapshot_precedes_first_write(self):
        self.h.update_room(self.rid,codexThreadId="t",codexEngine="app_server",pipelineMode="free")
        self.b.current_seq = lambda:0
        order = []
        def send(*a,**kw):
            order.append("send")
            self.assertEqual(len(self.h.list_checkpoints(self.rid)),1)
            return {"turn":{"id":"turn1"}}
        self.b.start_codex_turn = send
        def cp(*a,**kw):
            order.append("snapshot")
            return dict(ok=True,id="c",repoRoot=str(self.root),workspaceCwd=str(self.root),
                        gitRef="refs/hub-checkpoints/x/c",commitSha="a"*40)
        with patch("server.create_git_checkpoint",side_effect=cp):
            server.dispatch_tool(self.b,"codex_send_turn",dict(roomId=self.rid,threadId="t",text="test",
                                                              sender="panel",wait_ms=0))
        self.assertEqual(order,["snapshot","send"])
