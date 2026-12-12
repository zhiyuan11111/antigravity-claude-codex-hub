"""Local panel text editor. Only existing, single-link regular files under the bound workspace."""
from __future__ import annotations

import codecs
import base64
import io
import zipfile
import hashlib
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
from typing import Any

_MAX_BYTES = 1024 * 1024
_SAVE_LOCK = threading.Lock()


class _Conflict(RuntimeError):
    pass


def _plain(info: os.stat_result) -> bool:
    return not (stat.S_ISLNK(info.st_mode) or
                getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _check_component(part: str) -> None:
    if (part.lower() in ("", ".", "..", ".git") or part.endswith((".", " "))
            or any(c in part for c in "/\\:\x00") or any(ord(c) < 32 for c in part)
            or (os.name == "nt" and Path(part).is_reserved())):
        raise ValueError("仅允许工作区内部普通路径，不能访问 Git 元数据、设备或路径别名。")


def _resolve(root: Path, name: str) -> Path:
    path = root
    if name:
        for component in name.split("/"):
            _check_component(component)
            path = path / component
            if not _plain(path.lstat()):
                raise ValueError("不支持符号链接、目录联接和其他重解析点。")
    if path.resolve(strict=True) != path or not path.is_relative_to(root):
        raise ValueError("路径不在当前工作区内。")
    return path


def _list(directory: Path, root: Path) -> list[dict[str, Any]]:
    if not directory.is_dir():
        raise ValueError("请选择工作区内的目录。")
    children = []
    with os.scandir(directory) as entries:
        for item in entries:
            try:
                _check_component(item.name)
                # Windows DirEntry.stat may report st_nlink=0 for ordinary files.
                info = os.lstat(item.path)
                folder = stat.S_ISDIR(info.st_mode)
                if not _plain(info) or not (folder or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
                    continue
            except (OSError, ValueError):
                continue
            children.append({"name": item.name, "path": Path(item.path).relative_to(root).as_posix(),
                             "isDirectory": folder})
    return sorted(children, key=lambda item: (not item["isDirectory"], item["name"].casefold()))


def _read(path: Path, limit: int = _MAX_BYTES) -> tuple[bytes, str, os.stat_result]:
    before = path.lstat()
    if not _plain(before) or not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise ValueError("仅能编辑普通文件，不支持链接、硬链接和特殊文件。")
    if before.st_size > limit:
        raise ValueError("文件超过允许的读取大小，请用本机编辑器打开。")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as fp:
        current = os.fstat(fp.fileno())
        if not os.path.samestat(before, current) or path.resolve(strict=True) != path:
            raise _Conflict("文件位置已变化，已中止操作。")
        data = fp.read(limit + 1)
    if len(data) > limit:
        raise ValueError("文件超过允许的读取大小，请用本机编辑器打开。")
    identity = (str(path), current.st_dev, current.st_ino, current.st_mtime_ns)
    return data, hashlib.sha256(repr(identity).encode() + data).hexdigest(), current


def _decode(data: bytes) -> tuple[str, str, bytes]:
    bom, encoding = b"", "utf-8"
    for prefix, codec in ((codecs.BOM_UTF32_LE, "utf-32-le"), (codecs.BOM_UTF32_BE, "utf-32-be"),
                          (codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le"),
                          (codecs.BOM_UTF16_BE, "utf-16-be")):
        if data.startswith(prefix):
            bom, encoding = prefix, codec
            break
    try:
        text = data[len(bom):].decode(encoding, errors="strict")
    except UnicodeError as exc:
        raise ValueError("编码无法安全识别。仅支持 UTF-8 和含 BOM 的 UTF-16/32 文本。") from exc
    if re.search(r"[\x00-\x08\x0b\x0e-\x1f\x7f]", text):
        raise ValueError("检测到二进制或控制字符，已阻止编辑。")
    return text, encoding, bom


def _with_endings(original: str, text: str) -> tuple[str, str]:
    endings = re.findall(r"\r\n?|\n", original)
    unique = set(endings)
    preferred = max(unique, key=lambda e: (endings.count(e), -endings.index(e))) if unique else "\n"
    style = {"\r\n": "CRLF", "\r": "CR", "\n": "LF"}[preferred]
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if len(unique) <= 1:
        return normalized.replace("\n", preferred), style
    # Keep each existing boundary intact. Inserting/deleting boundaries in mixed
    # files is ambiguous, so do not silently normalize the rest of the document.
    if normalized.count("\n") != len(endings):
        raise ValueError("原文件包含混合换行。为避免改写原格式，请用本机编辑器增删行。")
    boundaries = iter(endings)
    return re.sub("\n", lambda _: next(boundaries), normalized), "混合"


def _save(root: Path, name: str, path: Path, expected: str, info: os.stat_result, data: bytes) -> str:
    if len(data) > _MAX_BYTES:
        raise ValueError("保存后将超过 1 MiB 限制。")
    if not info.st_mode & stat.S_IWUSR:
        raise ValueError("文件为只读。")
    _resolve(root, name)
    fd, temp_path = tempfile.mkstemp(prefix=".hub-edit-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(data)
            fp.flush()
            os.fsync(fp.fileno())
        os.chmod(temp_path, stat.S_IMODE(info.st_mode))
        if _read(_resolve(root, name))[1] != expected:
            raise _Conflict("保存期间原文件已修改，已保留编辑草稿。")
        os.replace(temp_path, path)
    finally:
        Path(temp_path).unlink(missing_ok=True)
    actual, revision, _ = _read(_resolve(root, name))
    if actual != data:
        raise _Conflict("保存后文件再次变化，请保留草稿并重新读取。")
    return revision


_PREVIEW_MAX = 16 * _MAX_BYTES


def _search(root: Path, query: str):
    term = query.strip().casefold()
    if not term or len(term) > 180:
        raise ValueError("请输入 1–180 个字符的路径关键字。")
    todo, hits, scanned = [root], [], 0
    while todo and scanned < 25000:
        folder = todo.pop()
        try:
            _resolve(root, folder.relative_to(root).as_posix() if folder != root else "")
            entries = _list(folder, root)
        except (OSError, ValueError):
            continue
        for item in entries:
            scanned += 1
            if term in item["path"].casefold():
                hits.append(item)
                if len(hits) == 200:
                    return hits, True
            if item["isDirectory"] and item["name"] not in ("node_modules","__pycache__",".venv",".godot"):
                todo.append(root / item["path"])
    return hits, bool(todo)


def _preview(data, index=None):
    mime = ""
    if data.startswith(b"%PDF-"):
        mime = "application/pdf"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif data.startswith((b"GIF87a", b"GIF89a")):
        mime = "image/gif"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        mime = "image/webp"
    elif data[:2] == b"BM":
        mime = "image/bmp"
    if mime:
        return {"kind":"pdf" if mime=="application/pdf" else "image", "mime":mime,
                "dataUrl":"data:" + mime + ";base64," + base64.b64encode(data).decode("ascii")}
    if not data.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        if len(data) > _MAX_BYTES:
            raise ValueError("文本文件超过 1 MiB。")
        text, fmt, _ = _decode(data)
        return {"kind":"text","text":text,"encoding":fmt}
    if data.count(b"PK\x01\x02") > 10000:
        raise ValueError("压缩包条目过多。")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        info = archive.infolist()
        if index is None:
            return {"kind":"zip","truncated":len(info)>1000,
                    "entries":[{"name":z.filename,"index":i,"size":z.file_size,"compressedSize":z.compress_size,
                                "isDirectory":z.is_dir()} for i,z in enumerate(info[:1000])]}
        if type(index) is not int or not 0 <= index < min(len(info),1000):
            raise ValueError("无效的 ZIP 条目。")
        z = info[index]
        if (z.is_dir() or z.flag_bits & 1 or z.file_size > _PREVIEW_MAX
            or z.file_size > max(1,z.compress_size)*250 or stat.S_ISLNK(z.external_attr >> 16)
            or z.compress_type not in (zipfile.ZIP_STORED,zipfile.ZIP_DEFLATED)):
            raise ValueError("该条目是目录、链接、已加密、压缩比例过高或不支持的压缩格式。")
        # Member names are display-only and are never used as filesystem paths.
        with archive.open(z) as fp:
            content = fp.read(_PREVIEW_MAX+1)
        if len(content) > _PREVIEW_MAX or content.startswith(b"PK"):
            raise ValueError("不支持嵌套压缩包或超大文件。")
        return _preview(content)


def workspace_editor(cwd: str | Path, *, operation: str, path: str = "", text: str | None = None,
                     revision: str = "", workspace: str = "", archive_index=None, query: str = "") -> dict[str, Any]:
    """HTTP panel callers must bind cwd to their current room before invoking this helper."""
    try:
        if not isinstance(path, str) or (operation == "save" and not isinstance(text, str)):
            raise ValueError("文件路径和正文必须是字符串。")
        if not cwd or not Path(cwd).is_absolute():
            raise ValueError("请先为频道绑定绝对工作目录。")
        if (operation == "save" or workspace) and workspace != str(cwd):
            raise _Conflict("频道工作目录已切换，已中止操作。请保留草稿。")
        root = Path(os.path.abspath(cwd))
        if (not root.is_dir() or root.resolve(strict=True) != root or ".git" in [part.lower() for part in root.parts]
                or any(not _plain(p.lstat()) for p in (root, *root.parents))):
            raise ValueError("工作目录无效或包含符号链接、目录联接。")
        target = _resolve(root, path)
        result = {"ok": True, "workspace": str(cwd), "path": path}
        if operation == "search":
            entries, truncated = _search(root,query)
            return {**result,"entries":entries,"truncated":truncated}
        if operation == "preview":
            data, stamp, _ = _read(target, _PREVIEW_MAX)
            if archive_index is not None and stamp != revision:
                raise _Conflict("压缩包已变化，请重新打开。")
            try:
                return {**result,"revision":stamp, **_preview(data, archive_index)}
            except (zipfile.BadZipFile, EOFError, NotImplementedError) as exc:
                raise ValueError("无法读取该 ZIP 文件。") from exc
        if operation == "list":
            return {**result, "entries": _list(target, root)}
        if operation not in ("read", "save") or not path:
            raise ValueError("请选择要读取或保存的已有文件。")
        with _SAVE_LOCK:
            data, stamp, info = _read(target)
            if operation == "save" and (not revision or revision != stamp):
                raise _Conflict("文件已被其他程序修改，请保留当前草稿并重新读取。")
            original, encoding, bom = _decode(data)
            value, newline = _with_endings(original, (text or "") if operation == "save" else original)
            if operation == "save":
                encoded = bom + value.encode(encoding, errors="strict")
                _decode(encoded)
                if data != encoded:
                    stamp = _save(root, path, target, stamp, info, encoded)
            else:
                result["text"] = value
            return {**result, "revision": stamp, "encoding": encoding.upper() + (" BOM" if bom else ""),
                    "newline": newline}
    except _Conflict as exc:
        return {"ok": False, "conflict": True, "error": str(exc)}
    except FileNotFoundError:
        return {"ok": False, "conflict": operation == "save", "error": "文件或目录不存在，可能已移动。"}
    except (OSError, ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}
