"""Isolated single-file restore regression tests."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import git_checkpoint_service as git
from hub_store import HubStore
from selective_restore import selective_restore


@unittest.skipUnless(shutil.which("git"), "requires git")
class SelectiveTests(unittest.TestCase):
    def setUp(self):
        self.area = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.area / "repo"
        self.root.mkdir()
        self.enterContext(patch.dict(os.environ, dict(GIT_CONFIG_GLOBAL=str(self.area/"empty"),
            GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_COUNT="0",GIT_AUTHOR_NAME="Test",GIT_COMMITTER_NAME="Test",
            GIT_AUTHOR_EMAIL="test@example.invalid", GIT_COMMITTER_EMAIL="test@example.invalid")))
        for name in ("GIT_DIR","GIT_WORK_TREE","GIT_INDEX_FILE","GIT_COMMON_DIR"):
            os.environ.pop(name,None)
        self.git("init","-b","main")
        self.file = self.root / "a"
        self.file.write_bytes(b"base\n")
        self.git("add","-A")
        self.git("commit","-m","base")
        self.hub = HubStore(self.area/"isolated.db")
        self.hub.get_or_create_room("R",cwd=str(self.root))
        self.hub.add_message("R","panel","user","user","","test")
        cp = git.create_git_checkpoint(self.root,"R")
        self.cid = cp["id"]
        self.hub.add_checkpoint(cp_id=self.cid, room_id="R", cwd=cp["repoRoot"], workspace_cwd=cp["workspaceCwd"],
                                git_ref=cp["gitRef"], commit_sha=cp["commitSha"],branch=cp["branch"])
        self.file.write_bytes(b"staged\n")
        self.git("add","a")
        self.file.write_bytes(b"latest\n")
        (self.root/"other").write_bytes(b"extra\n")

    def git(self,*args):
        return subprocess.run(["git",*args],cwd=self.root,capture_output=True,check=True).stdout.strip()

    def call(self,op,path="a",token="",room="R"):
        args = dict(operation=op,path=path,token=token,checkpointId=self.cid)
        if op=="apply":
            with self.hub.room_maintenance(room):
                return selective_restore(self.hub,room,args)
        return selective_restore(self.hub,room,args)

    def test_restore_and_remove_keep_index_messages_and_other_files(self):
        before = self.hub.read_messages("R")
        files = self.call("files")
        self.assertEqual(len(files["files"]),2)
        preview = self.call("preview")
        self.assertIn("+base",preview["diff"])
        self.assertIn("-latest",preview["diff"])
        saved = self.call("apply",token=preview["token"])
        self.assertTrue(saved["ok"],saved)
        self.assertTrue(self.hub.get_checkpoint(saved["backupId"],"R"))
        self.assertEqual(self.file.read_text(),"base\n")
        self.assertEqual(self.git("show",":a"),b"staged")
        self.assertEqual((self.root/"other").read_bytes(),b"extra\n")
        self.assertEqual(self.hub.read_messages("R"),before)
        preview = self.call("preview","other")
        self.assertTrue(preview["remove"])
        res = self.call("apply","other",preview["token"])
        self.assertTrue(res["ok"],res)
        self.assertFalse((self.root/"other").exists())
        self.assertEqual(self.hub.read_messages("R"),before)

    def test_failed_backup_and_stale_nonmatching_token_block_write(self):
        self.assertFalse(self.call("preview",room="B")["ok"])
        preview = self.call("preview")
        with patch.object(git,"create_git_checkpoint",return_value={"ok":False}):
            self.assertFalse(self.call("apply",token=preview["token"])["ok"])
        self.assertEqual(self.file.read_bytes(),b"latest\n")
        preview = self.call("preview")
        self.file.write_bytes(b"changed again\n")
        self.assertFalse(self.call("apply",token=preview["token"])["ok"])
        self.assertEqual(self.file.read_bytes(),b"changed again\n")
        self.git("switch","-c","other")
        self.assertFalse(self.call("preview")["ok"])
