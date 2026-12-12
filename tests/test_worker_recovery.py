"""Local-only regressions for hidden snapshots and stopped worker handoff."""
from contextlib import closing
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from codex_cli_bridge import CodexCliBridge, _CliRun
import git_checkpoint_service as cp
import hub_swarm_mcp as mcp
from hub_store import HubStore
from hub_http_server import _UI_INTENT
from server import dispatch_tool, _before_user_turn
from swarm_engine import SwarmEngine
from swarm_worktree import ensure_worktree, integrate_worktree, prior_merge_result


class WorkerRecovery(unittest.TestCase):
    def setUp(self):
        tmp = self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, dict(
            GIT_CONFIG_GLOBAL=str(tmp / "no-global"), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_COUNT="0")))
        for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "EMAIL",
                    "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
            os.environ.pop(key, None)
        self.repo = tmp / "repo"
        self.repo.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.useConfigOnly", "true")
        (self.repo / "one.txt").write_bytes(b"base\n")
        self.git("add", "one.txt")
        self.git("-c", "user.name=Fixture", "-c", "user.email=f@test.invalid", "commit", "-m", "base")
        self.main = self.git("rev-parse", "HEAD")
        self.h = HubStore(tmp / "hub.sqlite3")
        self.h.get_or_create_room("fixture", cwd=str(self.repo))
        self.h.update_room("fixture", commander="codex", agExecutor="auto", codexEngine="cli",
                           codexSandbox="workspace-write", swarmEnabled=True,
                           agOrchestrateMode="confirm_before_dispatch")
        self.cli = Mock()
        self.cli.send_prompt.return_value = {"ok": True}
        self.cli.running_keys.return_value = set()
        self.cli.is_running.return_value = False
        self.engine = SwarmEngine(self.h, self.cli, is_ui_host_fn=lambda: True)
        self.bridge = Mock(hub=self.h, swarm=self.engine, _swarm_status_cache={})

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.repo, capture_output=True,
                              encoding="utf-8", check=True).stdout.strip()

    def worker(self, *, dirty=True):
        w = ensure_worktree(self.repo, "fixture", "impl", self.root)
        self.wt = Path(w["workspacePath"])
        self.branch = w["workspaceBranch"]
        self.h.upsert_swarm_member("fixture", "impl", role="worker", vendor="codex", engine="cli",
                                   perm_mode="full_access", workspace_mode="share", workspace_path=str(self.wt),
                                   workspace_branch=self.branch, base_commit=self.main, state="waiting")
        self.meta = Path(self.git("rev-parse", "--absolute-git-dir", cwd=self.wt))
        if dirty:
            (self.wt / "one.txt").write_bytes(b"new\n")
            (self.wt / "新 文件.txt").write_bytes(b"added\n")
        self.args = dict(roomId="fixture", name="impl", uiIntent=_UI_INTENT)

    def call(self, action="commit_preview", **kw):
        return dispatch_tool(self.bridge, "hub_swarm", {**self.args, "action":action, **kw})

    def coordinator(self, action="local_commits", **args):
        return mcp.handle_tool_call(self.h, "hub_swarm", {"action": action, **args},
                                    default_room="fixture", default_member="coordinator",
                                    is_coordinator=True, dispatch_tools=True)

    def test_no_user_config_checkpoint_does_not_touch_index_or_global_identity(self):
        self.git("config", "core.autocrlf", "false")
        f = self.repo / "one.txt"
        f.write_bytes(b"staged\n")
        self.git("add", "one.txt")
        f.write_bytes(b"unstaged\n")
        _before_user_turn(self.bridge, self.h.get_room("fixture"), "codex", "question")
        record, = self.h.list_checkpoints("fixture")
        self.assertEqual(self.git("show", record["commitSha"]+":one.txt"), "unstaged")
        self.assertEqual(self.git("show", ":one.txt"), "staged")
        self.assertEqual(self.git("show", "-s", "--format=%an", record["commitSha"]), "MultiAIHub checkpoint")
        self.assertEqual(self.git("rev-parse","HEAD"), self.main)
        self.assertFalse((self.root / "no-global").exists())
        self.assertFalse(self.h.read_messages("fixture"))

    def test_panel_preview_is_bound_to_contents_and_uses_original_branch(self):
        self.worker()
        with self.assertRaises(PermissionError):
            self.call(uiIntent="")
        before = self.call()
        self.assertEqual(len(before["files"]), 2)
        (self.wt / "one.txt").write_bytes(b"second\n")
        with self.assertRaisesRegex(ValueError, "重新预览"):
            self.call("commit_worker", previewId=before["previewId"], commitMessage="test")
        self.assertEqual(self.git("rev-parse","HEAD",cwd=self.wt), self.main)
        ticket = self.call()["previewId"]
        result = self.call("commit_worker", previewId=ticket, commitMessage="confirmed files")
        self.assertEqual(result["commitSha"], self.git("rev-parse","HEAD",cwd=self.wt))
        self.assertEqual(self.git("show","HEAD:one.txt",cwd=self.wt), "second")
        self.assertEqual(self.git("status","--porcelain",cwd=self.wt), "")
        self.assertEqual(self.git("rev-parse","HEAD"),self.main)
        self.assertEqual(self.h.get_swarm_board_head("fixture"),0)
        self.assertEqual(self.engine._reviews.get("fixture","impl")["reviewStatus"],"none")
        with self.assertRaises(ValueError):
            self.call("commit_worker",previewId=ticket,commitMessage="duplicate")
        self.assertTrue(integrate_worktree(self.repo,self.branch,worktree_path=self.wt)["ok"])
        self.assertFalse((self.root / "no-global").exists())

    def test_deny_busy_readonly_other_owners_and_existing_index_lock(self):
        self.worker()
        for change in (dict(state="working"),dict(state="waiting",permMode="readonly_plan"),
                       dict(permMode="full_access",brief="[files] one.txt")):
            self.h.update_swarm_member("fixture","impl",**change)
            with self.assertRaises(ValueError):
                self.call()
        self.h.update_swarm_member("fixture","impl",brief="")
        lock = self.meta / "index.lock"
        lock.write_bytes(b"external")
        with self.assertRaises(ValueError):
            self.call()
        self.assertEqual(lock.read_bytes(), b"external")
        lock.unlink()
        self.git("add","one.txt",cwd=self.wt)
        with self.assertRaisesRegex(ValueError, "暂存"):
            self.call()
        self.assertEqual(self.git("show",":one.txt",cwd=self.wt),"new")
        self.assertEqual(self.git("rev-parse","HEAD",cwd=self.wt),self.main)

    def test_external_staging_during_confirmation_is_never_lost(self):
        self.worker()
        ticket = self.call()["previewId"]
        read = cp._status_paths
        def stage_during_read(root):
            result = read(root)
            self.git("add", "one.txt", cwd=root)
            return result
        with patch.object(cp, "_status_paths", stage_during_read), self.assertRaisesRegex(ValueError, "索引在确认期间"):
            self.call("commit_worker", previewId=ticket, commitMessage="test")
        self.assertFalse((self.meta/"index.lock").exists())
        self.assertEqual(self.git("show", ":one.txt", cwd=self.wt), "new")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.wt), self.main)

    def test_commit_failure_preserves_untracked_and_index(self):
        self.worker()
        token=self.call()["previewId"]
        original=cp._git_output
        def blocked(root,*args,**kw):
            if args[0]=="commit":
                raise RuntimeError("pre-commit rejected")
            return original(root,*args,**kw)
        with patch.object(cp,"_git_output",blocked), self.assertRaisesRegex(RuntimeError,"rejected"):
            self.call("commit_worker",previewId=token,commitMessage="test")
        self.assertFalse((self.meta/"index.lock").exists())
        self.assertEqual(self.git("diff","--cached","--name-only",cwd=self.wt),"")
        self.assertEqual(cp._status_paths(self.wt)["新 文件.txt"],"??")
        self.assertEqual(self.git("rev-parse","HEAD",cwd=self.wt),self.main)

    def policy(self, value, **patch):
        return dispatch_tool(self.bridge, "collab_set_pipeline", {
            "roomId":"fixture", "uiIntent":_UI_INTENT, "commitPolicy":value, **patch})["room"]

    def auto_start(self, policy="auto_review", *, dirty=False, qa=True):
        self.worker(dirty=dirty)
        if qa:
            self.h.upsert_swarm_member("fixture","qa",role="verifier",vendor="codex",
                                       engine="cli",perm_mode="readonly_plan",state="waiting")
        with closing(self.h._connect()) as db:
            self.engine._reviews.assign(db, "fixture", "impl", "qa")
        self.policy(policy)
        self.assertTrue(self.engine._launch_member_turn("fixture","impl",startup=True))
        args = self.cli.send_prompt.call_args.kwargs
        if not dirty and policy != "manual":
            self.assertIn("[commit]", args["prompt"])
            self.assertNotIn("由用户核对后", args["prompt"])
        (self.wt/"one.txt").write_bytes(b"impl\n")
        return args["on_complete"]

    def test_commit_policy_panel_only_and_room_isolated(self):
        self.assertEqual(self.h.get_room("fixture")["commitPolicy"], "manual")
        self.h.get_or_create_room("other")
        with self.assertRaises(PermissionError):
            self.policy("auto",uiIntent="")
        for patch in (dict(dispatchPolicy="auto"),dict(action="list"),dict(commitPolicy="all")):
            with self.assertRaises(ValueError):
                self.policy("auto",**patch)
        saved = self.policy("auto_review")
        self.assertEqual(saved["dispatchPolicy"],"critical")
        self.assertEqual(saved["commitPolicy"],"auto_review")
        self.assertEqual(self.policy("auto_review")["commitGeneration"],saved["commitGeneration"])
        self.assertEqual(self.h.get_room("other")["commitPolicy"], "manual")
        self.assertEqual(self.h.get_swarm_board_head("fixture"),0)

    def test_auto_commit_and_review_exact_head_once_and_rework(self):
        finish = self.auto_start()
        self.h.upsert_swarm_member("fixture","subscriber",role="worker",vendor="codex",
                                   perm_mode="readonly_plan",state="waiting")
        self.h.update_swarm_member("fixture","subscriber",parkedMentionsOnly=False)
        (self.wt/"新 文件.txt").write_bytes(b"new\n")
        reply = {"ok":True, "text":"进度", "finalMessage":"[commit] 完成首轮\n[files] one.txt | 新 文件.txt\n测试通过"}
        finish(reply)
        finish(reply)
        head = self.git("rev-parse","HEAD",cwd=self.wt)
        self.assertNotEqual(head,self.main, self.h.get_swarm_member("fixture","impl")["lastError"])
        self.assertEqual(self.git("rev-parse","HEAD^",cwd=self.wt),self.main)
        self.assertEqual(self.git("status","--porcelain",cwd=self.wt),"")
        self.assertEqual(self.git("branch","--show-current",cwd=self.wt),self.branch)
        self.assertEqual(self.git("rev-parse","HEAD"),self.main)
        review = self.engine._reviews.get("fixture","impl")
        self.assertEqual(review["reviewStatus"],"in_review",self.engine._reviews.turn_posts("fixture","impl",0))
        self.assertEqual(review["reviewHead"],head)
        self.assertEqual(review["reviewer"],"qa")
        self.assertEqual(review["reviewAttempt"],1)
        self.assertEqual(self.h.pending_swarm_workers("fixture"),{"qa"})
        self.assertEqual(len(self.engine._reviews.turn_posts("fixture","impl",0)),1)
        self.assertEqual(len(self.engine._reviews.turn_posts("fixture","coordinator",0)),1)
        self.assertTrue(self.engine._launch_member_turn("fixture","qa",startup=False))
        args=self.cli.send_prompt.call_args.kwargs
        self.assertIn(head, args["prompt"])
        self.assertEqual(args["sandbox"],"read-only")
        args["on_complete"]({"ok":True,"finalMessage":f"@coordinator [rework] impl #{review['reviewTicket']} 补测"})
        self.assertEqual(self.engine._reviews.get("fixture","impl")["reviewStatus"],"changes_requested")
        self.h.add_swarm_post("fixture","coordinator","@impl 请补测",mentions=["impl"])
        self.assertTrue(self.engine._launch_member_turn("fixture","impl",startup=False))
        args = self.cli.send_prompt.call_args.kwargs
        self.assertIn("[commit]",args["prompt"])
        (self.wt/"one.txt").write_text("rework")
        args["on_complete"]({"ok":True,"finalMessage":"[commit] 补测\n[files] one.txt"})
        second = self.engine._reviews.get("fixture","impl")
        self.assertEqual(second["reviewStatus"],"in_review")
        self.assertEqual(second["reviewAttempt"],2)
        self.assertNotEqual(second["reviewTicket"],review["reviewTicket"])
        self.assertEqual(self.git("rev-parse","HEAD^",cwd=self.wt),head)
        self.assertEqual(second["reviewHead"], self.git("rev-parse","HEAD",cwd=self.wt))
        self.assertEqual(self.git("rev-parse","HEAD"),self.main)

    def test_commit_only_does_not_wake_qa(self):
        finish = self.auto_start("auto")
        finish({"ok":True,"finalMessage":"[commit] 交付\n[files] one.txt"})
        self.assertEqual(self.coordinator()["items"][0]["phase"],"awaiting_review")
        self.assertFalse(self.h.pending_swarm_workers("fixture"))
        self.assertEqual(self.engine._reviews.get("fixture","impl")["reviewStatus"],"pending")

    def test_bad_reviewer_keeps_original_commit_available_for_manual_review(self):
        finish = self.auto_start(qa=False)
        finish({"ok":True,"finalMessage":"[commit] 交付\n[files] one.txt"})
        item = self.coordinator()["items"][0]
        self.assertEqual(item["phase"],"awaiting_review")
        self.assertNotEqual(item["headSha"],self.main)
        self.assertFalse(self.h.pending_swarm_workers("fixture"))
        self.assertIn("手动送验",self.engine._reviews.turn_posts("fixture","impl",0)[0]["text"])

    def test_policy_never_sweeps_preexisting_files(self):
        finish = self.auto_start(dirty=True)
        finish({"ok":True,"finalMessage":"[commit] 交付\n[files] one.txt|新 文件.txt"})
        self.assertEqual(self.git("rev-parse","HEAD",cwd=self.wt),self.main)
        self.assertEqual(self.coordinator()["pendingFiles"],2)

    def test_no_auto_commit_after_disable_and_reenable(self):
        finish = self.auto_start()
        self.policy("manual")
        self.policy("auto_review")
        finish({"ok":True,"finalMessage":"[commit] 交付\n[files] one.txt"})
        self.assertEqual(self.git("rev-parse","HEAD",cwd=self.wt),self.main)
        self.assertIn("提交方式已变化",self.h.get_swarm_member("fixture","impl")["lastError"])

    def test_no_unlisted_or_other_seat_files_and_preserve_staging(self):
        finish = self.auto_start()
        (self.wt/"extra.txt").write_text("unknown")
        finish({"ok":True,"finalMessage":"[commit] 交付\n[files] one.txt"})
        self.assertEqual(self.git("rev-parse","HEAD",cwd=self.wt),self.main)
        self.assertIn("交付清单",self.h.get_swarm_member("fixture","impl")["lastError"])
        self.assertEqual(self.coordinator()["pendingFiles"],2)
        self.assertEqual(self.git("diff","--cached","--stat",cwd=self.wt),"")

    def test_auto_commit_rechecks_conflicting_owner(self):
        finish = self.auto_start()
        self.h.upsert_swarm_member("fixture","other",role="worker",vendor="codex",
                                   perm_mode="full_access",brief="[files] one.txt",state="waiting")
        finish({"ok":True,"finalMessage":"[commit] 交付\n[files] one.txt"})
        self.assertEqual(self.git("rev-parse","HEAD",cwd=self.wt),self.main)
        self.assertIn("归属冲突",self.h.get_swarm_member("fixture","impl")["lastError"])

    def test_failed_task_or_post_cannot_trigger_auto_commit(self):
        finish = self.auto_start()
        self.h.add_swarm_post("fixture","impl","[commit] 名称\n[files] one.txt")
        finish({"ok":False,"finalMessage":"[commit] 交付\n[files] one.txt","error":"bad"})
        self.assertEqual(self.git("rev-parse","HEAD",cwd=self.wt),self.main)
        self.assertEqual(self.engine._reviews.get("fixture","impl")["reviewStatus"],"blocked")

    def test_progress_without_explicit_final_cannot_commit(self):
        finish = self.auto_start()
        finish({"ok":True,"finalMessage":"","text":"[commit] 交付\n[files] one.txt"})
        self.assertEqual(self.git("rev-parse","HEAD",cwd=self.wt),self.main)
        self.assertEqual(self.engine._reviews.get("fixture","impl")["reviewStatus"],"blocked")

    def test_auto_preserves_external_staging_and_index_lock(self):
        finish = self.auto_start()
        self.git("add","--","one.txt",cwd=self.wt)
        index = (self.meta/"index").read_bytes()
        lock = self.meta/"index.lock"
        lock.write_text("owned elsewhere")
        finish({"ok":True,"finalMessage":"[commit] 交付\n[files] one.txt"})
        self.assertEqual(self.git("rev-parse","HEAD",cwd=self.wt),self.main)
        self.assertEqual((self.meta/"index").read_bytes(),index)
        self.assertEqual(lock.read_text(),"owned elsewhere")
        self.assertEqual(self.engine._reviews.get("fixture","impl")["reviewStatus"],"blocked")

    def test_enable_after_launch_does_not_capture_existing_turn(self):
        finish = self.auto_start("manual")
        self.policy("auto_review")
        finish({"ok":True,"finalMessage":"[commit] 交付\n[files] one.txt"})
        self.assertEqual(self.git("rev-parse","HEAD",cwd=self.wt),self.main)
        self.assertEqual(self.coordinator()["pendingFiles"],1)

    def test_auto_unfinished_handoff_and_board_text_keep_manual(self):
        finish = self.auto_start()
        self.h.add_swarm_post("fixture","impl","[commit] board\n[files] one.txt")
        finish({"ok":True,"finalMessage":"[handoff] 验证未完成，保留工作树"})
        self.assertEqual(self.git("rev-parse","HEAD",cwd=self.wt),self.main)
        self.assertEqual(self.coordinator()["pendingFiles"],1)

    def test_progress_then_handoff_marks_unsaved_worker_without_starting_replacement(self):
        self.worker()
        with closing(self.h._connect()) as db:
            self.engine._reviews.assign(db,"fixture","impl","verifier")
        self.assertTrue(self.engine._launch_member_turn("fixture","impl",startup=True))
        finish=self.cli.send_prompt.call_args.kwargs["on_complete"]
        reply="@coordinator [handoff] 变更完成，索引无法写入"
        with patch.object(self.engine._plans,"transfer",side_effect=AssertionError("uncommitted")) as move:
            finish(dict(ok=True,text="正在检查文件。\n\n"+reply,finalMessage=reply))
            move.assert_not_called()
        self.assertIn("本地提交",self.h.get_swarm_member("fixture","impl")["lastError"])
        self.assertEqual(self.engine._reviews.get("fixture","impl")["reviewStatus"],"blocked")
        self.assertFalse(self.h.pending_swarm_approvals("fixture"))
        self.cli.send_prompt.assert_called_once()
        tag=self.call()["previewId"]
        self.call("commit_worker",previewId=tag,commitMessage="delivery")
        self.assertEqual(self.engine._reviews.get("fixture","impl")["reviewStatus"],"pending")
        self.assertFalse(self.h.get_swarm_member("fixture","impl")["lastError"])
        receipt = self.coordinator()["items"][0]
        self.assertEqual(receipt["phase"], "awaiting_review")
        self.assertEqual(receipt["headSha"], self.git("rev-parse", "HEAD", cwd=self.wt))
        self.assertEqual(receipt["dirtyCount"], 0)

    def test_rework_handoff_no_duplicate_and_coordinator_cannot_use_panel_writes(self):
        self.worker()
        with closing(self.h._connect()) as db:
            self.engine._reviews.assign(db, "fixture", "impl", "verifier")
            db.execute("UPDATE swarm_reviews SET status='changes_requested', attempt=1, review_seq=7")
        self.h.add_swarm_post("fixture","coordinator","@impl [rework] 修复缺口",mentions=["impl"])
        self.assertTrue(self.engine._launch_member_turn("fixture","impl",startup=False))
        args = self.cli.send_prompt.call_args.kwargs
        self.assertEqual(args["sandbox"], "workspace-write")
        self.assertIn("不执行 git add", args["prompt"])
        self.h.add_swarm_post("fixture","impl","@coordinator [handoff] 文件尚未提交",mentions=["coordinator"])
        seq = self.h.get_swarm_board_head("fixture")
        args["on_complete"]({"ok":True,"finalMessage":"[handoff] 两项修改已留在本地"})
        self.assertEqual(self.h.get_swarm_board_head("fixture"), seq)
        self.assertEqual(self.engine._reviews.get("fixture","impl")["reviewStatus"], "blocked")
        old_index = (self.meta/"index").read_bytes()
        with patch.object(cp, "worker_commit", side_effect=AssertionError("must not prepare an index")):
            result = self.coordinator()
            self.assertEqual(result, self.call("local_commits"))
            self.assertEqual(result["pendingFiles"],2)
            self.assertEqual(result["pendingWorkers"],1)
            self.assertEqual(result["items"][0]["phase"],"awaiting_local_commit")
            self.assertEqual(result["items"][0]["headSha"],self.main)
            self.assertEqual(self.coordinator("status")["localCommits"],result)
            for act in ("retry","review"):
                self.assertTrue(self.coordinator(act, name="impl")["blocked"])
            with self.assertRaisesRegex(ValueError, "未提交"):
                self.engine.retry_member(room_id="fixture", name="impl")
            for act in ("commit_preview","commit_worker"):
                with self.assertRaises(PermissionError):
                    self.coordinator(act, name="impl")
            with self.assertRaises(PermissionError):
                self.coordinator(roomId="elsewhere")
        self.assertEqual(old_index, (self.meta/"index").read_bytes())
        self.assertFalse(self.h.pending_swarm_approvals("fixture"))
        self.assertEqual(self.h.get_swarm_board_head("fixture"), seq)
        self.cli.send_prompt.assert_called_once()
        self.assertFalse((self.meta/"index.lock").exists())

    def test_unmarked_dirty_completion_stops_before_review_or_replacement(self):
        self.worker()
        with closing(self.h._connect()) as db:
            self.engine._reviews.assign(db,"fixture","impl","verifier")
        self.assertTrue(self.engine._launch_member_turn("fixture","impl",startup=True))
        args = self.cli.send_prompt.call_args.kwargs
        self.assertIn("本席提交规则",args["prompt"])
        with patch.object(self.engine._plans, "transfer") as transfer, patch.object(self.engine, "request_review") as review:
            args["on_complete"]({"ok":True,"text":"修改完成，保留在原工作树。"})
            transfer.assert_not_called()
            review.assert_not_called()
        member = next(m for m in self.engine.get_status("fixture")["members"] if m["name"] == "impl")
        self.assertEqual(member["localCommitState"],"pending")
        self.assertEqual(member["reviewStatus"],"blocked")
        self.assertEqual(self.h.get_swarm_board_head("fixture"),1)

    def test_readonly_report_does_not_offer_changed_branch_or_staged_content(self):
        self.worker()
        self.h.update_swarm_member("fixture","impl",lastError="[handoff] pending")
        self.git("add","one.txt",cwd=self.wt)
        staged = self.coordinator()
        self.assertEqual(staged["pendingWorkers"],0)
        self.assertTrue(staged["items"][0]["hasStagedOrConflicts"])
        self.h.update_swarm_member("fixture","impl",workspaceBranch="swarm/not-the-right-branch")
        bad = self.coordinator()["items"][0]
        self.assertEqual(bad["phase"],"needs_attention")
        self.assertNotIn("files",bad)
        self.assertEqual(self.git("show",":one.txt",cwd=self.wt),"new")

    def test_local_commit_tool_is_readonly_and_coordinator_only(self):
        for dispatch in (False,True):
            tools = mcp._build_tools("fixture","coordinator",is_coordinator=True,dispatch_tools=dispatch)
            tool = next(t for t in tools if t["name"]=="hub_swarm")
            actions = tool["inputSchema"]["properties"]["action"]["enum"]
            self.assertIn("local_commits",actions)
            self.assertNotIn("commit_worker",actions)
        self.assertFalse(any(t["name"]=="hub_swarm" for t in mcp._build_tools("fixture","impl")))
        self.assertEqual(self.coordinator()["pendingFiles"],0)

    def test_batch_rechecks_every_head_and_verifier_consumes_all_tickets_once(self):
        self.h.upsert_swarm_member("fixture", "qa", role="verifier", vendor="codex",
                                   engine="cli", perm_mode="readonly_plan", state="waiting")
        targets = []
        for i in range(3):
            name = f"impl-{i+1}"
            tree = ensure_worktree(self.repo, "fixture", name, self.root)
            wt = Path(tree["workspacePath"])
            self.h.upsert_swarm_member("fixture", name, role="worker", vendor="codex", engine="cli",
                                       perm_mode="full_access", workspace_mode="share", workspace_path=str(wt),
                                       workspace_branch=tree["workspaceBranch"], base_commit=self.main, state="waiting")
            with closing(self.h._connect()) as db:
                self.engine._reviews.assign(db,"fixture",name,"qa")
                db.execute("UPDATE swarm_reviews SET attempt=1 WHERE worker=?", (name,))
            (wt/"one.txt").write_text(str(i))
            self.git("-c","user.name=Fixture","-c","user.email=f@example.invalid","commit","-am","change",cwd=wt)
            targets.append(dict(name=name,headSha=self.git("rev-parse","HEAD",cwd=wt),reviewer="qa"))
        def send(batch):
            return dispatch_tool(self.bridge,"hub_swarm",dict(roomId="fixture",action="review",targets=batch))
        with self.assertRaises(ValueError):
            send([*targets[:-1],dict(targets[-1],headSha="1"*40)])
        with self.assertRaises(ValueError):
            send([targets[0],targets[0]])
        with self.assertRaises(ValueError):
            send([dict(targets[0],reviewer="impl-2")])
        self.assertEqual(self.h.get_swarm_board_head("fixture"),0)
        result = send(targets)
        self.assertEqual([r["reviewTicket"] for r in result["receipts"]],[1,2,3])
        self.assertEqual([r["reviewAttempt"] for r in result["receipts"]],[2,2,2])
        self.assertEqual(send(targets),result)
        self.assertEqual(self.h.pending_swarm_workers("fixture"),{"qa"})
        self.assertTrue(self.engine._launch_member_turn("fixture","qa",startup=False))
        args = self.cli.send_prompt.call_args.kwargs
        self.assertEqual(args["sandbox"],"read-only")
        for t in targets:
            self.assertIn(t["headSha"],args["prompt"])
        self.h.add_swarm_post("fixture","qa","@coordinator [pass] impl-1 #1 full report",mentions=["coordinator"])
        args["on_complete"]({"ok":True,"text":"@coordinator [pass] impl-1 #1 summary\n"
                              "@coordinator [rework] impl-2 #2 correction\n@coordinator [pass] impl-3 #3 verified"})
        self.assertEqual(self.h.get_swarm_board_head("fixture"),5)
        self.assertEqual([self.engine._reviews.get("fixture",t["name"])["reviewStatus"] for t in targets],
                         ["approved","changes_requested","approved"])
        self.assertEqual(self.engine._reviews.get("fixture","impl-1")["reviewNote"],"full report")
        self.assertFalse(self.h.pending_swarm_workers("fixture"))
        self.cli.send_prompt.assert_called_once()
        self.assertEqual(self.git("rev-parse","HEAD"),self.main)

    def reviewed_group(self, count=1, *, conflict=False):
        self.h.upsert_swarm_member("fixture", "qa", role="verifier", vendor="codex", engine="cli",
                                   perm_mode="readonly_plan", state="waiting")
        entries = {}
        tickets = {}
        room = self.h.get_room("fixture")
        for i in range(count):
            name = f"impl-{i+1}"
            w = ensure_worktree(self.repo, "fixture", name, self.root)
            wt = Path(w["workspacePath"])
            self.h.upsert_swarm_member("fixture", name, role="worker", vendor="codex", engine="cli",
                                       perm_mode="full_access", workspace_mode="share", workspace_path=str(wt),
                                       workspace_branch=w["workspaceBranch"], base_commit=self.main, state="waiting")
            path = wt / ("one.txt" if conflict and i < 2 else name + ".txt")
            for n in (1, 2):
                path.write_text(name + str(n))
                self.git("add",path.name,cwd=wt)
                self.git("-c","user.name=Fixture","-c","user.email=f@example.invalid","commit","-m",name,cwd=wt)
            worker = self.h.get_swarm_member("fixture",name)
            sha = self.git("rev-parse","HEAD",cwd=wt)
            ticket = self.engine._reviews.request(room,worker,"qa",sha,"inspect")["reviewTicket"]
            tickets[name] = ticket
            entries[name] = (wt, sha)
        body = "\n".join(f"@coordinator [pass] {name} #{ticket} checked" for name,ticket in tickets.items())
        self.h.add_swarm_post("fixture","qa",body,mentions=["coordinator"])
        for name,ticket in tickets.items():
            self.assertTrue(self.engine._reviews.decide(room,"qa","pass",name,ticket,"checked"))
        return entries

    def test_evidence_only_turn_keeps_signed_receipt_but_changed_files_do_not(self):
        entries = self.reviewed_group()
        wt, head = entries["impl-1"]
        self.policy("auto_review")
        before = self.engine._reviews.require_approved("fixture","impl-1")
        def follow_up():
            self.h.add_swarm_post("fixture","coordinator","@impl-1 补充日志",mentions=["impl-1"])
            self.assertTrue(self.engine._launch_member_turn("fixture","impl-1",startup=False))
            self.assertEqual(self.engine._reviews.get("fixture","impl-1")["reviewStatus"],"pending")
            return self.cli.send_prompt.call_args.kwargs["on_complete"]
        follow_up()({"ok":True,"finalMessage":"@coordinator [done] 仅补日志，无变更"})
        self.assertEqual(self.engine._reviews.require_approved("fixture","impl-1"),before)
        self.assertEqual(self.git("rev-parse","HEAD",cwd=wt),head)
        finish = follow_up()
        (wt/"one.txt").write_text("changed again")
        finish({"ok":True,"finalMessage":"补充日志"})
        self.assertEqual(self.engine._reviews.get("fixture","impl-1")["reviewStatus"],"blocked")
        self.assertEqual(self.git("rev-parse","HEAD",cwd=wt),head)

    def test_no_reattachment_for_wrong_proof_or_changed_head(self):
        entries = self.reviewed_group()
        room = self.h.get_room("fixture")
        m = self.h.get_swarm_member("fixture","impl-1")
        receipt = self.engine._reviews.require_approved("fixture","impl-1")
        self.engine._reviews.invalidate("fixture","impl-1")
        for change in (dict(reviewNote="different"),dict(reviewTicket=65),dict(reviewSeq=62),dict(reviewHead=self.main)):
            self.assertFalse(self.engine._restore_unchanged_review(room,m,{**receipt,**change}))
        self.assertEqual(self.engine._reviews.get("fixture","impl-1")["reviewStatus"],"pending")
        self.assertTrue(self.engine._restore_unchanged_review(room,m,receipt))
        self.assertFalse(self.engine._restore_unchanged_review(room,m,receipt))
        self.assertEqual(self.engine._reviews.require_approved("fixture","impl-1"),receipt)

    def test_merge_request_binds_approved_heads_and_order_and_only_panel_can_consume(self):
        entries = self.reviewed_group(3)
        names = ["impl-1","impl-3","impl-2"]
        preview = self.coordinator("merge_preview",expectedMembers=names)
        self.assertEqual(preview["targetHead"], self.main)
        self.assertEqual([e["name"] for e in preview["entries"]],names)
        self.assertFalse(self.h.pending_swarm_approvals("fixture"))
        with self.assertRaises(ValueError):
            self.coordinator("request_merge",expectedMembers=names[::-1],previewId=preview["previewId"])
        args = dict(expectedMembers=names, previewId=preview["previewId"])
        requests = [{"jsonrpc":"2.0","method":"tools/list","id":1}]
        for action in ("merge_preview","request_merge"):
            requests.append({"jsonrpc":"2.0","method":"tools/call","id":len(requests)+1,
                             "params":{"name":"hub_swarm","arguments":dict(action=action,roomId="fixture",**args)}})
        proc = subprocess.run([sys.executable, "-B", mcp.__file__, "--db", str(self.h.db_path), "--room", "fixture",
                               "--dispatch-tools", "--coordinator", "--member", "coordinator", "--commander-vendor",
                               "codex", "--commander-generation", str(self.h.get_room("fixture")["commanderGeneration"])],
                              input="".join(json.dumps(r)+"\n" for r in requests),check=True,timeout=30,
                              capture_output=True,encoding="utf8",env=dict(os.environ,COLLAB_HUB_DB=str(self.h.db_path)))
        tools, inspect, ask = [json.loads(line)["result"] for line in proc.stdout.splitlines()]
        schema = {t["name"]:t["inputSchema"]["properties"]["action"]["enum"] for t in tools["tools"]
                  if t["name"] in ("hub_swarm","hub_swarm_manage")}
        self.assertTrue({"merge_preview","request_merge"}.issubset(schema["hub_swarm"]))
        self.assertNotIn("merge",schema["hub_swarm_manage"])
        self.assertEqual(json.loads(inspect["content"][0]["text"])["previewId"],preview["previewId"])
        self.assertFalse(ask.get("isError"),ask)
        card = json.loads(ask["content"][0]["text"])
        key = card["approvalId"]
        self.assertEqual(self.coordinator("request_merge",**args)["approvalId"],key)
        self.assertEqual(card["phase"],"awaiting_approval")
        self.assertEqual(self.git("rev-parse","HEAD"),self.main)
        self.assertEqual(len(self.coordinator("status")["pendingMerges"]),1)
        with closing(self.h._connect()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM swarm_commands WHERE action='merge'").fetchone()[0],0)
        with self.assertRaises(PermissionError):
            self.coordinator("approve",approvalId=key)
        with self.assertRaises(PermissionError):
            dispatch_tool(self.bridge,"hub_swarm",dict(roomId="fixture",action="approve",approvalId=key))
        args = dict(roomId="fixture",action="approve",approvalId=key,uiIntent=_UI_INTENT)
        result = dispatch_tool(self.bridge,"hub_swarm",dict(**args,mergeMode="cherry-pick",expectedMembers=["other"]))
        self.assertTrue(result["ok"],result)
        self.assertEqual([e["name"] for e in result["completed"]],names)
        self.assertEqual(result["mergedCommits"],6)
        self.assertEqual(result["targetHead"],self.git("rev-parse","HEAD"))
        last = self.h.read_messages("fixture")[-1]
        self.assertEqual((last["kind"],last["meta"]),("relay_notice","swarm_merge:merged"))
        self.assertIn("3 席 · 6 笔提交",last["title"])
        self.assertIn(result["targetHead"][:8],last["text"])
        self.assertIn(" → ".join(names),last["text"])
        self.assertIn(key[:8],last["text"])
        history=self.h.read_history_page("fixture",query="本地合入完成")
        self.assertEqual(len(history["records"]),1)
        room = self.h.get_room("fixture")
        members = self.engine._reviews.members("fixture",self.h.list_swarm_members("fixture"))
        backfill = prior_merge_result(room,members)
        self.assertEqual(backfill["targetHead"],result["targetHead"])
        self.assertEqual(backfill["names"],names)
        self.assertEqual(backfill["mergedCommits"],6)
        self.assertIsNone(prior_merge_result(dict(room,id="other"),members))
        self.assertEqual(last,self.h.read_messages("fixture")[-1])
        for step in result["completed"]:
            wt, sha = entries[step["name"]]
            self.assertEqual(self.git("rev-parse",step["targetHead"]+"^2"),sha)
            self.assertEqual(self.git("rev-parse","HEAD",cwd=wt),sha)
            self.assertEqual(self.engine._reviews.get("fixture",step["name"])["reviewStatus"],"merged")
        with self.assertRaises(ValueError):
            dispatch_tool(self.bridge,"hub_swarm",args)
        self.assertEqual(len(self.h.read_history_page("fixture",query="本地合入完成")["records"]),1)
        self.cli.send_prompt.assert_not_called()

    def test_merge_approval_rejects_changed_target_or_dirty_later_worker_before_first_write(self):
        entries = self.reviewed_group(2)
        key = self.coordinator("request_merge",expectedMembers=list(entries))["approvalId"]
        p = entries["impl-2"][0]/"untracked"
        p.write_bytes(b"keep")
        with self.assertRaisesRegex(RuntimeError,"impl-2"):
            dispatch_tool(self.bridge,"hub_swarm",dict(roomId="fixture",action="approve",approvalId=key,uiIntent=_UI_INTENT))
        self.assertEqual(p.read_bytes(),b"keep")
        self.assertEqual(self.h.read_messages("fixture")[-1]["meta"],"swarm_merge:stopped")
        self.assertEqual(self.git("rev-parse","HEAD"),self.main)
        key = self.coordinator("request_merge",name="impl-1")["approvalId"]
        self.git("-c","user.name=Fixture","-c","user.email=f@example.invalid","commit","--allow-empty","-m","moved")
        head = self.git("rev-parse","HEAD")
        with self.assertRaisesRegex(ValueError,"已改变"):
            dispatch_tool(self.bridge,"hub_swarm",dict(roomId="fixture",action="approve",approvalId=key,uiIntent=_UI_INTENT))
        self.assertEqual(self.git("rev-parse","HEAD"),head)

    def test_merge_conflict_preserves_completed_seats_and_skips_rest(self):
        entries = self.reviewed_group(3,conflict=True)
        key = self.coordinator("request_merge",expectedMembers=list(entries))["approvalId"]
        result = dispatch_tool(self.bridge,"hub_swarm",dict(roomId="fixture",action="approve",approvalId=key,uiIntent=_UI_INTENT))
        self.assertFalse(result["ok"])
        self.assertEqual(result["failed"],"impl-2")
        self.assertIn("1/3 席",self.h.read_messages("fixture")[-1]["title"])
        self.assertIn("impl-2",self.h.read_messages("fixture")[-1]["text"])
        self.assertEqual(len(result["completed"]),1)
        self.assertEqual(self.git("rev-parse","HEAD"),result["completed"][0]["targetHead"])
        self.assertEqual(self.git("status","--porcelain"),"")
        self.assertFalse((self.repo/"impl-3.txt").exists())
        self.assertEqual([self.engine._reviews.get("fixture",n)["reviewStatus"] for n in entries],
                         ["merged","approved","approved"])

    def test_merge_preview_readonly_even_without_receipt_and_no_approval_shortcut(self):
        self.worker()
        index = (self.meta/"index").read_bytes()
        view = self.coordinator("merge_preview",name="impl",mergeMode="merge")
        self.assertEqual(view["entries"][0]["dirtyCount"],2)
        self.assertEqual((self.meta/"index").read_bytes(),index)
        with self.assertRaisesRegex(RuntimeError,"独立验收"):
            self.coordinator("request_merge",name="impl",uiIntent=_UI_INTENT)
        with self.assertRaises(ValueError):
            self.coordinator("request_merge",expectedMembers=["impl","impl"])
        self.assertFalse(self.h.pending_swarm_approvals("fixture"))
        self.assertEqual(self.git("rev-parse","HEAD"),self.main)

    def test_rejected_merge_has_a_receipt_but_no_git_operation_or_ai_task(self):
        self.reviewed_group()
        card = self.coordinator("request_merge",name="impl-1")
        event = dict(roomId="fixture",action="reject",approvalId=card["approvalId"],uiIntent=_UI_INTENT)
        self.assertEqual(dispatch_tool(self.bridge,"hub_swarm",event)["phase"],"rejected")
        result = self.h.read_messages("fixture")[-1]
        self.assertEqual(result["meta"],"swarm_merge:rejected")
        self.assertIn("未执行", result["text"])
        self.assertEqual(self.git("rev-parse","HEAD"),self.main)
        self.cli.send_prompt.assert_not_called()

    def test_overview_counts_all_reports_not_just_recent_posts_or_previous_occupant(self):
        from hub_store import SWARM_MAX_WORKERS
        for name in ("reported","replaced","busy"):
            self.h.upsert_swarm_member("fixture",name,role="worker",vendor="codex",engine="cli",state="waiting")
            self.h.add_swarm_post("fixture",name,"[done] first",is_done=True)
        with closing(self.h._connect()) as db,db:
            db.execute("UPDATE swarm_members SET created_at_ms=created_at_ms+10000 WHERE name='replaced'")
            db.execute("UPDATE swarm_members SET state='working' WHERE name='busy'")
            db.executemany("""INSERT INTO swarm_board_posts(room_id,seq,channel,author,mentions_json,text,is_done,screenshots_json,ts_ms)
                              VALUES('fixture',?,'main','coordinator','[]','progress',0,'[]',1)""",
                           [(n+4,) for n in range(SWARM_MAX_WORKERS*2+2)])
        view=self.engine.get_overview_view("fixture")["view"]
        states={s["title"]:s["state"] for s in view["workstreams"]}
        self.assertEqual(states["reported"],"done")
        self.assertEqual(states["replaced"],"queued")
        self.assertEqual(states["busy"],"active")

    def test_cli_preserves_chat_text_but_separates_final_report(self):
        cli=CodexCliBridge(self.h, self.root)
        state=cli._get_state("fixture","impl")
        run=state.run=_CliRun("task","impl",1)
        events=[dict(type="item.completed",item=dict(id=str(i),type="agent_message",text=text))
                for i,text in enumerate(("进度", "[handoff] 变更已保留"))]
        events.append(dict(type="turn.completed",usage={}))
        proc=Mock(stdin=io.StringIO(),stderr=io.StringIO(),stdout=io.StringIO("\n".join(map(json.dumps,events))))
        proc.wait.return_value=proc.poll.return_value=0
        callback=Mock()
        with patch("subprocess.Popen",return_value=proc):
            cli._run_worker(state,run,"fixture",str(self.root),["mock"],"q","implement",False,True,callback)
        out=callback.call_args.args[0]
        self.assertEqual(out["text"],"进度\n\n[handoff] 变更已保留")
        self.assertEqual(out["finalMessage"],"[handoff] 变更已保留")
