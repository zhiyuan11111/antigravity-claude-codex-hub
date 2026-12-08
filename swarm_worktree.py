#!/usr/bin/env python3
"""Safe `git worktree` manager for parallel Swarm v3.0 authors.

- Readers, reviewers, and verifiers keep `workspace="inherit"` (zero disk overhead).
- Concurrent code authors use `workspace="share"`, getting a lightweight git worktree
  on branch `swarm/<room_short>/<member>` sharing the main repository's `.git` objects.
- `remove_worktree()` refuses to delete a worktree with uncommitted or unmerged work
  unless `force=True`, preventing accidental loss of an author's changes.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any


def _run_git(cwd: Path, args: list[str], timeout: float = 30.0) -> tuple[int, str, str]:
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(["git", *args], **kwargs)
    return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()


def _safe_slug(raw: str, max_len: int = 24) -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", (raw or "").strip()).strip("-").lower()
    return (s[:max_len] or "item")


def resolve_git_root(cwd: str | Path) -> Path | None:
    p = Path(cwd)
    if not p.exists():
        return None
    rc, out, _ = _run_git(p, ["rev-parse", "--show-toplevel"])
    if rc != 0 or not out:
        return None
    root = Path(out)
    return root if root.is_dir() else None


def get_head_commit(repo_root: Path) -> str:
    rc, out, _ = _run_git(repo_root, ["rev-parse", "HEAD"])
    return out.strip() if rc == 0 else ""


def ensure_worktree(
    repo_cwd: str | Path,
    room_id: str,
    member_name: str,
    base_dir: Path,
) -> dict[str, Any]:
    """Create (or reuse) an isolated git worktree + branch for a Swarm author."""
    repo_root = resolve_git_root(repo_cwd)
    if repo_root is None:
        raise RuntimeError(f"工作目录 {repo_cwd} 不是 Git 仓库，无法创建 workspace='share' 隔离工作区（请改用 workspace='inherit'）。")

    base_commit = get_head_commit(repo_root)
    if not base_commit:
        raise RuntimeError(f"Git 仓库 {repo_root} 尚无提交记录，无法创建 worktree。")

    room_slug = _safe_slug(room_id, 18)
    mem_slug = _safe_slug(member_name, 24)
    branch_name = f"swarm/{room_slug}/{mem_slug}"
    wt_root = base_dir / "worktrees" / room_slug
    wt_root.mkdir(parents=True, exist_ok=True)
    wt_path = wt_root / mem_slug

    if wt_path.is_dir() and (wt_path / ".git").exists():
        return {
            "ok": True,
            "reused": True,
            "repoRoot": str(repo_root),
            "workspacePath": str(wt_path),
            "workspaceBranch": branch_name,
            "baseCommit": base_commit,
        }

    # Prune any stale worktree metadata before creating
    _run_git(repo_root, ["worktree", "prune"])
    rc, _, err = _run_git(
        repo_root,
        ["worktree", "add", "-B", branch_name, str(wt_path), base_commit],
        timeout=60.0,
    )
    if rc != 0:
        raise RuntimeError(f"创建 git worktree 失败: {err or 'unknown error'}")

    return {
        "ok": True,
        "reused": False,
        "repoRoot": str(repo_root),
        "workspacePath": str(wt_path),
        "workspaceBranch": branch_name,
        "baseCommit": base_commit,
    }


def inspect_worktree_status(
    repo_cwd: str | Path,
    worktree_path: str | Path,
    branch_name: str,
    base_commit: str = "",
) -> dict[str, Any]:
    """Inspect uncommitted files, unmerged commits, and diff stats for a worker's worktree."""
    wt = Path(worktree_path)
    repo_root = resolve_git_root(repo_cwd)
    exists = wt.is_dir() and (wt / ".git").exists()
    dirty_files: list[str] = []
    unmerged_commits: list[str] = []
    diff_stat = ""

    if exists:
        rc, out, _ = _run_git(wt, ["status", "--porcelain"])
        if rc == 0 and out:
            dirty_files = [ln.strip() for ln in out.splitlines() if ln.strip()]

    if repo_root is not None and branch_name:
        # Check commits on branch_name not yet reachable from main repo HEAD
        rc, out, _ = _run_git(repo_root, ["log", "--oneline", f"HEAD..{branch_name}"])
        if rc == 0 and out:
            unmerged_commits = [ln.strip() for ln in out.splitlines() if ln.strip()]
        ref_base = base_commit or "HEAD"
        rc2, stat_out, _ = _run_git(repo_root, ["diff", "--stat", f"{ref_base}...{branch_name}"])
        if rc2 == 0:
            diff_stat = stat_out

    return {
        "exists": exists,
        "workspacePath": str(wt),
        "branch": branch_name,
        "dirtyCount": len(dirty_files),
        "dirtyFiles": dirty_files[:40],
        "unmergedCount": len(unmerged_commits),
        "unmergedCommits": unmerged_commits[:30],
        "diffStat": diff_stat[:4000],
        "hasUnsavedWork": bool(dirty_files or unmerged_commits),
    }


def integrate_worktree(
    repo_cwd: str | Path,
    branch_name: str,
    *,
    mode: str = "merge",
) -> dict[str, Any]:
    """Merge or cherry-pick a worker's worktree branch back into the main repository working copy."""
    repo_root = resolve_git_root(repo_cwd)
    if repo_root is None:
        raise RuntimeError(f"主目录 {repo_cwd} 不是 Git 仓库")
    if not branch_name:
        raise ValueError("缺少 worktree 分支名")

    rc_st, st_out, _ = _run_git(repo_root, ["status", "--porcelain"])
    if rc_st == 0 and st_out.strip():
        raise RuntimeError(
            "主工作区当前有未提交的本地修改，为防止合入冲突已拦截；请先提交或暂存主工作区改动后再合入。"
        )

    rc_log, commits_out, _ = _run_git(repo_root, ["rev-list", "--reverse", f"HEAD..{branch_name}"])
    commits = [c.strip() for c in commits_out.splitlines() if c.strip()] if rc_log == 0 else []
    if not commits:
        return {"ok": True, "mode": mode, "branch": branch_name, "mergedCommits": 0, "note": "该分支没有尚未合入主分支的新提交。"}

    if mode == "cherry-pick":
        rc, out, err = _run_git(repo_root, ["cherry-pick", *commits], timeout=60.0)
        if rc != 0:
            _run_git(repo_root, ["cherry-pick", "--abort"])
            raise RuntimeError(f"cherry-pick 冲突，已自动回滚：{err or out}")
        return {"ok": True, "mode": "cherry-pick", "branch": branch_name, "mergedCommits": len(commits), "output": out}

    rc, out, err = _run_git(
        repo_root,
        ["merge", "--no-ff", branch_name, "-m", f"swarm: merge {branch_name}"],
        timeout=60.0,
    )
    if rc != 0:
        _run_git(repo_root, ["merge", "--abort"])
        raise RuntimeError(f"merge 冲突，已自动回滚：{err or out}")
    return {"ok": True, "mode": "merge", "branch": branch_name, "mergedCommits": len(commits), "output": out}


def remove_worktree(
    repo_cwd: str | Path,
    worktree_path: str | Path,
    branch_name: str = "",
    *,
    base_commit: str = "",
    force: bool = False,
) -> dict[str, Any]:
    """Safely delete a worker's worktree; blocks if dirty or unmerged unless `force=True`."""
    status = inspect_worktree_status(repo_cwd, worktree_path, branch_name, base_commit)
    if not force and status["hasUnsavedWork"]:
        reasons: list[str] = []
        if status["dirtyCount"]:
            reasons.append(f"{status['dirtyCount']} 个未提交文件")
        if status["unmergedCount"]:
            reasons.append(f"{status['unmergedCount']} 个未合入主分支的提交")
        raise RuntimeError(
            f"拦截销毁 worktree（{branch_name}）：检测到 {'、'.join(reasons)}。"
            f"请先合入改动（hub_swarm action='merge'）或确认丢弃后传 force=true。"
        )

    repo_root = resolve_git_root(repo_cwd)
    wt = Path(worktree_path)
    if repo_root is not None and wt.exists():
        args = ["worktree", "remove"]
        if force:
            args.append("--force")
        args.append(str(wt))
        rc, _, _ = _run_git(repo_root, args, timeout=30.0)
        if rc != 0 and force:
            shutil.rmtree(wt, ignore_errors=True)
            _run_git(repo_root, ["worktree", "prune"])
    elif wt.exists() and force:
        shutil.rmtree(wt, ignore_errors=True)

    if repo_root is not None and branch_name:
        _run_git(repo_root, ["branch", "-D" if force else "-d", branch_name])

    return {"ok": True, "removed": True, "branch": branch_name, "workspacePath": str(wt)}
