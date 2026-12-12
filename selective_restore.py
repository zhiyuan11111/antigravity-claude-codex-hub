"""Single-file restore to a room checkpoint, independent of messages and staging."""
from __future__ import annotations

from contextlib import closing
import hashlib
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any

import git_checkpoint_service as git
from git_review import _confirm
from workspace_editor import _SAVE_LOCK, _read, _resolve


def _bound(hub, room_id: str, cid: str) -> tuple[dict, dict]:
    room = hub.get_room(room_id)
    cp = hub.get_checkpoint(cid, room_id)
    if not room or not cp or git.checkpoint_binding_error(room, cp):
        raise ValueError("频道、仓库、工作目录或分支与所选快照不一致。")
    expected = f"{git.CHECKPOINT_REF_PREFIX}/{git._safe_slug(room_id, 20)}/{cid}"
    if (not cp["branch"] or cp["branch"] == "HEAD" or not re.fullmatch(r"[\w-]+", cid)
            or cp["gitRef"] != expected
            or git._git_output(Path(cp["cwd"]), "rev-parse", "--verify", expected).strip() != cp["commitSha"]):
        raise ValueError("快照引用已变更或分支绑定无效。")
    return room, cp


def _idle(hub, rid: str) -> None:
    # HTTP/MCP handler owns the maintenance lease. Re-check before the file write.
    with closing(hub._connect()) as conn:
        hub._require_idle(conn, rid)


def _current_tree(root: Path, env: dict) -> str:
    git._git_output(root, "read-tree", "HEAD", env=env)
    git._git_output(root, "add", "-A", env=env)
    return git._git_output(root, "write-tree", env=env).strip()


def _file_state(root: Path, name: str) -> str:
    git._check_path(name)
    # Check every existing component. Do not restore through links or aliases.
    parents = name.split("/")[:-1]
    for i in range(1, len(parents) + 1):
        parent = "/".join(parents[:i])
        if not (root / parent).exists() and not (root / parent).is_symlink():
            break
        if not _resolve(root, parent).is_dir():
            raise ValueError("原文件的父路径已不是目录。")
    path = root / name
    if path.exists() or path.is_symlink():
        raw, stamp, _ = _read(_resolve(root, name))
        if b"\0" in raw:
            raise ValueError("选择性恢复仅支持普通文本文件。")
        raw.decode("utf-8", errors="strict")
        return stamp
    return "absent"


def _entry(root: Path, tree: str, name: str) -> str:
    row = git._git_output(root, "ls-tree", "-z", tree, "--", name)
    if not row:
        return ""
    if (not row.startswith(("100644 blob ", "100755 blob ")) or row.count("\x00") != 1
            or row.split("\t", 1)[1] != name + "\0"):
        raise ValueError("仅可恢复单个普通文件，不支持目录、链接或子模块。")
    blob = row.split("\t", 1)[0].split(" ")[2]
    if int(git._git_output(root, "cat-file", "-s", blob)) > 1024 * 1024:
        raise ValueError("文件超过 1 MiB 安全预览限制。")
    return blob


def _restore(hub, rid: str, args: dict, env: dict) -> dict:
    op, cid = args.get("operation"), str(args.get("checkpointId") or "")
    if op == "list":
        return {"checkpoints": [{k: cp[k] for k in ("id", "label", "createdAtMs", "branch", "msgSeq")}
                                for cp in hub.list_checkpoints(rid, limit=80)]}
    if op not in {"files", "preview", "apply"}:
        raise ValueError("无效的文件恢复操作。")
    _idle(hub, rid)
    room, cp = _bound(hub, rid, cid)
    root = Path(cp["cwd"]).resolve()
    target = cp["commitSha"]
    current = _current_tree(root, env)
    if op == "files":
        files = git._review_diff(root, [current, target])["files"]
        return {"files": [f for f in files if (root / f["path"]).is_relative_to(Path(room["cwd"]).resolve())]}
    name = args.get("path")
    git._check_path(name)
    if not (root / name).is_relative_to(Path(room["cwd"]).resolve()):
        raise ValueError("文件不在当前频道的工作目录内。")
    stamp = _file_state(root, name)
    before = _entry(root, current, name)
    after = _entry(root, target, name)
    if bool(before) != (stamp != "absent"):
        raise ValueError("文件未纳入安全备份或已变化，无法继续。")
    diff = git._git_output(root, "diff", "--no-ext-diff", "--no-textconv", "--no-color",
                           "--no-renames", current, target, "--", name)
    if not diff:
        raise ValueError("该文件与快照一致，无需恢复。")
    if len(diff) > 180000 or "\ufffd" in diff or re.search(r"(?m)^Binary files ", diff):
        raise ValueError("无法完整显示文本差异，已阻止选择性恢复。")
    sequence = hub.get_room_max_seq(rid)
    signature = (rid, room["cwd"], cp["branch"], cid, target, current, git.get_head_commit(root),
                 sequence, name, stamp, diff)
    fingerprint = hashlib.sha256(repr(signature).encode()).digest()
    token = _confirm(fingerprint, op == "preview", str(args.get("token") or ""))
    if op == "preview":
        return {"preview": True, "path": name, "branch": cp["branch"], "diff": diff, "remove": not after,
                "token": token, "label": cp["label"]}

    backup = git.create_git_checkpoint(room["cwd"], rid, label="选择性恢复前备份")
    if (not backup.get("ok") or backup.get("roomId") != rid or backup.get("branch") != cp["branch"]
            or backup.get("repoRoot") != cp["cwd"] or not backup.get("commitSha")
            or not backup.get("id") or not backup.get("gitRef")
            or git._git_output(root, "rev-parse", "--verify", backup["gitRef"] + "^{tree}").strip() != current):
        raise ValueError("恢复前备份失败或工作区已变化，未写入文件。")
    hub.add_checkpoint(cp_id=backup["id"], room_id=rid, msg_seq=sequence, sender="system",
                       label="选择性恢复前备份", cwd=backup["repoRoot"], workspace_cwd=backup["workspaceCwd"],
                       git_ref=backup["gitRef"], commit_sha=backup["commitSha"], head_sha=backup["headSha"],
                       branch=backup["branch"], summary=backup["summary"], created_at_ms=backup["createdAtMs"])
    _bound(hub, rid, backup["id"])
    _bound(hub, rid, cid)
    _idle(hub, rid)
    if hub.get_room_max_seq(rid) != sequence or _file_state(root, name) != stamp:
        raise ValueError("保存备份时频道或文件已变化，请重新预览。")
    try:
        if after:
            git._git_output(root, "read-tree", target, env=env)
            git._git_output(root, "checkout-index", "--force", "--", name, env=env)
        else:
            (root / name).unlink()
        if _entry(root, _current_tree(root, env), name) != after:
            raise ValueError("还原后文件校验失败。")
    except Exception as exc:
        raise ValueError(f"未能确认还原成功，请检查文件并保留备份 {backup['id']}。") from exc
    return {"preview": False, "path": name, "removed": not after, "backupId": backup["id"]}


def selective_restore(hub, rid: str, args: dict[str, Any]) -> dict:
    try:
        with _SAVE_LOCK, tempfile.TemporaryDirectory(prefix="hub_select_") as tmp:
            return {"ok": True, **_restore(hub, rid, args, {"GIT_INDEX_FILE": str(Path(tmp) / "idx")})}
    except UnicodeError:
        return {"ok": False, "error": "仅支持可完整预览的 UTF-8 普通文本文件。"}
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": str(exc)}
