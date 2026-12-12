"""Checkpoint and worktree regressions. Only temporary repositories and SQLite files."""
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import git_checkpoint_service as checkpoints
from hub_store import HubStore
from server import dispatch_tool
import swarm_worktree as worktrees


@unittest.skipUnless(shutil.which("git"), "requires git")
class GitSafetyTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.base = Path(tmp).resolve()
        env = {
            "GIT_CONFIG_GLOBAL": str(self.base / "no-global-config"), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_COUNT": "0",
            "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "test@example.invalid",
        }
        for key, value in env.items():
            if key in os.environ:
                self.addCleanup(os.environ.__setitem__, key, os.environ[key])
            else:
                self.addCleanup(os.environ.pop, key, None)
            os.environ[key] = value
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
            if key in os.environ:
                self.addCleanup(os.environ.__setitem__, key, os.environ.pop(key))
        self.hub = HubStore(self.base / "test.sqlite3")
        self.bridge = SimpleNamespace(hub=self.hub)
        self.root = self.base / "repo"
        self.root.mkdir()
        self.git("init", "-b", "main")
        self.file = self.root / "file.txt"
        self.file.write_text("original")
        (self.root / ".gitignore").write_text("ignored\n")
        self.git("add", "-A")
        self.git("commit", "-m", "fixture")
        self.hub.get_or_create_room("A", cwd=str(self.root))
        self.seq = self.hub.add_message("A", "panel", "user", "user", "", "first")["seq"]

    def git(self, *args, cwd=None):
        result = subprocess.run(["git", *args], cwd=cwd or self.root, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def call(self, action, room="A", **kwargs):
        return dispatch_tool(self.bridge, "collab_set_pipeline", {"action": action, "roomId": room, **kwargs})

    def snapshot(self):
        result = self.call("checkpoint_create")
        self.assertTrue(result["ok"], result)
        self.cp = result["checkpoint"]
        self.file.write_text("changed")
        self.hub.add_message("A", "panel", "user", "user", "", "second")
        self.before = self.hub.read_messages("A")

    def rollback(self, room="A", files=True, **kwargs):
        return self.call("checkpoint_rollback", room, checkpointId=self.cp["id"], restoreFiles=files, **kwargs)

    def test_cross_room_foreign_sequence_and_changed_workspace(self):
        other = self.base / "other"
        other.mkdir()
        self.git("init", cwd=other)
        (other / "other.txt").write_text("untouched")
        self.hub.get_or_create_room("B", cwd=str(other))
        self.snapshot()
        self.hub.add_message("B", "panel", "user", "user", "", "other room")
        other_before = self.hub.read_messages("B")
        self.assertIsNone(self.hub.get_checkpoint(self.cp["id"], "B"))
        with patch("server.restore_git_checkpoint", side_effect=AssertionError("unsafe restore")):
            for files in (False, True):
                self.assertFalse(self.rollback("B", files=files)["ok"])
            self.assertFalse(self.call("checkpoint_rollback", "B", toSeq=self.seq)["ok"])
            self.assertFalse(self.rollback(toSeq=0)["ok"])
            (self.root / "nested").mkdir()
            for path in (other, self.root / "nested"):
                self.hub.update_room("A", cwd=str(path))
                self.assertFalse(self.rollback()["ok"])
        self.assertEqual(self.hub.read_messages("A"), self.before)
        self.assertEqual(self.hub.read_messages("B"), other_before)
        self.assertEqual(self.file.read_text(), "changed")
        self.assertEqual((other / "other.txt").read_text(), "untouched")

    def test_conversation_only_and_no_implicit_target(self):
        self.snapshot()
        self.assertFalse(self.call("checkpoint_rollback")["ok"])
        self.assertFalse(self.rollback(files="false")["ok"])
        self.assertTrue(self.call("checkpoint_rollback", toSeq=self.seq)["ok"])
        self.assertEqual(self.file.read_text(), "changed")
        self.assertEqual(len(self.hub.list_checkpoints("A")), 1)

    def test_old_checkpoint_migration_and_rewritten_ref(self):
        self.snapshot()
        conn = sqlite3.connect(self.hub.db_path)
        try:
            conn.execute("ALTER TABLE checkpoints DROP COLUMN workspace_cwd")
        finally:
            conn.close()
        self.bridge.hub = self.hub = HubStore(self.hub.db_path)
        migrated = self.hub.get_checkpoint(self.cp["id"], "A")
        self.assertEqual(migrated["workspaceCwd"], "")
        self.assertFalse(checkpoints.checkpoint_binding_error(self.hub.get_room("A"), migrated))
        self.git("update-ref", self.cp["gitRef"], "HEAD")
        self.assertFalse(self.rollback()["ok"])
        self.assertEqual(self.file.read_text(), "changed")
        self.assertEqual(self.hub.read_messages("A"), self.before)

    def test_failed_notice_rolls_back_message_deletion(self):
        self.snapshot()
        with patch.object(self.hub, "_insert_message", side_effect=OSError("disk full")):
            result = self.rollback(files=False)
        self.assertFalse(result["ok"])
        self.assertEqual(self.hub.read_messages("A"), self.before)

    def test_new_messages_while_backing_up_abort_restore(self):
        self.snapshot()
        original = checkpoints.create_git_checkpoint

        def new_message(*args, **kwargs):
            backup = original(*args, **kwargs)
            self.hub.add_message("A", "panel", "user", "user", "", "new")
            return backup

        with patch.object(checkpoints, "create_git_checkpoint", new_message):
            result = self.rollback()
        self.assertFalse(result["ok"])
        self.assertIn("频道消息已变更", result["error"])
        self.assertEqual(self.hub.read_messages("A")[:-1], self.before)
        self.assertEqual(self.file.read_text(), "changed")

    def test_backup_or_registration_failure_aborts_without_writes(self):
        self.snapshot()
        with patch.object(checkpoints, "_restore_tree", side_effect=AssertionError("unsafe write")) as restore:
            with patch.object(checkpoints, "create_git_checkpoint", return_value={"ok": False, "error": "full"}):
                result = self.rollback()
                self.assertFalse(result["ok"])
                self.assertIn("full", result["error"])
                self.assertIsNone(result["backupCheckpoint"])
            with patch.object(self.hub, "add_checkpoint", side_effect=OSError("DB error")):
                self.assertFalse(self.rollback()["ok"])
            restore.assert_not_called()
        self.assertEqual(self.file.read_text(), "changed")
        self.assertEqual(self.hub.read_messages("A"), self.before)

    def test_restore_and_unlink_failures_keep_backup_and_conversation(self):
        self.snapshot()
        (self.root / "extra").write_text("extra data")
        original = checkpoints._run_git_env
        for code in (0, 1):
            def fail(root, args, **kwargs):
                if args[:3] == ["read-tree", "-m", "-u"]:
                    return code, "", "unable to unlink locked file" if not code else "checkout failed"
                return original(root, args, **kwargs)

            with patch.object(checkpoints, "_run_git_env", fail):
                result = self.rollback()
            self.assertFalse(result["ok"], result)
            backup = result["backupCheckpoint"]
            self.assertTrue(self.hub.get_checkpoint(backup["id"], "A"))
            self.assertEqual(self.hub.read_messages("A"), self.before)
            self.assertEqual(self.file.read_text(), "changed")

    @unittest.skipUnless(os.name == "nt", "Windows sharing violation")
    def test_locked_file_blocks_message_rewind_and_backup_can_recover(self):
        self.snapshot()
        locked = self.root / "locked"
        locked.write_text("locked data")
        with locked.open("rb"):
            result = self.rollback()
        self.assertFalse(result["ok"], result)
        self.assertEqual(self.hub.read_messages("A"), self.before)
        self.cp = result["backupCheckpoint"]
        result = self.rollback()
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.file.read_text(), "changed")
        self.assertEqual(locked.read_text(), "locked data")

    def test_tree_verification_detects_false_success(self):
        self.snapshot()
        original = checkpoints._run_git_env

        def skip(root, args, **kwargs):
            if args[:3] == ["read-tree", "-m", "-u"]:
                return 0, "", ""
            return original(root, args, **kwargs)

        with patch.object(checkpoints, "_run_git_env", skip):
            result = self.rollback()
        self.assertFalse(result["ok"], result)
        self.assertIn("文件树", result["error"])
        self.assertEqual(self.hub.read_messages("A"), self.before)

    def test_ignored_file_not_in_backup_cannot_be_overwritten(self):
        local = self.root / "private"
        local.write_text("old content")
        self.snapshot()
        (self.root / ".gitignore").write_text("ignored\nprivate\n")
        local.write_text("private content")
        result = self.rollback()
        self.assertFalse(result["ok"], result)
        self.assertIn("未备份", result["error"])
        self.assertEqual(local.read_text(), "private content")
        self.assertEqual(self.hub.read_messages("A"), self.before)

    def test_real_rollback_backup_recovery_and_index_preservation(self):
        self.snapshot()
        self.git("add", "file.txt")
        self.file.write_text("unstaged")
        (self.root / "extra").write_text("new")
        (self.root / "ignored").write_text("retained")
        result = self.rollback()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["deletedMessages"], 1)
        self.assertEqual(result["restoreResult"]["removedExtraFiles"], 1)
        self.assertEqual(self.file.read_text(), "original")
        self.assertFalse((self.root / "extra").exists())
        self.assertEqual((self.root / "ignored").read_text(), "retained")
        self.assertEqual(self.git("show", ":file.txt"), "changed")
        self.cp = result["restoreResult"]["backupCheckpoint"]
        result = self.rollback()
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.file.read_text(), "unstaged")
        self.assertEqual((self.root / "extra").read_text(), "new")

    def test_worktree_failures_keep_binding_and_never_force_delete(self):
        result = self.call("create_worktree_room")
        self.assertTrue(result["ok"], result)
        room = result["room"]
        wt = Path(room["cwd"])
        rid = room["id"]
        original = worktrees._run_git
        for action, prefix in (("merge_room_worktree", ["status"]), ("merge_room_worktree", ["rev-list"]),
                               ("cleanup_room_worktree", ["worktree", "remove"]), ("cleanup_room_worktree", ["branch"])):
            def fail(root, args, **kwargs):
                if args[:len(prefix)] == prefix:
                    return 1, "", "git failure"
                return original(root, args, **kwargs)

            with patch.object(worktrees, "_run_git", fail):
                result = self.call(action, rid, force=True)
            self.assertFalse(result["ok"], result)
            self.assertIn("git failure", result["error"])
            self.assertEqual(self.hub.get_room(rid)["worktreeBranch"], room["worktreeBranch"])
            self.assertEqual(wt.exists(), prefix != ["branch"])
        self.assertTrue(self.call("cleanup_room_worktree", rid)["ok"])
        self.assertEqual(self.hub.get_room(rid)["worktreeBranch"], "")

    def test_real_worktree_merge_and_cleanup(self):
        room = self.call("create_worktree_room")["room"]
        wt, rid = Path(room["cwd"]), room["id"]
        (wt / "new").write_text("new content")
        self.assertFalse(self.call("cleanup_room_worktree", rid)["ok"])
        self.assertFalse(self.call("cleanup_room_worktree", rid, force="false")["ok"])
        self.git("add", "-A", cwd=wt)
        self.git("commit", "-m", "test commit", cwd=wt)
        self.assertFalse(self.call("cleanup_room_worktree", rid)["ok"])
        result = self.call("merge_room_worktree", rid)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["mergedCommits"], 1)
        self.assertEqual((self.root / "new").read_text(), "new content")
        self.assertTrue(self.call("cleanup_room_worktree", rid)["ok"])
        self.assertFalse(wt.exists())
