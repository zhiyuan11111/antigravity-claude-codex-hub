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

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any
import uuid

from swarm_worktree import (
    _run_git,
    _safe_slug,
    get_head_commit,
    inspect_worktree_status,
    integrate_worktree,
    remove_worktree,
    resolve_git_root,
)

CHECKPOINT_REF_PREFIX = "refs/hub-checkpoints"
MAX_DIFF_CHARS = 64_000
MAX_UNTRACKED_PREVIEW_BYTES = 128_000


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

    env_extra = {"GIT_INDEX_FILE": tmp_index_path}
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

        rc5, _, err5 = _run_git(repo_root, ["update-ref", ref_name, commit_sha], timeout=10.0)
        if rc5 != 0:
            return {"ok": False, "error": f"update-ref 失败: {err5.strip()}"}

        _, stat_out, _ = _run_git(repo_root, ["diff", "--shortstat", head_sha, commit_sha], timeout=15.0)
        summary = stat_out.strip() or "工作区与 HEAD 一致（干净快照）"
        return {
            "ok": True,
            "isGitRepo": True,
            "id": cid,
            "roomId": room_id,
            "repoRoot": str(repo_root),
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


def restore_git_checkpoint(
    cwd: str | Path,
    room_id: str,
    git_ref: str,
    *,
    commit_sha: str = "",
) -> dict[str, Any]:
    """Safely restore workspace files to a checkpoint ref (saving a pre-rollback backup first)."""
    info = _detect_worktree_info(cwd)
    if not info["isGitRepo"]:
        return {"ok": False, "error": "当前工作目录不是 Git 仓库"}
    repo_root = Path(info["repoRoot"])
    target_ref = (git_ref or commit_sha or "").strip()
    if not target_ref:
        return {"ok": False, "error": "缺少快照引用（gitRef / commitSha）"}

    rc_v, resolved_sha, err_v = _run_git(repo_root, ["rev-parse", "--verify", f"{target_ref}^{{commit}}"])
    if rc_v != 0 or not resolved_sha:
        return {"ok": False, "error": f"快照已不存在或不可访问：{err_v or target_ref}"}

    # 1) Save automatic pre-rollback safety checkpoint so rollback itself is undoable
    backup = create_git_checkpoint(
        repo_root,
        room_id,
        label=f"回滚前自动备份 ({target_ref.split('/')[-1]})",
        cp_id=f"pre_rb_{uuid.uuid4().hex[:8]}",
    )

    # 2) Compute files present now vs files in target checkpoint tree
    rc_t, target_files_raw, err_t = _run_git(repo_root, ["ls-tree", "-r", "--name-only", "-z", resolved_sha], timeout=30.0)
    if rc_t != 0:
        return {"ok": False, "error": f"读取目标快照文件树失败: {err_t}"}
    target_files = {f for f in target_files_raw.split("\x00") if f}

    rc_cur, cur_files_raw, _ = _run_git(
        repo_root,
        ["ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        timeout=30.0,
    )
    cur_files = {f for f in cur_files_raw.split("\x00") if f} if rc_cur == 0 else set()

    # Delete files created AFTER the checkpoint (never touching .git/)
    removed_count = 0
    for rel in sorted(cur_files - target_files):
        if rel == ".git" or rel.startswith(".git/"):
            continue
        fp = (repo_root / rel).resolve()
        try:
            fp.relative_to(repo_root.resolve())
        except Exception:
            continue
        if fp.is_file() or fp.is_symlink():
            try:
                fp.unlink()
                removed_count += 1
            except OSError:
                pass

    # 3) Checkout all files from target snapshot into working tree
    if target_files:
        rc_co, _, err_co = _run_git(repo_root, ["checkout", resolved_sha, "--", "."], timeout=45.0)
        if rc_co != 0:
            return {"ok": False, "error": f"还原快照文件失败: {err_co}"}
        # Unstage so working tree reflects the exact restored state without dirtying index
        _run_git(repo_root, ["reset", "HEAD", "--", "."], timeout=20.0)

    return {
        "ok": True,
        "restoredRef": target_ref,
        "restoredSha": resolved_sha,
        "removedExtraFiles": removed_count,
        "backupCheckpoint": backup if backup.get("ok") else None,
    }


# ── Inline Diff Reviewer & 1-Click Commit ─────────────────────────────────────


def get_git_status_and_summary(cwd: str | Path) -> dict[str, Any]:
    """Return branch, worktree state, changed files with +/- line stats, and recent commits."""
    info = _detect_worktree_info(cwd)
    if not info["isGitRepo"]:
        return {
            "ok": True,
            "isGitRepo": False,
            "cwd": str(cwd or ""),
            "branch": "",
            "files": [],
            "totalAdded": 0,
            "totalDeleted": 0,
        }
    repo_root = Path(info["repoRoot"])

    rc_st, st_raw, _ = _run_git_env(repo_root, ["status", "--porcelain=v1", "-uall"], timeout=15.0)
    numstat_unstaged: dict[str, tuple[int, int]] = {}
    numstat_staged: dict[str, tuple[int, int]] = {}

    for flag, target_map in (([], numstat_unstaged), (["--cached"], numstat_staged)):
        rc_n, n_out, _ = _run_git_env(repo_root, ["diff", *flag, "--numstat"], timeout=15.0)
        if rc_n == 0:
            for ln in n_out.splitlines():
                parts = ln.split("\t")
                if len(parts) >= 3:
                    a_s, d_s, p_s = parts[0], parts[1], parts[-1]
                    a = int(a_s) if a_s.isdigit() else 0
                    d = int(d_s) if d_s.isdigit() else 0
                    target_map[p_s] = (a, d)

    files: list[dict[str, Any]] = []
    total_add = 0
    total_del = 0
    if rc_st == 0 and st_raw:
        for ln in st_raw.splitlines():
            if len(ln) < 4:
                continue
            xy = ln[:2]
            raw_path = ln[3:].strip()
            if " -> " in raw_path:
                raw_path = raw_path.split(" -> ", 1)[1].strip()
            if raw_path.startswith('"') and raw_path.endswith('"'):
                raw_path = raw_path[1:-1]
            x, y = xy[0], xy[1]
            untracked = xy == "??"
            staged = x not in (" ", "?")
            status_code = "??" if untracked else (y if y != " " else x)
            ua, ud = numstat_unstaged.get(raw_path, (0, 0))
            sa, sd = numstat_staged.get(raw_path, (0, 0))
            added = ua + sa
            deleted = ud + sd
            if untracked and added == 0:
                fp = repo_root / raw_path
                try:
                    if fp.is_file() and fp.stat().st_size <= MAX_UNTRACKED_PREVIEW_BYTES:
                        raw_b = fp.read_bytes()
                        if b"\x00" not in raw_b[:2048]:
                            added = len(raw_b.decode("utf-8", errors="replace").splitlines())
                except Exception:
                    pass
            total_add += added
            total_del += deleted
            files.append(
                {
                    "path": raw_path,
                    "status": status_code,
                    "xy": xy,
                    "staged": staged,
                    "untracked": untracked,
                    "added": added,
                    "deleted": deleted,
                }
            )
            if len(files) >= 200:
                break

    ahead_count = 0
    if info["isWorktree"] and info["branch"] and info["mainRepoRoot"]:
        rc_a, a_out, _ = _run_git(Path(info["mainRepoRoot"]), ["rev-list", "--count", f"HEAD..{info['branch']}"])
        if rc_a == 0 and a_out.strip().isdigit():
            ahead_count = int(a_out.strip())

    rc_log, log_out, _ = _run_git(repo_root, ["log", "-n", "5", "--oneline"])
    recent_commits = [ln.strip() for ln in log_out.splitlines() if ln.strip()] if rc_log == 0 else []

    return {
        "ok": True,
        "isGitRepo": True,
        "repoRoot": str(repo_root),
        "branch": info["branch"],
        "headSha": info["headSha"][:10],
        "isWorktree": info["isWorktree"],
        "mainRepoRoot": info["mainRepoRoot"],
        "aheadCount": ahead_count,
        "files": files,
        "fileCount": len(files),
        "totalAdded": total_add,
        "totalDeleted": total_del,
        "recentCommits": recent_commits,
    }


def get_git_file_diff(cwd: str | Path, rel_path: str) -> dict[str, Any]:
    """Return unified diff text for a single file inside the repository (including untracked files)."""
    info = _detect_worktree_info(cwd)
    if not info["isGitRepo"]:
        return {"ok": False, "error": "当前目录不是 Git 仓库"}
    repo_root = Path(info["repoRoot"]).resolve()
    clean_rel = str(rel_path or "").strip()
    if not clean_rel:
        return {"ok": False, "error": "缺少文件路径"}
    target = (repo_root / clean_rel).resolve()
    try:
        target.relative_to(repo_root)
    except Exception:
        return {"ok": False, "error": "拒绝访问仓库外部路径"}

    # Try HEAD diff first (covers both staged and unstaged changes against HEAD)
    rc, diff_out, _ = _run_git_env(repo_root, ["diff", "HEAD", "--", clean_rel], timeout=15.0)
    text = diff_out if rc == 0 else ""

    if not text.strip():
        # Possibly an untracked new file
        if target.is_file():
            try:
                sz = target.stat().st_size
                if sz > MAX_UNTRACKED_PREVIEW_BYTES:
                    text = f"--- /dev/null\n+++ b/{clean_rel}\n@@ -0,0 +1,1 @@\n+[新文件过大：{sz:,} 字节，已省略内联预览]"
                else:
                    raw_b = target.read_bytes()
                    if b"\x00" in raw_b[:4096]:
                        text = f"--- /dev/null\n+++ b/{clean_rel}\n@@ -0,0 +1,1 @@\n+[新二进制文件：{sz:,} 字节]"
                    else:
                        lines = raw_b.decode("utf-8", errors="replace").splitlines()[:600]
                        header = f"--- /dev/null\n+++ b/{clean_rel}\n@@ -0,0 +1,{len(lines)} @@\n"
                        text = header + "\n".join(f"+{ln}" for ln in lines)
            except Exception as exc:
                return {"ok": False, "error": f"读取新文件失败: {exc}"}
        else:
            text = "(无文本差异或文件未变更)"

    truncated = False
    if len(text) > MAX_DIFF_CHARS:
        text = text[:MAX_DIFF_CHARS] + "\n... (Diff 内容超过 64KB 已截断)"
        truncated = True
    return {"ok": True, "path": clean_rel, "diff": text, "truncated": truncated}


def commit_git_changes(
    cwd: str | Path,
    message: str,
    *,
    files: list[str] | None = None,
) -> dict[str, Any]:
    """Stage selected files (or all changes) and create a Git commit."""
    info = _detect_worktree_info(cwd)
    if not info["isGitRepo"]:
        return {"ok": False, "error": "当前目录不是 Git 仓库"}
    msg = str(message or "").strip()
    if not msg:
        return {"ok": False, "error": "提交信息不能为空"}
    repo_root = Path(info["repoRoot"])

    if files:
        safe_files = [str(f).strip() for f in files if str(f).strip()]
        rc_a, _, err_a = _run_git(repo_root, ["add", "--", *safe_files], timeout=30.0)
    else:
        rc_a, _, err_a = _run_git(repo_root, ["add", "-A"], timeout=30.0)
    if rc_a != 0:
        return {"ok": False, "error": f"git add 失败: {err_a}"}

    rc_c, out_c, err_c = _run_git(repo_root, ["commit", "-m", msg], timeout=30.0)
    if rc_c != 0:
        return {"ok": False, "error": err_c or out_c or "git commit 失败（可能没有需要提交的改动）"}
    head_sha = get_head_commit(repo_root)
    return {"ok": True, "commitSha": head_sha[:10], "output": out_c, "branch": info["branch"]}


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

    _run_git(repo_root, ["worktree", "prune"])
    rc, _, err = _run_git(
        repo_root,
        ["worktree", "add", "-B", branch_name, str(wt_path), base_commit],
        timeout=60.0,
    )
    if rc != 0:
        return {"ok": False, "error": f"创建独立 Worktree 失败: {err}"}

    return {
        "ok": True,
        "repoRoot": str(repo_root),
        "workspacePath": str(wt_path),
        "branch": branch_name,
        "baseCommit": base_commit,
    }


def merge_tab_worktree(
    main_repo_cwd: str | Path,
    branch_name: str,
    *,
    mode: str = "merge",
) -> dict[str, Any]:
    try:
        return integrate_worktree(main_repo_cwd, branch_name, mode=mode)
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
