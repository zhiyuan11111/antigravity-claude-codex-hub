"""No real projects or HTTP endpoints touched."""
import codecs
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
import unittest

from workspace_editor import workspace_editor


class WorkspaceEditorTests(unittest.TestCase):
    def setUp(self):
        self.area = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.area / "repo"
        self.root.mkdir()
        self.name = "中文 路径.txt"
        self.file = self.root / self.name
        self.file.write_bytes(b"original\n")

    def call(self, op="read", **kwargs):
        kwargs.setdefault("workspace", str(self.root))
        kwargs.setdefault("path", "" if op == "list" else self.name)
        return workspace_editor(self.root, operation=op, **kwargs)

    def test_listing_and_path_boundaries(self):
        (self.root / ".git").mkdir()
        (self.root / "sub").mkdir()
        outside = self.area / "private"
        outside.write_bytes(b"secret")
        os.link(outside, self.root / "hard-link")
        result = self.call("list")
        self.assertEqual([item["name"] for item in result["entries"]], ["sub", self.name])
        for path in ["../private", ".git/config", "hard-link", "/absolute", "x/y/../a", str(outside),
                     "file:stream", "x\\..\\y"]:
            self.assertFalse(self.call(path=path)["ok"])
        try:
            (self.root / "link").symlink_to(outside)
        except OSError:
            pass
        else:
            self.assertFalse(self.call(path="link")["ok"])
        self.assertEqual(outside.read_bytes(), b"secret")

    def test_encoding_and_line_ending_preservation(self):
        for encoding, bom in (("utf-8", b""), ("utf-8", codecs.BOM_UTF8), ("utf-16-le", codecs.BOM_UTF16_LE),
                              ("utf-16-be", codecs.BOM_UTF16_BE), ("utf-32-le", codecs.BOM_UTF32_LE)):
            self.file.write_bytes(bom + "初始\r\n下一行\r\n".encode(encoding))
            old = self.call()
            self.assertEqual(old["newline"], "CRLF")
            saved = self.call("save", revision=old["revision"], text="已修改\n下一行\n")
            self.assertTrue(saved["ok"], saved)
            self.assertEqual(self.file.read_bytes(), bom + "已修改\r\n下一行\r\n".encode(encoding))
            self.assertEqual(saved["revision"], self.call()["revision"])
        self.file.write_bytes(b"first\r\nsecond\n")
        value = self.call()
        self.assertTrue(self.call("save", revision=value["revision"], text="new\nsecond\n")["ok"])
        self.assertEqual(self.file.read_bytes(), b"new\r\nsecond\n")

    def test_editor_rejects_binary_unknown_encoding_and_large_files(self):
        for data in (b"abc\0xyz", b"\xff\xff", b"x" * (1024 * 1024 + 1)):
            self.file.write_bytes(data)
            self.assertFalse(self.call()["ok"])
            self.assertEqual(data, self.file.read_bytes())

    def test_changed_cwd_or_overlapping_saves_never_overwrite(self):
        old = self.call()
        for workspace in ("", str(self.area)):
            self.assertTrue(self.call("save", workspace=workspace, revision=old["revision"], text="bad")["conflict"])
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda s: self.call("save", text=s, revision=old["revision"]), ("one", "two")))
        self.assertEqual(sum(result["ok"] for result in results), 1)
        self.assertEqual(sum(bool(result.get("conflict")) for result in results), 1)
        self.assertIn(self.file.read_text(), ("one", "two"))
        newer = self.call()
        self.file.write_bytes(b"external")
        self.assertTrue(self.call("save", text="ours", revision=newer["revision"])["conflict"])
        self.assertEqual(self.file.read_bytes(), b"external")
