#!/usr/bin/env python3
"""Git Checkpoint (Time-Machine Rollback), Inline Diff, 1-Click Commit, and Per-Tab Worktree service.

Inspired by T3 Code's checkpoint & diff workflow, implemented cleanly in zero-dependency Python:
- Hidden Git refs (`refs/hub-checkpoints/<room>/<cp_id>`) using a temporary `GIT_INDEX_FILE`
  so the user's real Git index, staging area, branches, and `git log` are NEVER polluted.
- Dual-mode rollback: conversation-only rewind OR full workspace restore (always creating a
  `pre_rollback` safety snapshot first so even a rollback can be undone).
- Inline unified diff viewer, 1-click commit, and per-tab isolated Git worktrees.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any, Callable
import uuid

from swarm_worktree import (
    create_bound_worktree,
    _run_git,
    _safe_slug,
    get_head_commit,
    integrate_worktree,
    remove_worktree,
    resolve_git_root,
    validate_worktree,
)

CHECKPOINT_REF_PREFIX = "refs/hub-checkpoints"
MAX_DIFF_CHARS = 64_000


def _now_ms() -> int:
    return int(time.time() * 1000)


def _run_git_env(
    cwd: Path,
    args: list[str],
    *,
    env_extra: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> tuple[int, str, str]:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "env": env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(["git", *args], **kwargs)
    return proc.returncode, (proc.stdout or ""), (proc.stderr or "")


def _service_identity(actor: str) -> dict[str, str]:
    return {f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER")
            for key, value in (("NAME", f"MultiAIHub {actor}"), ("EMAIL", f"{actor}@multiaihub.invalid"))}


def _current_branch(repo_root: Path) -> str:
    rc, out, _ = _run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
    return out.strip() if rc == 0 else ""


def _detect_worktree_info(cwd: str | Path) -> dict[str, Any]:
    """Detect whether `cwd` is inside a Git repository and whether it is a linked worktree."""
    repo_root = resolve_git_root(cwd)
    if repo_root is None:
        return {
            "isGitRepo": False,
            "repoRoot": "",
            "branch": "",
            "headSha": "",
            "isWorktree": False,
            "mainRepoRoot": "",
        }
    branch = _current_branch(repo_root)
    head_sha = get_head_commit(repo_root)
    git_dot = repo_root / ".git"
    is_wt = git_dot.is_file()
    main_root = str(repo_root)
    if is_wt:
        rc, common_dir, _ = _run_git(repo_root, ["rev-parse", "--git-common-dir"])
        if rc == 0 and common_dir:
            cd = Path(common_dir)
            if not cd.is_absolute():
                cd = (repo_root / cd).resolve()
            if cd.name == ".git":
                main_root = str(cd.parent)
    return {
        "isGitRepo": True,
        "repoRoot": str(repo_root),
        "branch": branch,
        "headSha": head_sha,
        "isWorktree": is_wt,
        "mainRepoRoot": main_root,
    }


# ── Hidden Git Checkpoints (Zero Pollution) ───────────────────────────────────


def create_git_checkpoint(
    cwd: str | Path,
    room_id: str,
    *,
    label: str = "",
    cp_id: str = "",
) -> dict[str, Any]:
    """Capture a working-tree snapshot into a hidden ref `refs/hub-checkpoints/<room>/<id>`."""
    info = _detect_worktree_info(cwd)
    if not info["isGitRepo"]:
        return {"ok": False, "isGitRepo": False, "error": "当前工作目录不是 Git 仓库"}
    repo_root = Path(info["repoRoot"])
    head_sha = info["headSha"]
    if not head_sha:
        return {"ok": False, "isGitRepo": True, "error": "仓库尚无初始提交，无法创建快照"}

    cid = cp_id or f"cp_{uuid.uuid4().hex[:10]}"
    room_slug = _safe_slug(room_id, 20)
    ref_name = f"{CHECKPOINT_REF_PREFIX}/{room_slug}/{cid}"

    fd, tmp_index_path = tempfile.mkstemp(prefix="hub_cp_idx_", suffix=".idx")
    os.close(fd)
    # Must remove empty file first so git creates a valid fresh index
    try:
        os.unlink(tmp_index_path)
    except OSError:
        pass

    # Hidden snapshots are service records. Do not depend on or edit the
    # user's repository/global author configuration.
    env_extra = {"GIT_INDEX_FILE": tmp_index_path, **_service_identity("checkpoint")}
    try:
        rc1, _, err1 = _run_git_env(repo_root, ["read-tree", head_sha], env_extra=env_extra, timeout=20.0)
        if rc1 != 0:
            return {"ok": False, "error": f"read-tree 失败: {err1.strip()}"}

        rc2, _, err2 = _run_git_env(repo_root, ["add", "-A"], env_extra=env_extra, timeout=45.0)
        if rc2 != 0:
            return {"ok": False, "error": f"临时索引快照失败: {err2.strip()}"}

        rc3, tree_out, err3 = _run_git_env(repo_root, ["write-tree"], env_extra=env_extra, timeout=30.0)
        tree_sha = tree_out.strip()
        if rc3 != 0 or not tree_sha:
            return {"ok": False, "error": f"write-tree 失败: {err3.strip()}"}

        msg = f"hub-checkpoint ({room_id}): {label or cid}"
        rc4, commit_out, err4 = _run_git_env(
            repo_root,
            ["commit-tree", tree_sha, "-p", head_sha, "-m", msg],
            env_extra=env_extra,
            timeout=20.0,
        )
        commit_sha = commit_out.strip()
        if rc4 != 0 or not commit_sha:
            return {"ok": False, "error": f"commit-tree 失败: {err4.strip()}"}

        rc5, _, err5 = _run_git(repo_root, ["update-ref", ref_name, commit_sha, ""], timeout=10.0)
        if rc5 != 0:
            return {"ok": False, "error": f"update-ref 失败: {err5.strip()}"}

        rc, stat_out, _ = _run_git(repo_root, ["diff", "--shortstat", head_sha, commit_sha], timeout=15.0)
        summary = (stat_out.strip() or "工作区与 HEAD 一致（干净快照）") if rc == 0 else "快照已创建，变更统计不可用"
        return {
            "ok": True,
            "isGitRepo": True,
            "id": cid,
            "roomId": room_id,
            "repoRoot": str(repo_root),
            "workspaceCwd": str(Path(cwd).resolve()),
            "gitRef": ref_name,
            "commitSha": commit_sha,
            "headSha": head_sha,
            "branch": info["branch"],
            "summary": summary,
            "createdAtMs": _now_ms(),
        }
    finally:
        try:
            if os.path.exists(tmp_index_path):
                os.unlink(tmp_index_path)
        except OSError:
            pass


def checkpoint_binding_error(room: dict[str, Any], checkpoint: dict[str, Any]) -> str:
    """Older checkpoints only captured the repository root, not a nested workspace."""
    if not room.get("id") or checkpoint.get("roomId") != room["id"]:
        return "快照不属于当前频道。"
    cwd = room.get("cwd")
    root = checkpoint.get("cwd")
    if not cwd or not root or not Path(cwd).is_dir():
        return "频道工作区或快照仓库路径无效。"
    if Path(cwd).resolve() != Path(checkpoint.get("workspaceCwd") or root).resolve():
        return "快照与当前频道的工作目录不一致，请切回原工作目录。"
    info = _detect_worktree_info(cwd)
    if not info["isGitRepo"] or Path(info["repoRoot"]).resolve() != Path(root).resolve():
        return "快照与当前频道的 Git 仓库根目录不一致。"
    if checkpoint.get("branch") and checkpoint["branch"] != info["branch"]:
        return "当前分支与快照分支不一致。"
    if room.get("worktreeBranch") or room.get("worktreeBaseRepo"):
        if (not info["isWorktree"] or info["branch"] != room.get("worktreeBranch")
                or not room.get("worktreeBaseRepo")
                or Path(room["worktreeBaseRepo"]).resolve() != Path(info["mainRepoRoot"]).resolve()):
            return "频道绑定的独立工作区已变更。"
    return ""


def _restore_tree(repo_root: Path, backup_sha: str, target_sha: str) -> None:
    """Use Git's two-tree checkout with a private index, preserving the real staging area."""
    with tempfile.TemporaryDirectory(prefix="hub_rb_") as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "restore.idx")}

        def git(*args: str) -> str:
            rc, out, err = _run_git_env(repo_root, list(args), env_extra=env, timeout=60.0)
            # Some Git versions only warn when an old file could not be unlinked.
            if rc or (args[:3] == ("read-tree", "-m", "-u") and err.strip()):
                raise RuntimeError(f"git {args[0]} 失败：{err.strip() or out.strip() or rc}")
            return out if "-z" in args else out.strip()

        def verify(commit: str, message: str) -> None:
            git("read-tree", commit)
            git("add", "-A")
            expected = git("rev-parse", "--verify", f"{commit}^{{tree}}")
            if not expected or git("write-tree") != expected:
                raise RuntimeError(message)

        verify(backup_sha, "备份后工作区又有变更，已中止回滚。")
        # read-tree may silently overwrite ignored files that were absent from the backup.
        added = git("diff", "--name-only", "--no-renames", "--diff-filter=A", "-z", backup_sha, target_sha, "--")
        if added:
            extras = git("ls-files", "--others", "--directory", "--no-empty-directory", "-z")
            unbacked = {Path(path) for path in extras.split("\0") if path}
            ancestors = {parent for path in unbacked for parent in path.parents}
            for path in (Path(p) for p in added.split("\0") if p):
                if path in unbacked or path in ancestors or any(parent in unbacked for parent in path.parents):
                    raise RuntimeError(f"目标路径与未备份的文件或目录冲突：{path}")
        git("read-tree", "-m", "-u", backup_sha, target_sha)
        env["GIT_INDEX_FILE"] = str(Path(tmp) / "verify.idx")
        verify(target_sha, "还原后文件树与目标快照不一致。")


def restore_git_checkpoint(
    cwd: str | Path,
    room_id: str,
    git_ref: str,
    *,
    commit_sha: str = "",
    on_backup: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Safely restore workspace files to a checkpoint ref (saving a pre-rollback backup first)."""
    info = _detect_worktree_info(cwd)
    if not info["isGitRepo"]:
        return {"ok": False, "error": "当前工作目录不是 Git 仓库"}
    repo_root = Path(info["repoRoot"])
    target_ref = (git_ref or "").strip()
    prefix = f"{CHECKPOINT_REF_PREFIX}/{_safe_slug(room_id, 20)}/"
    if not target_ref.startswith(prefix) or not re.fullmatch(r"[a-zA-Z0-9_-]+", target_ref[len(prefix):]):
        return {"ok": False, "error": "快照引用不属于当前频道。"}

    rc_v, resolved_sha, err_v = _run_git(repo_root, ["rev-parse", "--verify", f"{target_ref}^{{commit}}"])
    if rc_v != 0 or not resolved_sha:
        return {"ok": False, "error": f"快照已不存在或不可访问：{err_v or target_ref}"}
    if not commit_sha or resolved_sha != commit_sha:
        return {"ok": False, "error": "快照提交与记录不符，已中止回滚。"}

    try:
        backup = create_git_checkpoint(
            cwd, room_id, label=f"回滚前自动备份 ({target_ref.split('/')[-1]})",
            cp_id=f"pre_rb_{uuid.uuid4().hex[:10]}",
        )
        if not backup.get("ok") or not all(backup.get(k) for k in ("id", "gitRef", "commitSha")):
            raise RuntimeError(backup.get("error") or "备份快照不完整")
        if backup.get("roomId") != room_id or backup.get("repoRoot") != str(repo_root):
            raise RuntimeError("备份与当前频道工作区不一致")
        rc, saved_sha, err = _run_git(repo_root, ["rev-parse", "--verify", f"{backup['gitRef']}^{{commit}}"])
        if rc or saved_sha != backup["commitSha"]:
            raise RuntimeError(f"备份引用校验失败：{err}")
    except Exception as exc:
        return {"ok": False, "backupCheckpoint": None, "error": f"回滚前备份失败，已中止回滚：{exc}"}

    if on_backup:
        try:
            on_backup(backup)
        except Exception as exc:
            return {
                "ok": False, "backupCheckpoint": backup,
                "error": f"备份登记失败，已中止回滚：{exc}。Git 备份保留在 {backup['gitRef']}。",
            }

    try:
        rc, removed, err = _run_git(repo_root, [
            "diff", "--no-renames", "--name-only", "--diff-filter=D", "-z", backup["commitSha"], resolved_sha, "--",
        ])
        if rc:
            raise RuntimeError(f"读取待清理文件失败：{err}")
        _restore_tree(repo_root, backup["commitSha"], resolved_sha)
    except Exception as exc:
        return {
            "ok": False, "backupCheckpoint": backup,
            "error": f"还原失败，部分文件可能已改变。已保留回滚前备份 {backup['id']}。{exc}",
        }

    return {
        "ok": True,
        "restoredRef": target_ref,
        "restoredSha": resolved_sha,
        "removedExtraFiles": removed.count("\x00"),
        "backupCheckpoint": backup,
    }


# ── Inline Diff Reviewer & 1-Click Commit ─────────────────────────────────────


def _git_output(root: Path, *args: str, env: dict[str, str] | None = None) -> str:
    rc, out, err = _run_git_env(root, ["--literal-pathspecs", "-c", "core.quotepath=false", *args],
                                env_extra=env)
    if rc:
        raise RuntimeError(err.strip() or f"git {args[0]} 失败")
    return out


def _check_path(path: str) -> None:
    if (not isinstance(path, str) or not path or "\x00" in path or Path(path).anchor
            or any(p.lower() in ("", ".", "..", ".git") for p in path.split("/"))
            or (os.name == "nt" and ("\\" in path or ":" in path))):
        raise ValueError("拒绝访问无效路径或仓库外文件。")


def _status_paths(root: Path) -> dict[str, str]:
    # Avoid quoted, whitespace-stripped or ambiguous rename paths. A rename is two
    # independently selectable changes; commit both ends to preserve the rename.
    raw = _git_output(root, "status", "--porcelain=v1", "--no-renames", "-uall", "-z",
                      env={"GIT_OPTIONAL_LOCKS": "0"})
    return {record[3:]: record[:2] for record in raw.split("\0") if record}


def _review_diff(root: Path, revisions: list[str], path: str = "", *,
                 workspace: bool = False, head: str = "") -> dict[str, Any]:
    """Compare immutable trees or the net working copy, never the sum of two diffs."""
    if path:
        _check_path(path)
    flags = ["diff", "--no-ext-diff", "--no-color", "--no-textconv", "--no-renames"]
    paths = _status_paths(root) if workspace else {}
    with tempfile.TemporaryDirectory(prefix="hub_review_") as tmp:
        env = None
        if len(revisions) == 1 and (not workspace or not head or
                                    (paths.get(path) == "??" if path else "??" in paths.values())):
            # Intent-to-add makes untracked files visible to diff, including a file
            # already present in an older checkpoint. Leave the real index alone.
            env = {"GIT_INDEX_FILE": str(Path(tmp) / "review.idx")}
            if head:
                _git_output(root, "read-tree", head, env=env)
            _git_output(root, "add", "--intent-to-add", "-A", env=env)
        if path:
            text = _git_output(root, *flags, *revisions, "--", path, env=env)
            truncated = len(text) > MAX_DIFF_CHARS
            if truncated:
                text = text[:MAX_DIFF_CHARS] + "\n…（差异超过 64,000 字符，已截断）"
            return {"ok": True, "path": path, "diff": text or "(无文本差异或文件未变更)", "truncated": truncated}
        if not workspace:
            names = _git_output(root, *flags, "--name-status", "-z", *revisions, "--", env=env).split("\0")
            paths = {p: " " + code for code, p in zip(names[::2], names[1::2])}
        counts = _git_output(root, *flags, "--numstat", "-z", *revisions, "--", env=env)
    stats = {}
    for record in counts.split("\0"):
        if record:
            a, d, name = record.split("\t", 2)
            stats[name] = (int(a) if a.isdigit() else 0, int(d) if d.isdigit() else 0)
    files = []
    for name, xy in paths.items():
        add, delete = stats.get(name, (0, 0))
        files.append({"path": name, "status": xy.strip()[-1] if xy != "??" else xy,
                      "xy": xy, "staged": xy[0] not in " ?", "untracked": xy == "??",
                      "added": add, "deleted": delete, "netChanged": name in stats})
    return {"ok": True, "files": files, "fileCount": len(files),
            "totalAdded": sum(f["added"] for f in files), "totalDeleted": sum(f["deleted"] for f in files)}


def _empty_tree(root: Path) -> str:
    return _git_output(root, "hash-object", "-t", "tree", "--stdin").strip()


def get_git_status_and_summary(cwd: str | Path) -> dict[str, Any]:
    info = _detect_worktree_info(cwd)
    if not info["isGitRepo"]:
        return {**info, "ok": True, "cwd": str(cwd or ""), "files": [], "fileCount": 0,
                "totalAdded": 0, "totalDeleted": 0}
    root = Path(info["repoRoot"])
    head = info["headSha"]
    try:
        diff = _review_diff(root, [head or _empty_tree(root)], workspace=True, head=head)
        branches = _git_output(root, "for-each-ref", "--format=%(refname:strip=2)", "refs/heads").splitlines()
        commits = _git_output(root, "log", "-n", "50", "--format=%H %s", "--").splitlines() if head else []
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        return {**info, "ok": False, "error": str(exc)}
    ahead = 0
    if info["isWorktree"] and info["branch"] and info["mainRepoRoot"]:
        rc, out, _ = _run_git(Path(info["mainRepoRoot"]), ["rev-list", "--count", f"HEAD..refs/heads/{info['branch']}", "--"])
        if not rc and out.isdigit():
            ahead = int(out)
    return {**info, **diff, "headSha": head[:10], "aheadCount": ahead, "branches": branches, "recentCommits": commits}


def get_git_file_diff(cwd: str | Path, rel_path: str) -> dict[str, Any]:
    root = resolve_git_root(cwd)
    if root is None:
        return {"ok": False, "error": "当前目录不是 Git 仓库"}
    try:
        _check_path(rel_path)
        head = get_head_commit(root)
        return _review_diff(root, [head or _empty_tree(root)], rel_path, workspace=True, head=head)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": str(exc)}


def _worker_tree(room: dict[str, Any], member: dict[str, Any]) -> dict[str, Any]:
    rid, name = room["id"], member["name"]
    if (not rid or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,23}", name)
            or member.get("roomId") != rid or member.get("workspaceMode") != "share"):
        raise ValueError("只能提交本频道执行员绑定的独立工作树。")
    if any(os.environ.get(k) for k in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE", "GIT_COMMON_DIR")):
        raise ValueError("当前进程覆盖了 Git 工作目录或索引路径，已停止提交。")
    wt = Path(member["workspacePath"])
    branch = member["workspaceBranch"]

    bound = validate_worktree(room["cwd"], wt, branch, room_id=rid, member_name=name)
    if bound.get("baseCommit") != member.get("baseCommit") or not branch.startswith("swarm/"):
        raise ValueError("工作树基线或分支不符。")
    return bound


def worker_change_report(room: dict[str, Any], member: dict[str, Any]) -> dict[str, Any]:
    """Read-only handoff inspection. Never run git add, issue an approval or create a lock."""
    bound = _worker_tree(room, member)
    wt = Path(bound["workspacePath"])
    paths = _status_paths(wt)
    if get_head_commit(wt) != bound["headSha"]:
        raise ValueError("分支在读取期间已变化，请重新核对。")
    return {"branch": bound["branch"], "headSha": bound["headSha"], "dirtyCount": len(paths),
            "files": [paths[p].strip() + "  " + p for p in sorted(paths)[:40]],
            "hasStagedOrConflicts": any(s not in (" M", " D", "??") for s in paths.values())}


def worker_commit(room: dict[str, Any], member: dict[str, Any], owned: list[str], *,
                  expected: str = "", message: str = "", manifest: list[str] | None = None,
                  authorize: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Use a private index. Writes require either a confirmed preview or a live turn's exact manifest."""
    if (authorize is None) != (manifest is None) or (authorize is not None and expected):
        raise ValueError("提交授权方式不一致。")
    bound = _worker_tree(room, member)
    rid, name, branch = room["id"], member["name"], bound["branch"]
    wt = Path(bound["workspacePath"])
    head = bound["headSha"]
    gitdir = Path(bound["gitDir"])
    index = gitdir / "index"
    lock = gitdir / "index.lock"
    if lock.exists() or any((gitdir / f).exists() for f in (
            "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer")):
        raise ValueError("工作树已有 Git 操作进行中，请先完成原操作。")
    if not index.is_file() or index.is_symlink():
        raise ValueError("当前工作树的 Git 索引无效。")
    original_stat = index.stat()
    original = index.read_bytes()
    paths = _status_paths(wt)
    if not paths:
        raise ValueError("工作树没有待提交变更。")
    if any(status not in (" M", " D", "??") for status in paths.values()):
        raise ValueError("存在暂存、冲突或特殊文件，请先在原工作树核对。协同台不会覆盖现有暂存。")
    files = sorted(paths)
    if manifest is not None and sorted(manifest) != files:
        raise ValueError("交付清单与实际变更文件不一致，请手动核对。")
    for rel in files:
        _check_path(rel)
        f = wt / rel
        if (not f.resolve().is_relative_to(wt.resolve()) or f.is_symlink()
                or (paths[rel] != " D" and not f.is_file()) or any(ord(ch) < 32 for ch in rel)):
            raise ValueError(f"不支持该工作树路径：{rel!r}")
        if owned and not any(rel == p or rel.startswith(p + "/") for p in owned):
            raise ValueError(f"文件不在本成员的独占范围内：{rel}")

    with tempfile.TemporaryDirectory(prefix="hub_worker_") as tmp:
        staged = Path(tmp) / "index"
        spec = Path(tmp) / "paths"
        staged.write_bytes(original)
        # Preserve Git's racy-clean cutoff. A new mtime on the copied index can make Git
        # overlook same-size writes within the checkout second on Windows.
        os.utime(staged, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        env = {"GIT_INDEX_FILE": str(staged), **_service_identity(name)}
        spec.write_bytes(("\0".join(files) + "\0").encode("utf8"))
        _git_output(wt, "add", "--pathspec-from-file=" + str(spec), "--pathspec-file-nul", env=env)
        tree = _git_output(wt, "write-tree", env=env).strip()
        changed = _git_output(wt, "diff", "--cached", "--name-only", "--no-renames", "-z", head, "--", env=env)
        if sorted(p for p in changed.split("\0") if p) != files:
            raise ValueError("实际变更与待提交清单不一致，请重新检查。")
        proof = [rid, name, member["createdAtMs"], str(wt.resolve()), branch, head, tree, files]
        digest = hashlib.sha256(json.dumps(proof).encode()).hexdigest()
        if authorize is None and not expected:
            return {"ok": True, "branch": branch, "headSha": head, "previewId": digest,
                    "files": [paths[f].strip() + "  " + f for f in files]}
        if authorize is None and expected != digest:
            raise ValueError("文件、成员或版本已变更，请重新预览并确认。")
        if not message.strip() or "\0" in message:
            raise ValueError("请填写提交说明。")

        # Keep ordinary Git hooks and the real branch. Protect the live index
        # while Git commits from the private one. Never remove another lock.
        reservation = lock.open("xb")
        try:
            with reservation:
                if _worker_tree(room, member) != bound or index.read_bytes() != original:
                    raise ValueError("工作树或索引在确认期间发生变化。")
                if authorize is not None:
                    rc, _, _ = _run_git_env(wt, ["diff", "--no-ext-diff", "--quiet", "--"], env_extra=env)
                    if rc or _status_paths(wt) != paths:
                        raise ValueError("文件在准备提交时有变化，请手动核对。")
                    # Only the actual write and receipt need the channel transaction.
                    authorize(head)
                _git_output(wt, "commit", "-m", message.strip(), env=env)
                sha, _, actual = _git_output(wt, "show", "-s", "--format=%H %P %T", "HEAD").strip().partition(" ")
                if not sha or sha == head:
                    raise RuntimeError("未检测到新的工作树提交，请检查 Git 日志。")
                with staged.open("rb") as prepared:
                    shutil.copyfileobj(prepared, reservation)
                reservation.flush()
                os.fsync(reservation.fileno())
            os.replace(lock, index)
        except BaseException:
            lock.unlink(missing_ok=True)
            raise
        if actual != f"{head} {tree}" or _status_paths(wt):
            raise RuntimeError(f"已产生提交 {sha[:12]}，但内容或工作树有额外变动，请核对后再交验。")
        return {"ok": True, "branch": branch, "commitSha": sha, "fileCount": len(files)}


def commit_git_changes(cwd: str | Path, message: str, *, files: list[str] | None = None) -> dict[str, Any]:
    """An explicit selection must never pick up unrelated staged or newly created files."""
    info = _detect_worktree_info(cwd)
    if not info["isGitRepo"]:
        return {"ok": False, "error": "当前目录不是 Git 仓库"}
    msg = str(message or "").strip()
    if not msg:
        return {"ok": False, "error": "提交信息不能为空"}
    root = Path(info["repoRoot"])
    try:
        changed = _status_paths(root)
        if files is None:
            files = list(changed)
        if not isinstance(files, list) or not files:
            raise ValueError("没有选择任何变更文件。")
        for path in files:
            _check_path(path)
            if path not in changed:
                raise ValueError(f"提交范围已变化，请刷新后重新确认：{path}")
        with tempfile.TemporaryDirectory(prefix="hub_commit_") as tmp:
            # NUL pathspec files handle spaces, newlines, non-ASCII and long argument lists.
            spec = Path(tmp) / "paths"
            flags = ["--pathspec-from-file=" + str(spec), "--pathspec-file-nul"]
            new = [p for p in files if changed[p] == "??"]
            if new:
                spec.write_bytes(("\0".join(new) + "\0").encode("utf-8"))
                _git_output(root, "add", "--intent-to-add", *flags)
            spec.write_bytes(("\0".join(files) + "\0").encode("utf-8"))
            output = _git_output(root, "commit", "--only", "-m", msg, *flags)
        return {"ok": True, "commitSha": get_head_commit(root)[:10], "output": output, "branch": info["branch"]}
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": str(exc)}


# ── Per-Tab Isolated Git Worktree ─────────────────────────────────────────────


def create_tab_worktree(
    repo_cwd: str | Path,
    room_id: str,
    base_dir: Path,
    *,
    label: str = "",
) -> dict[str, Any]:
    """Create an isolated Git worktree for a regular Hub chat tab (branch `hub/<slug>`)."""
    repo_root = resolve_git_root(repo_cwd)
    if repo_root is None:
        return {"ok": False, "error": f"目录 {repo_cwd} 不是 Git 仓库，无法创建独立 Worktree。"}
    base_commit = get_head_commit(repo_root)
    if not base_commit:
        return {"ok": False, "error": "当前 Git 仓库尚无提交记录，无法创建独立 Worktree。"}

    slug = _safe_slug(label or room_id, 22)
    suffix = uuid.uuid4().hex[:5]
    branch_name = f"hub/{slug}-{suffix}"
    wt_root = base_dir / "worktrees" / "tabs"
    wt_root.mkdir(parents=True, exist_ok=True)
    wt_path = wt_root / f"{slug}-{suffix}"

    try:
        return create_bound_worktree(repo_root, wt_path, branch_name, base_commit, room_id)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def merge_tab_worktree(
    main_repo_cwd: str | Path,
    branch_name: str,
    *,
    mode: str = "merge",
    worktree_path: str | Path = "",
) -> dict[str, Any]:
    try:
        return integrate_worktree(main_repo_cwd, branch_name, mode=mode, worktree_path=worktree_path)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def cleanup_tab_worktree(
    main_repo_cwd: str | Path,
    worktree_path: str | Path,
    branch_name: str,
    *,
    force: bool = False,
) -> dict[str, Any]:
    try:
        return remove_worktree(main_repo_cwd, worktree_path, branch_name, force=force)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
