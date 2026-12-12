"""Offline forge contract tests. CLI transport never invokes a real account."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import forge


class ForgeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch("forge.resolve_git_root", return_value=self.root))
        self.enterContext(patch("forge._branch", return_value="feature"))
        self.enterContext(patch("forge.get_head_commit", return_value="a"*40))
        self.enterContext(patch("forge._run_git", side_effect=self.local))
        self.http = self.enterContext(patch("forge._request", side_effect=self.http_request))
        self.lab = False
        self.head = "a"*40
        self.posts = []
        self.sensitive = "ghp_FAKE_TOKEN_0123456"

    def local(self, root, args):
        if args[0] == "check-ref-format":
            return 0, "", ""
        self.assertEqual(args[:2], ["remote", "get-url"])
        host = "gitlab.com/group/sub/repo" if self.lab else "github.com/user/project"
        return 0, "https://user:MASK_ME@" + host + ".git", ""

    def http_request(self, root, command, payload):
        self.assertNotIn("MASK_ME", str(command))
        self.assertEqual(command[0], "glab" if self.lab else "gh")
        endpoint = command[-1]
        verb = command[command.index("--method")+1]
        if verb != "GET":
            self.posts.append((verb, endpoint, payload))
            if endpoint == "graphql":
                return json.dumps(dict(data=dict(mergeRequestRequestChanges=dict(errors=[]))))
            state = "merged" if endpoint.endswith("/merge") else (
                "APPROVED" if payload.get("event") == "APPROVE" else "CHANGES_REQUESTED")
            return json.dumps(dict(id=123, number=3, iid=3, state=state, merged=True, approved_by=[{"id":1}]))
        self.assertIsNone(payload)
        if endpoint.endswith(("/logs", "/trace")):
            return "token: " + self.sensitive + "\nhttps://user:MASK_ME@example.com/a\nAuthorization: Bearer abcdef"
        if endpoint.endswith("jobs/42"):
            return json.dumps(dict(id=42, head_sha=self.head, commit={"id":self.head}))
        if "pipelines?" in endpoint:
            return '[{"id":11}]'
        if "pipelines/11/jobs" in endpoint:
            return '[{"id":42,"stage":"build","name":"test","status":"passed"}]'
        if "/check-runs?" in endpoint:
            return json.dumps(dict(check_runs=[dict(name="test",status="success",
                details_url="https://github.com/user/project/actions/runs/7/job/42")]))
        if "/branches/" in endpoint:
            return json.dumps(dict(commit=dict(id=self.head,sha=self.head)))
        if "/files?" in endpoint or "/diffs?" in endpoint:
            return json.dumps([dict(filename="a",new_path="a",old_path="a",diff="+a",patch="+a")])
        if any(x in endpoint for x in ("/comments?", "/reviews?", "/notes?")):
            return json.dumps([{"body":self.sensitive}])
        base = "b"*40
        record = dict(iid=3, number=3, title="hello", state="opened" if self.lab else "open",
                      source_branch="feature",target_branch="main",sha=self.head,
                      diff_refs=dict(head_sha=self.head,start_sha=base,base_sha=base),
                      head=dict(ref="feature",sha=self.head),base=dict(ref="main",sha=base))
        return json.dumps([record] if "state=" in endpoint else record)

    def call(self, op, **params):
        args = dict(operation=op,number=3,headSha="a"*40,baseSha="b"*40)
        args.update(params)
        res = forge.forge_command(self.root,room_id="A",args=args)
        for secret in ("MASK_ME",self.sensitive,"abcdef"):
            self.assertNotIn(secret, str(res))
        return res

    def test_both_platforms_read_only_metadata_diff_ci_logs(self):
        for self.lab in (True, False):
            self.assertEqual(self.call("list")["rows"][0]["title"], "hello")
            self.assertEqual(self.call("detail")["files"][0]["patch"], "+a")
            self.assertTrue(self.call("comments")["comments"])
            self.assertEqual(self.call("checks")["checks"][0]["jobId"],42)
            self.assertIn("已隐藏",self.call("log",jobId=42)["log"])
            self.assertFalse(self.call("log",jobId="--help")["ok"])
        self.assertEqual(self.posts, [])

    def test_all_remote_writes_must_be_previewed_and_single_use(self):
        for self.lab in (True, False):
            for kind in ("comment","inline","changes","approve","merge","create"):
                p = dict(kind=kind,body="中文意见" if kind in ("comment","inline") or (not self.lab and kind=="changes") else "",
                         path="a",oldPath="old",line=7,side="RIGHT",title="hello",base="main")
                before = len(self.posts)
                self.assertFalse(self.call("apply",**p)["ok"])
                preview = self.call("preview",**p)
                self.assertTrue(preview["ok"], preview)
                self.assertEqual(len(self.posts),before)
                result = self.call("apply",token=preview["token"],**p)
                self.assertTrue(result["ok"],result)
                self.assertFalse(self.call("apply",token=preview["token"],**p)["ok"])
                self.assertEqual(len(self.posts),before+1)
                verb, endpoint, payload = self.posts[-1]
                if kind=="merge":
                    self.assertEqual((verb,payload["sha"]),("PUT",self.head))
                if kind=="inline":
                    self.assertEqual(payload["position"]["new_line"] if self.lab else payload["line"],7)
                if kind=="changes" and self.lab:
                    self.assertEqual(endpoint,"graphql")

    def test_version_change_tamper_and_shortcuts_fail_closed(self):
        p = dict(kind="comment",body="one")
        first = self.call("preview", **p)
        self.assertFalse(self.call("apply",kind="comment",token=first["token"],body="two")["ok"])
        second = self.call("preview", **p)
        self.head = "c"*40
        self.assertFalse(self.call("apply",token=second["token"],**p)["ok"])
        self.lab = True
        self.head = "a"*40
        self.assertFalse(self.call("preview",kind="comment",body="/merge")["ok"])
        self.assertFalse(self.call("comments",target="github.com/wrong/repo")["ok"])
        self.assertEqual(self.posts, [])


@unittest.skipUnless(shutil.which("git"), "requires git")
class LocalGitTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, dict(GIT_CONFIG_GLOBAL=str(self.root / "empty"),
            GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_COUNT="0",GIT_AUTHOR_NAME="Test",GIT_COMMITTER_NAME="Test",
            GIT_AUTHOR_EMAIL="test@example.invalid", GIT_COMMITTER_EMAIL="test@example.invalid")))
        for name in ("GIT_DIR","GIT_WORK_TREE","GIT_INDEX_FILE","GIT_COMMON_DIR"):
            os.environ.pop(name,None)
        self.git("init","-b","main")
        self.file = self.root / "a"
        self.file.write_bytes(b"base\n")
        self.git("add","-A")
        self.git("commit","-m","base")

    def git(self,*args):
        return subprocess.run(["git",*args],cwd=self.root,capture_output=True,check=True).stdout.strip()

    def action(self, kind, change=None, **params):
        def call(op,**p):
            return forge.forge_command(self.root,room_id="room",args=dict(operation=op,**p))
        state = call("local")
        args = dict(kind=kind,headSha=state["headSha"],branch=state["branch"],**params)
        preview = call("local_preview",**args)
        self.assertTrue(preview["ok"],preview)
        if change:
            change()
        return call("local_apply",token=preview["token"],**args)

    def test_checked_stage_switch_and_conflict(self):
        self.file.write_bytes(b"new\n")
        self.assertFalse(self.action("stage",path="a",change=lambda:self.file.write_bytes(b"other\n"))["ok"])
        self.assertTrue(self.action("stage",path="a")["ok"])
        self.assertTrue(self.action("unstage",path="a")["ok"])
        self.git("commit","-am","other")
        self.assertTrue(self.action("branch",branchName="topic")["ok"])
        self.file.write_bytes(b"topic\n")
        self.git("commit","-am","topic")
        self.assertTrue(self.action("switch",branchName="main")["ok"])
        self.file.write_bytes(b"main\n")
        self.git("commit","-am","main")
        self.assertFalse(self.action("combine",branchName="topic")["ok"])
        before = self.file.read_bytes()
        self.assertIn(b"<<<<<<<", before)
        applied = self.action("theirs",path="a")
        self.assertTrue(applied["ok"],applied)
        self.assertEqual(Path(applied["backup"]).read_bytes(),before)
        self.assertEqual(self.file.read_bytes(),b"topic\n")
        self.assertTrue(self.action("stage",path="a")["ok"])
        self.assertTrue(self.action("finish")["ok"])
        self.assertEqual(self.git("status","--porcelain"),b"")
