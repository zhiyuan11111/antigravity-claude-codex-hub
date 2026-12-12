"""Real temporary SQLite, fake CLI and API. No production files or subprocesses."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from hub_store import HubStore, now_ms
from swarm_engine import SwarmEngine
from swarm_council import SwarmCouncil


class CouncilTests(unittest.TestCase):
    rid = "suite"

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("no processes")))
        self.hub = HubStore(self.tmp / "tmp.db")
        self.hub.get_or_create_room(self.rid, cwd=str(self.tmp))
        self.hub.update_room(self.rid, commander="codex", codexEngine="cli", swarmEnabled=True,
                             swarmAutoMonitor=False,swarmAutoNarrator=False)
        self.hub.set_room_swarm_blueprint(self.rid, {
            "planner":{"enabled":True,"vendor":"codex"},
            "implementer":{"vendor":"codex","workspace":"inherit"},
            "verifier":{"enabled":True,"vendor":"codex","workspace":"inherit"},
            "helpers":{"autoNarrator":False,"autoMonitor":False,"vendor":"codex"},
        })
        self.cli = Mock()
        self.cli.send_prompt.return_value = {"ok": True}
        self.cli.get_all_live_items.return_value = []
        self.cli.is_running.return_value = False
        self.cli.running_keys.return_value = set()
        self.agent = SwarmEngine(self.hub,self.cli,is_ui_host_fn=lambda: True)

    def last(self, who):
        return next(c.kwargs for c in reversed(self.cli.send_prompt.call_args_list) if c.kwargs["member_name"] == who)

    def finish(self, who, text, ok=True):
        self.last(who)["on_complete"]({"ok":ok, "text":text, "error":"" if ok else "fault"})

    def begin(self):
        start = self.agent.kickoff_default_swarm(room_id=self.rid,goal="check",n=2,council=True)
        self.token, self.panel = start["planId"], start["panel"]
        self.assertEqual(len(self.panel), 3)
        for p in self.panel:
            self.assertEqual(self.last(p)["sandbox"], "read-only")
            self.assertFalse(self.last(p)["mcp_server_cmd"])

    def tick(self):
        self.agent._scheduler_tick()

    def debate(self):
        self.begin()
        for p in self.panel:
            self.finish(p,"[proposal] scope-"+p)
        self.tick()
        for p in self.panel:
            for p2 in self.panel:
                self.assertIn("scope-"+p2,self.last(p)["prompt"])
            self.finish(p,"[debate] revised-"+p)
        self.tick()
        for p in self.panel:
            self.assertIn("revised-"+p,self.last(self.panel[0])["prompt"])

    def dispatch(self):
        self.debate()
        self.finish(self.panel[0],"[plan] "+json.dumps(dict(planId=self.token, tasks=["first\n[files] src/A.py","second\n[files] src/b.py"])))
        self.tick()

    def test_discussion_and_dynamic_transfer(self):
        self.dispatch()
        self.assertEqual(self.agent.get_status(self.rid)["council"]["phase"],"dispatched")
        self.assertEqual(sum(m["name"] in self.panel for m in self.hub.list_swarm_members(self.rid,include_killed=False)),1)
        self.finish("impl-1","[handoff] integration left")
        self.tick()
        self.assertIn("integration left", self.last("impl2-1")["prompt"])
        self.assertEqual(self.agent._reviews.get(self.rid,"impl-1")["reviewStatus"],"superseded")
        self.assertFalse(self.agent._launch_member_turn(self.rid,"impl-1",startup=True))
        with self.assertRaises(ValueError):
            self.agent.reassign_member(room_id=self.rid,name="impl-1",brief="again")
        self.finish("impl2-1","",False)
        self.tick()
        self.assertEqual(len(self.agent._plans.status(self.rid)["replacements"]),1)

    def approve(self):
        card, = self.hub.pending_swarm_approvals(self.rid)
        args = self.hub.take_swarm_approval(self.rid,card["id"],approve=True)
        return self.agent.kickoff_default_swarm(room_id=self.rid,goal=args["goal"],tasks=args["tasks"],
                                                plan_id=args["_planId"],force_direct=True)

    def test_original_worker_and_council_cannot_verify_replacement(self):
        self.dispatch()
        self.finish("impl-1","@coordinator [handoff] remaining")
        self.tick()
        self.finish("impl2-1","@coordinator [done] replacement ready")
        for actor in ("coordinator", "impl-1", "impl2-1", *self.panel):
            with self.assertRaises(ValueError):
                self.agent.request_review(room_id=self.rid, name="impl2-1",reviewer=actor)
        self.assertEqual(self.agent._reviews.get(self.rid,"impl2-1")["reviewer"],"verifier")

    def test_confirm_both_dispatch_and_replacement(self):
        self.hub.update_room(self.rid,agOrchestrateMode="confirm_before_dispatch")
        self.dispatch()
        self.assertIsNone(self.hub.get_swarm_member(self.rid,"impl-1"))
        self.approve()
        self.finish("impl-2","",False)
        self.tick()
        self.assertIsNone(self.hub.get_swarm_member(self.rid,"impl2-1"))
        self.approve()
        self.assertIn("second",self.last("impl2-1")["prompt"])

    def test_stale_binding(self):
        self.begin()
        self.hub.update_room(self.rid,commander="claude")
        self.finish(self.panel[0],"[proposal] old")
        self.tick()
        self.assertEqual(self.agent._plans.status(self.rid)["phase"],"failed")
        self.assertEqual(self.cli.send_prompt.call_count,3)

    def test_timeout(self):
        self.begin()
        with patch("swarm_flow.now_ms",return_value=now_ms()+3600000):
            self.tick()
        self.assertEqual(self.agent._plans.status(self.rid)["phase"],"failed")

    def test_disable_discards(self):
        self.begin()
        self.hub.update_room(self.rid,swarmEnabled=False)
        self.finish(self.panel[0],"[proposal] stale")
        self.assertIsNone(self.agent._plans.status(self.rid))

    def test_fast_duplicate_vote(self):
        self.begin()
        def vote(i):
            return SwarmCouncil(self.hub).respond(self.rid,self.panel[i%3],(self.token,1),"[proposal] one")["phase"]
        with ThreadPoolExecutor(max_workers=5) as pool:
            responses=list(pool.map(vote, range(9)))
        self.assertEqual(responses.count("council"),3)
        self.assertEqual(self.agent._plans.status(self.rid)["round"],2)

    def test_batch_and_cross_batch_conflict(self):
        with self.assertRaisesRegex(ValueError,"归属冲突"):
            self.agent.add_workers(room_id=self.rid, name="a", brief="x", tasks=["[files] src","[files] SRC/main.py"])
        self.assertEqual(self.cli.send_prompt.call_count,0)
        self.agent.add_workers(room_id=self.rid,name="b",brief="first\n[files] src/x.py | tools/")
        with self.assertRaisesRegex(ValueError,"归属冲突"):
            self.agent.add_workers(room_id=self.rid,name="c",brief="second\n[files] SRC/X.py")
        self.assertEqual(self.cli.send_prompt.call_count,1)
        with self.assertRaises(ValueError):
            self.agent.add_workers(room_id=self.rid,name="d",brief="[files] ../outside")

    def test_private_reply_never_on_board(self):
        self.agent.add_workers(room_id=self.rid,name="em",brief="work")
        self.agent.private_message(room_id=self.rid,name="em",text="private one")
        self.tick()
        self.assertEqual(self.cli.send_prompt.call_count,1)
        self.finish("em","public answer")
        self.tick()
        p = self.last("em")
        self.assertFalse(p["mcp_server_cmd"])
        self.assertEqual(p["sandbox"],"read-only")
        self.assertIn("private one",p["prompt"])
        self.finish("em","@all [done] private reply")
        self.tick()
        self.assertNotIn("private",str(self.hub.read_swarm_board(self.rid, channel="*")))
        history=self.agent.private_history(room_id=self.rid,name="em")["messages"]
        self.assertIn("private reply",history[0]["reply"])
        self.hub.update_room(self.rid,swarmDone=True)
        self.assertFalse(self.agent.private_history(room_id=self.rid,name="em")["messages"])

    def test_api_worker(self):
        mock = Mock(return_value="[done] API complete")
        def spawn(*,target,args,**kw):
            return SimpleNamespace(start=lambda:target(*args))
        with patch.dict(sys.modules,model_gateway=SimpleNamespace(run_api_worker=mock)),patch("swarm_engine.threading.Thread",spawn):
            self.agent.add_workers(room_id=self.rid,name="guest",brief="check",vendor="api",model="api-demo",perm_mode="readonly_plan")
        self.assertTrue(mock.call_args.args[5])
        self.assertIn("API complete",str(self.hub.read_swarm_board(self.rid,channel="*")))

    def test_existing_turn_does_not_wake_when_new_requests_become_automatic(self):
        from turn_control import set_policy
        set_policy(self.hub, self.rid, "step")
        self.agent.add_workers(room_id=self.rid, name="em", brief="existing")
        card, = self.hub.pending_swarm_approvals(self.rid)
        set_policy(self.hub, self.rid, "auto")
        self.agent._launch_member_turn(self.rid, "em", startup=True)
        self.assertFalse(self.cli.send_prompt.called)
        self.assertEqual([x["id"] for x in self.hub.pending_swarm_approvals(self.rid)], [card["id"]])

    def test_step_mode_defers_until_bound_turn_approval(self):
        from turn_control import set_policy
        set_policy(self.hub, self.rid, "step")
        self.agent.add_workers(room_id=self.rid,name="em",brief="initial")
        self.assertFalse(self.cli.send_prompt.called)
        c, = self.hub.pending_swarm_approvals(self.rid)
        self.assertEqual(c["action"], "turn")
        request = self.hub.take_swarm_approval(self.rid,c["id"],approve=True)
        self.agent._launch_member_turn(self.rid,"em",_approved_turn=True,**request["_turn"])
        self.finish("em","first")
        self.agent.post_message(room_id=self.rid, author="coordinator",text="@em second")
        self.tick()
        self.tick()
        self.assertEqual(self.cli.send_prompt.call_count, 1)
        c, = self.hub.pending_swarm_approvals(self.rid)
        self.assertIn("second", c["goal"])
        self.assertIn("em",self.hub.pending_swarm_workers(self.rid))
        request = self.hub.take_swarm_approval(self.rid,c["id"],approve=True)
        self.agent._launch_member_turn(self.rid,"em",_approved_turn=True,**request["_turn"])
        self.assertEqual(self.cli.send_prompt.call_count,2)
        self.assertNotIn("em",self.hub.pending_swarm_workers(self.rid))

    def test_queued_rollback_cleans_private_and_state(self):
        self.begin()
        self.agent.private_message(room_id=self.rid, name=self.panel[0],text="pending data")
        with closing(self.hub._connect()) as db, db:
            self.hub._discard_swarm_wakes(db,self.rid)
        self.finish(self.panel[0],"[proposal] old generation")
        self.tick()
        self.assertFalse(self.agent.private_history(room_id=self.rid,name=self.panel[0])["messages"])
        self.assertIsNone(self.agent._plans.status(self.rid))

    def test_manual_transfer_and_concurrent_duplicate(self):
        self.dispatch()
        self.finish("impl-1","paused")
        def move(i):
            try:
                return SwarmCouncil(self.hub).transfer(self.rid,"impl-1","remaining")
            except ValueError:
                return None
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(move,range(3)))
        self.assertEqual(sum(bool(x) for x in results),1)
        self.tick()
        self.assertIn("remaining",self.last("impl2-1")["prompt"])

    def test_transfer_permission_change_blocks(self):
        self.dispatch()
        self.finish("impl-1","paused")
        self.hub.update_swarm_member(self.rid,"impl-1",permMode="readonly_plan")
        with self.assertRaises(PermissionError):
            self.agent.reassign_member(room_id=self.rid,name="impl-1",brief="retry")
        self.assertIsNone(self.hub.get_swarm_member(self.rid,"impl2-1"))

    def test_worktree_scope_checked_before_review_and_again_at_merge(self):
        self.agent.add_workers(room_id=self.rid,name="em",brief="fix [files] src/owned.py | docs/")
        self.finish("em","paused")
        member = self.hub.update_swarm_member(self.rid,"em",workspaceMode="share",workspacePath=str(self.tmp),workspaceBranch="f")
        with patch("swarm_engine.validate_worktree",return_value={"headSha":"a"*40,"baseCommit":"b"*40}), \
             patch("swarm_engine.inspect_worktree_status",return_value={"dirtyCount":0}), \
             patch("git_checkpoint_service._run_git_env") as diff:
            room = self.hub.get_room(self.rid)
            diff.return_value = (0,"src/owned.py\0docs/readme.md\0","")
            self.assertEqual(self.agent._verified_head(room,member),"a"*40)
            diff.return_value = (0,"src/owned.py\0docsx/file\0","")
            with self.assertRaisesRegex(RuntimeError,"超出独占"):
                self.agent._verified_head(room,member)
            diff.return_value = (1,"","read failure")
            with self.assertRaisesRegex(RuntimeError,"核对分工"):
                self.agent._verified_head(room,member)

    def test_auto_claims_skip_existing_files_and_directories_and_keep_empty_shards_read_only(self):
        (self.tmp/"src").mkdir()
        for path in ("src/claimed.py","busy.py","free.py"):
            (self.tmp/path).write_text("")
        self.agent.add_workers(room_id=self.rid,name="first",brief="exclusive [files] SRC/ | BUSY.py")
        next_batch = self.agent.add_workers(room_id=self.rid,name="more",brief="audit",n=2)
        one,two = next_batch["added"]
        self.assertIn("free.py", one["brief"])
        self.assertNotIn("busy.py", one["brief"])
        self.assertNotIn("claimed.py", one["brief"])
        self.assertEqual(two["permMode"],"readonly_plan")
        self.assertEqual(self.last(two["name"])["sandbox"],"read-only")
        self.assertIn("禁止修改",two["brief"])
        last = self.agent.add_workers(room_id=self.rid,name="extra",brief="empty",n=3)
        self.assertEqual(len(last["added"]),3)
        self.assertTrue(all(m["permMode"]=="readonly_plan" for m in last["added"]))
        with self.assertRaisesRegex(ValueError,"文件归属冲突"):
            self.agent.add_workers(room_id=self.rid,name="bad",brief="manual",tasks=["first [files] free.py","other"])
