"""Synthetic Git review/merge tests. Publication is ALWAYS intercepted before subprocess."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import git_checkpoint_service as cp
import git_review as review
import swarm_worktree as wt


class GitCliDiagnostics(unittest.TestCase):
    def test_pr_cli_missing_is_actionable(self):
        with patch.object(review.subprocess, "run", side_effect=FileNotFoundError()):
            with self.assertRaisesRegex(RuntimeError, "未检测到 GitHub CLI"):
                review._run_publish(Path.cwd(), ["gh", "pr", "list"])


@unittest.skipUnless(shutil.which("git"), "requires git")
class GitReviewTests(unittest.TestCase):
    def setUp(self):
        self.area = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.area / "repo"
        env = dict(GIT_CONFIG_GLOBAL=str(self.area / "empty"), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_COUNT="0",
                   GIT_AUTHOR_NAME="Test", GIT_COMMITTER_NAME="Test",
                   GIT_AUTHOR_EMAIL="test@example.invalid", GIT_COMMITTER_EMAIL="test@example.invalid")
        self.enterContext(patch.dict(os.environ, env))
        for name in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            os.environ.pop(name, None)
        self.init(self.root)
        self.publish = self.enterContext(patch("git_review._run_publish", return_value=""))
        self.publish.side_effect = AssertionError("unexpected network request")

    def git(self, *args, cwd=None):
        workdir = cwd or self.root
        self.assertTrue(workdir.resolve().is_relative_to(self.area))
        return subprocess.run(["git", *args], cwd=workdir, encoding="utf-8",
                              capture_output=True, check=True).stdout.strip()

    def init(self, root):
        root.mkdir()
        self.git("init", "-b", "main", cwd=root)
        for name in ("one.txt", "two.txt", "中文 文件.txt"):
            (root / name).write_text("base\n", encoding="utf-8")
        self.git("add", "-A", cwd=root)
        self.git("commit", "-m", "fixture", cwd=root)

    def test_status_chinese_net_and_rename(self):
        path = self.root / "中文 文件.txt"
        path.write_text("first\nsecond\n", encoding="utf-8")
        self.git("add", path.name)
        path.write_text("base\nadded\n", encoding="utf-8")
        row = cp.get_git_status_and_summary(self.root)["files"][0]
        self.assertEqual((row["path"], row["added"], row["deleted"], row["xy"]), (path.name, 1, 0, "MM"))
        self.assertIn("+added", cp.get_git_file_diff(self.root, path.name)["diff"])
        path.write_text("base\n", encoding="utf-8")
        row = cp.get_git_status_and_summary(self.root)["files"][0]
        self.assertFalse(row["netChanged"])
        for name in (path.name, "one.txt"):
            self.assertNotIn("+base", cp.get_git_file_diff(self.root, name)["diff"])
        self.git("mv", "one.txt", "重命名 空格.txt")
        files = {f["path"] for f in cp.get_git_status_and_summary(self.root)["files"]}
        self.assertEqual(files, {path.name, "one.txt", "重命名 空格.txt"})
        self.assertIn("+base", cp.get_git_file_diff(self.root, "重命名 空格.txt")["diff"])
        self.assertFalse(cp.get_git_file_diff(self.root, "../outside")["ok"])

    def test_no_cutoff_and_scoped_commit_leaves_other_staging(self):
        for index in range(202):
            (self.root / f"新 {index}.txt").write_text(f"{index}\n")
        (self.root / "two.txt").write_text("staged")
        self.git("add", "two.txt")
        (self.root / "one.txt").unlink()
        listing = cp.get_git_status_and_summary(self.root)
        self.assertEqual(len(listing["files"]), 204)
        self.assertEqual(listing["fileCount"], 204)
        old = self.git("rev-parse", "HEAD")
        for selection in ([], ["."], ["*"], ["one.txt", "../two.txt"], ["missing"]):
            self.assertFalse(cp.commit_git_changes(self.root, "invalid", files=selection)["ok"])
        self.assertEqual(self.git("rev-parse", "HEAD"), old)
        result = cp.commit_git_changes(self.root, "only two", files=["one.txt", "新 201.txt"])
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "two.txt")
        self.assertEqual(self.git("show", ":two.txt"), "staged")
        self.assertEqual(self.git("show", "HEAD:two.txt"), "base")
        self.assertEqual(self.git("show", "HEAD:新 201.txt"), "201")
        self.assertEqual(len(self.git("diff", "--name-only", "HEAD^", "HEAD").splitlines()), 2)

    def test_checkpoint_branch_commit_sources(self):
        original = self.git("rev-parse", "HEAD")
        untracked = self.root / "新文件.txt"
        untracked.write_text("first\n")
        first = cp.create_git_checkpoint(self.root, "A")["commitSha"]
        untracked.write_text("second\n")
        second = cp.create_git_checkpoint(self.root, "A")["commitSha"]
        untracked.write_text("third\n")
        before = self.git("status", "--porcelain")
        diff = review.review_git(self.root, source="checkpoint", ref=first, end_ref=second, path=untracked.name)
        self.assertIn("+second", diff["diff"])
        self.assertNotIn("third", diff["diff"])
        current = review.review_git(self.root, source="checkpoint", ref=second, path=untracked.name)
        self.assertIn("+third", current["diff"])
        self.assertIn("-second", current["diff"])
        self.assertEqual(before, self.git("status", "--porcelain"))
        self.assertFalse(review.review_git(self.root, source="commit", ref=first)["ok"])
        self.git("switch", "-c", "review")
        self.git("add", "-A")
        self.git("commit", "-m", "change")
        revision = self.git("rev-parse", "HEAD")
        self.git("switch", "main")
        for source, ref in (("branch", "review"), ("commit", revision)):
            files = review.review_git(self.root, source=source, ref=ref)
            self.assertTrue(files["ok"], files)
            self.assertEqual([f["path"] for f in files["files"]], [untracked.name])
            self.assertIn("+third", review.review_git(self.root, source=source, ref=ref, path=untracked.name)["diff"])
            self.assertFalse(review.review_git(self.root, source=source, ref="--help")["ok"])
        self.assertEqual(review.review_git(self.root, source="commit", ref=original)["fileCount"], 3)

    def test_unique_identity_and_checkout_ownership(self):
        other = self.area / "other"
        self.init(other)
        a = wt.ensure_worktree(self.root, "room", "dev", self.area)
        b = wt.ensure_worktree(self.root, "room", "dev-", self.area)
        c = wt.ensure_worktree(other, "room", "dev", self.area)
        self.assertEqual(len({x["workspacePath"] for x in (a, b, c)}), 3)
        self.assertTrue(wt.ensure_worktree(self.root, "room", "dev", self.area)["reused"])
        with self.assertRaises(RuntimeError):
            wt.validate_worktree(other, a["workspacePath"], a["branch"])
        with self.assertRaises(RuntimeError):
            wt.validate_worktree(self.root, a["workspacePath"], a["branch"], member_name="dev-")
        self.git("switch", "-c", "unexpected", cwd=Path(a["workspacePath"]))
        with self.assertRaises(RuntimeError):
            wt.ensure_worktree(self.root, "room", "dev", self.area)

    def test_dirty_noop_changed_target_and_stale_acceptance_block_merge(self):
        a = wt.ensure_worktree(self.root, "room", "dev", self.area)
        path, branch = Path(a["workspacePath"]), a["branch"]
        self.assertFalse(wt.integrate_worktree(self.root, branch)["ok"])
        (path / "dirty").write_text("not yet saved")
        status = wt.inspect_worktree_status(self.root, path, branch)
        self.assertIn("dirty", status["diffStat"])
        with self.assertRaisesRegex(RuntimeError, "未提交"):
            wt.integrate_worktree(self.root, branch)
        self.git("add", "-A", cwd=path)
        self.git("commit", "-m", "save", cwd=path)
        self.git("switch", "-c", "other")
        with self.assertRaisesRegex(RuntimeError, "分支"):
            wt.integrate_worktree(self.root, branch, worktree_path=path)
        self.git("switch", "main")
        with self.assertRaisesRegex(RuntimeError, "验收"):
            wt.integrate_worktree(self.root, branch, worktree_path=path, expected_head=a["baseCommit"])
        self.assertFalse((self.root / "dirty").exists())
        accepted = self.git("rev-parse", "HEAD", cwd=path)
        self.assertTrue(wt.integrate_worktree(self.root, branch, expected_head=accepted)["ok"])
        self.assertTrue((self.root / "dirty").exists())

    def test_publish_preview_one_use_bound_to_room_head_and_operation(self):
        self.git("remote", "add", "origin", "https://user:MASK_ME@github.com/owner/repo.git")
        def call(op, **kwargs):
            res = review.publish_git(self.root, operation=op, **kwargs)
            self.assertNotIn("MASK_ME", str(res))
            return res
        self.assertFalse(call("push")["ok"])
        preview = call("preview_push", room_id="A")
        self.assertEqual(preview["target"], "github.com/owner/repo")
        self.assertFalse(call("push", room_id="B", confirm_head=preview["confirmHead"])["ok"])
        token = call("preview_push")["confirmHead"]
        self.git("commit", "--allow-empty", "-m", "moved")
        self.assertFalse(call("push", confirm_head=token)["ok"])
        token = call("preview_push")["confirmHead"]
        self.publish.assert_not_called()
        self.publish.side_effect = None
        self.assertTrue(call("push", confirm_head=token)["ok"])
        self.assertFalse(call("push", confirm_head=token)["ok"])
        self.publish.assert_called_once()
        command = self.publish.call_args.args[1]
        self.assertIn("push", command)
        self.assertNotIn("--force", command)
        self.assertNotIn("MASK_ME", str(command))

    def test_pr_confirmation_and_published_branch_precondition(self):
        self.git("remote", "add", "origin", "git@github.com:owner/repo.git")
        fields = dict(base="trunk", title="Review", body="test")
        def preview():
            return review.publish_git(self.root, operation="preview_pr", **fields)["confirmHead"]
        def submit(token):
            return review.publish_git(self.root, operation="pr", confirm_head=token, **fields)
        token = preview()
        fields["body"] = "changed after preview"
        self.assertFalse(submit(token)["ok"])
        self.publish.assert_not_called()
        self.publish.side_effect = ["", self.git("rev-parse", "HEAD") + "\trefs/heads/main",
                                    "https://github.com/owner/repo/pull/42"]
        self.assertFalse(submit(preview())["ok"])
        self.assertEqual(submit(preview())["url"], "https://github.com/owner/repo/pull/42")
        self.assertEqual(self.publish.call_args.args[1][:3], ["gh", "pr", "create"])

    def test_pr_read_only_list_and_diff_with_no_checkout_or_remote_writes(self):
        self.git("remote", "add", "origin", "https://user:MASK_ME@github.com/owner/repo.git")
        before = self.git("rev-parse", "HEAD")
        row = dict(number=23, title="Review me", state="OPEN", isDraft=False, isCrossRepository=False,
                   headRefName="feature", headRefOid="a" * 40, baseRefName="main", baseRefOid="b" * 40,
                   author={"login": "dev"}, reviewDecision="APPROVED", changedFiles=2, additions=1, deletions=1)
        cross = {**row, "isCrossRepository": True, "number": 25}
        files = [dict(filename="中文.txt", previous_filename="old.txt", status="renamed", additions=1, deletions=1,
                      patch="@@ -1 +1 @@\n-old\n+new"),
                 dict(filename="binary", status="added", additions=0, deletions=0)]
        self.publish.side_effect = list(map(json.dumps, ([row, cross], row, files, row, cross, row, files,
                                                          {**row, "headRefOid": "0" * 40})))
        def call(op, number=0):
            response = review.publish_git(self.root, operation=op, pr_number=number)
            self.assertNotIn("MASK_ME", str(response))
            return response
        self.assertFalse(call("review_pr", "--help")["ok"])
        self.publish.assert_not_called()
        listed = call("list_pr")
        self.assertEqual([r["number"] for r in listed["pullRequests"]], [23])
        detail = call("review_pr", 23)
        self.assertTrue(detail["ok"], detail)
        self.assertEqual(detail["files"][0]["previousPath"], "old.txt")
        self.assertIn("+new", detail["files"][0]["diff"])
        self.assertIn("二进制", detail["files"][1]["diff"])
        self.assertEqual(detail["pr"]["decision"], "APPROVED")
        self.assertFalse(call("review_pr", 25)["ok"])
        self.assertFalse(call("review_pr", 23)["ok"])
        for entry in self.publish.call_args_list:
            command = entry.args[1]
            self.assertNotIn("MASK_ME", str(command))
            self.assertEqual(command[0], "gh")
            if command[1] == "api":
                self.assertEqual(command[command.index("--method") + 1], "GET")
                self.assertTrue(command[-1].startswith("repos/owner/repo/pulls/23/files?"))
            else:
                self.assertEqual(command[1], "pr")
                self.assertIn(command[2], ["list", "view"])
        self.assertEqual(self.git("rev-parse", "HEAD"), before)
        self.assertEqual(self.git("status", "--porcelain"), "")
