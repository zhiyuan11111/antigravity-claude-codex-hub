#!/usr/bin/env python3
"""Safe `git worktree` manager for parallel Swarm v3.0 authors.

- Readers, reviewers, and verifiers keep `workspace="inherit"` (zero disk overhead).
- Concurrent code authors use `workspace="share"`, getting a lightweight git worktree
  on branch `swarm/<room_short>/<member>` sharing the main repository's `.git` objects.
- `remove_worktree()` refuses to delete a worktree with uncommitted or unmerged work
  unless `force=True`, preventing accidental loss of an author's changes.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any


def _run_git(cwd: Path, args: list[str], timeout: float = 30.0) -> tuple[int, str, str]:
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if args and args[0] == "status":
        kwargs["env"] = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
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


def _branch(root: Path) -> str:
    rc, ref, _ = _run_git(root, ["symbolic-ref", "HEAD"])
    if rc or not ref.startswith("refs/heads/"):
        raise RuntimeError("工作区必须检出本地分支，不能在分离 HEAD 上操作。")
    return ref[len("refs/heads/"):]


def _checkout(path: Path) -> tuple[Path, Path, Path, str, str]:
    # One process per checkout. Do not cache identity across a preview and confirmation.
    rc, out, err = _run_git(path, ["rev-parse", "--path-format=absolute", "--show-toplevel",
                                    "--git-common-dir", "--absolute-git-dir", "HEAD", "--symbolic-full-name", "HEAD"])
    lines = out.splitlines()
    if rc or len(lines) != 5 or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", lines[3]):
        raise RuntimeError(f"无法读取 Git 工作区信息：{err or path}")
    if not lines[4].startswith("refs/heads/"):
        raise RuntimeError("工作区必须检出本地分支，不能在分离 HEAD 上操作。")
    return (Path(lines[0]).resolve(), Path(lines[1]).resolve(), Path(lines[2]).resolve(),
            lines[3], lines[4][len("refs/heads/"):])


def _binding_info(repo: Path, wt: Path, branch: str) -> tuple[Path, Path, str, str]:
    if not (wt / ".git").is_file():
        raise RuntimeError("工作树路径或分支与绑定不一致。")
    root, common, _, _, target = _checkout(repo)
    original, linked, metadata, head, actual = _checkout(wt)
    if wt.resolve() != original or original == root or actual != branch:
        raise RuntimeError("工作树路径或分支与绑定不一致。")
    if linked != common or metadata.parent != common / "worktrees":
        raise RuntimeError("工作树不属于当前 Git 仓库。")
    # Validate the back-pointer too: copying another worktree's .git file must not work.
    pointer = (metadata / "gitdir").read_text(encoding="utf-8").rstrip("\r\n")
    if (metadata / pointer).resolve() != (wt / ".git").resolve():
        raise RuntimeError("工作树实际目录与 Git 登记路径不一致。")
    return metadata / "hub-worktree.json", root, target, head


def create_bound_worktree(root: Path, wt: Path, branch: str, base: str,
                          room_id: str, member_name: str = "") -> dict[str, Any]:
    """Bind the target before checkout. The record lives outside the tracked files."""
    target = _branch(root)
    rc, _, err = _run_git(root, ["worktree", "add", "-b", branch, str(wt), base], timeout=60.0)
    if rc:
        raise RuntimeError(f"创建 Git 工作树失败：{err}")
    record = dict(repoRoot=str(root.resolve()), workspacePath=str(wt.resolve()), branch=branch,
                  baseBranch=target, baseCommit=base, roomId=room_id, memberName=member_name)
    try:
        with _binding_info(root, wt, branch)[0].open("x", encoding="utf-8") as f:
            json.dump(record, f, ensure_ascii=False)
    except Exception as exc:
        # Do not remove any checkout when ownership could not be proven.
        raise RuntimeError(f"工作树已创建，但无法登记绑定，请检查 {wt}：{exc}") from exc
    return {**record, "ok": True, "headSha": base}


def validate_worktree(repo_cwd: str | Path, worktree_path: str | Path, branch_name: str,
                      *, room_id: str = "", member_name: str = "") -> dict[str, Any]:
    if not repo_cwd or not worktree_path or not branch_name:
        raise RuntimeError("缺少工作树绑定信息。")
    wt = Path(worktree_path)
    path, root, target, head = _binding_info(Path(repo_cwd), wt, branch_name)
    if not path.is_file():
        raise RuntimeError("旧工作树未记录目标分支，无法安全复用或合入。请手动核对并保留改动后重新创建。")
    data = json.loads(path.read_text(encoding="utf-8"))
    if (Path(data["repoRoot"]).resolve() != root.resolve()
            or Path(data["workspacePath"]).resolve() != wt.resolve()
            or data.get("branch") != branch_name
            or (room_id and data.get("roomId") != room_id)
            or (member_name and data.get("memberName") != member_name)):
        raise RuntimeError("工作树归属不符，请核对仓库、频道和成员。")
    if data["baseBranch"] != target:
        raise RuntimeError(f"主工作区已切换分支，请先切回原目标分支 {data['baseBranch']}。")
    return {**data, "ok": True, "headSha": head, "gitDir": str(path.parent)}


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

    # Human-readable prefixes are lossy (e.g. dev and dev-); include the complete identity.
    identity = os.path.normcase(str(repo_root.resolve())) + "\0" + room_id
    room_slug = _safe_slug(room_id, 12) + "-" + hashlib.sha256(identity.encode()).hexdigest()[:16]
    mem_slug = _safe_slug(member_name, 16) + "-" + hashlib.sha256(member_name.encode()).hexdigest()[:12]
    branch_name = f"swarm/{room_slug}/{mem_slug}"
    wt_root = base_dir / "worktrees" / room_slug
    wt_root.mkdir(parents=True, exist_ok=True)
    wt_path = wt_root / mem_slug

    if wt_path.is_dir() and (wt_path / ".git").exists():
        binding = validate_worktree(repo_root, wt_path, branch_name, room_id=room_id, member_name=member_name)
        return {**binding, "workspaceBranch": branch_name, "reused": True}
    binding = create_bound_worktree(repo_root, wt_path, branch_name, base_commit, room_id, member_name)
    return {**binding, "workspaceBranch": branch_name, "reused": False}


def inspect_worktree_status(
    repo_cwd: str | Path,
    worktree_path: str | Path,
    branch_name: str,
    base_commit: str = "",
) -> dict[str, Any]:
    """Inspect uncommitted files, unmerged commits, and diff stats for a worker's worktree."""
    wt = Path(worktree_path)
    exists = wt.is_dir() and (wt / ".git").exists()
    if exists:
        metadata, repo_root, _, head = _binding_info(Path(repo_cwd), wt, branch_name or _branch(wt))
    else:
        repo_root = resolve_git_root(repo_cwd)
        head = ""
    dirty_files: list[str] = []
    unmerged_commits: list[str] = []
    diff_stat = ""

    if repo_root is None:
        raise RuntimeError(f"主目录 {repo_cwd} 不是 Git 仓库")
    if wt.exists() and not exists:
        raise RuntimeError(f"无法确认目录为独立 worktree: {wt}")
    target = ""
    if exists:
        if metadata.is_file():
            target = json.loads(metadata.read_text(encoding="utf-8"))["baseBranch"]
        # A periodic poll must never compete with a worker for index.lock.
        rc, out, err = _run_git(wt, ["--no-optional-locks", "status", "--porcelain", "--no-renames", "-uall", "-z"])
        if rc != 0:
            raise RuntimeError(f"读取 worktree 状态失败: {err or out}")
        if out:
            dirty_files = [ln for ln in out.split("\0") if ln]

    if branch_name:
        # Check commits on branch_name not yet reachable from main repo HEAD
        destination = f"refs/heads/{target}" if target else "HEAD"
        rc, out, err = _run_git(repo_root, ["log", "--oneline", f"{destination}..refs/heads/{branch_name}", "--"])
        if rc != 0:
            raise RuntimeError(f"读取待合入提交失败: {err or out}")
        if out:
            unmerged_commits = [ln.strip() for ln in out.splitlines() if ln.strip()]
        ref_base = base_commit or destination
        rc2, stat_out, err = _run_git(repo_root, ["-c", "core.quotepath=false", "diff", "--no-ext-diff", "--no-textconv", "--stat", f"{ref_base}...refs/heads/{branch_name}", "--"])
        if rc2 != 0:
            raise RuntimeError(f"读取 worktree 变更失败: {err or stat_out}")
        diff_stat = stat_out
    if dirty_files:
        diff_stat = f"未提交 {len(dirty_files)} 项（不参与合入）\n" + "\n".join(dirty_files[:40]) + "\n" + diff_stat

    return {
        "exists": exists,
        "baseBranch": target,
        "headSha": head,
        "workspacePath": str(wt),
        "branch": branch_name,
        "dirtyCount": len(dirty_files),
        "dirtyFiles": dirty_files[:40],
        "unmergedCount": len(unmerged_commits),
        "unmergedCommits": unmerged_commits[:30],
        "diffStat": diff_stat[:4000],
        "hasUnsavedWork": bool(dirty_files or unmerged_commits),
    }


def prior_merge_result(room: dict[str, Any], members: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Recover a pre-receipt merge at the tip for display only. No DB writes or new Git objects."""
    by_head = {m["reviewHead"]: m for m in members if m.get("reviewStatus") == "merged" and
               m.get("roomId") == room["id"] and m.get("reviewHead") and m.get("workspaceBranch")}
    if not by_head or not room.get("cwd"):
        return None
    root, _, _, tip, branch = _checkout(Path(room["cwd"]))
    rc, rows, _ = _run_git(root, ["log", "--first-parent", "--no-show-signature", "--format=%H%x09%ct%x09%P%x09%s",
                                   "-n", str(len(by_head)), tip, "--"], timeout=4)
    if rc:
        return None
    base, when, batch, names = tip, 0, 0, []
    for row in rows.splitlines():
        commit, stamp, parents, title = row.split("\t", 3)
        pair = parents.split()
        if commit != base or len(pair) != 2 or pair[1] not in by_head:
            break
        seat = by_head[pair[1]]
        if (not seat.get("reviewSeq") or title != "swarm: merge " + seat["workspaceBranch"] or
                (names and (seat["reviewSeq"] != batch or abs(when - int(stamp)) > 180))):
            break
        # Confirm the original target using the room/seat binding, even if a different branch points at this tip.
        bound = validate_worktree(root, seat["workspacePath"], seat["workspaceBranch"],
                                  room_id=room["id"], member_name=seat["name"])
        if bound["headSha"] != pair[1] or bound["baseBranch"] != branch:
            break
        when, batch, base = when or int(stamp), seat["reviewSeq"], pair[0]
        names.append(seat["name"])
    if not names:
        return None
    rc, value, _ = _run_git(root, ["rev-list", "--count", f"{base}..{tip}", "--"], timeout=4)
    if rc or not value.isdigit() or int(value) <= len(names):
        return None
    return {"roomId": room["id"], "phase": "merged", "targetBranch": branch, "targetHead": tip,
            "mergedCommits": int(value) - len(names), "names": names[::-1], "tsMs": when * 1000}


def merge_destination(repo_cwd: str | Path) -> dict[str, Any]:
    """Read the actual checked-out destination, without refreshing the Git index."""
    if not repo_cwd:
        raise ValueError("频道尚未绑定本地工作区。")
    root, _, metadata, head, branch = _checkout(Path(repo_cwd))
    rc, dirty, err = _run_git(root, ["--no-optional-locks", "status", "--porcelain", "-z", "-uall"])
    if rc:
        raise RuntimeError(f"无法核对目标工作区：{err}")
    busy = any((metadata / f).exists() for f in ("index.lock", "MERGE_HEAD", "CHERRY_PICK_HEAD",
               "REVERT_HEAD", "rebase-apply", "rebase-merge", "sequencer"))
    return {"targetBranch": branch, "targetHead": head, "targetRoot": str(root),
            "targetDirty": bool(dirty), "gitBusy": busy}


def integrate_worktree(
    repo_cwd: str | Path,
    branch_name: str,
    *,
    mode: str = "merge",
    worktree_path: str | Path = "",
    expected_head: str = "",
    expected_target: str = "",
) -> dict[str, Any]:
    """Merge or cherry-pick a worker's worktree branch back into the main repository working copy."""
    repo_root = resolve_git_root(repo_cwd)
    if repo_root is None:
        raise RuntimeError(f"主目录 {repo_cwd} 不是 Git 仓库")
    if not branch_name:
        raise ValueError("缺少 worktree 分支名")

    if mode not in ("merge", "cherry-pick"):
        raise ValueError(f"未知合入模式: {mode}")
    rc_st, st_out, st_err = _run_git(repo_root, ["status", "--porcelain"])
    if rc_st != 0:
        raise RuntimeError(f"无法确认主工作区状态: {st_err or st_out}")
    if st_out.strip():
        raise RuntimeError(
            "主工作区有未提交的改动，请先提交或贮藏改动后再合入。"
        )

    branch_ref = f"refs/heads/{branch_name}"
    if not worktree_path:
        rc, listing, err = _run_git(repo_root, ["worktree", "list", "--porcelain", "-z"])
        entries = [block.split("\0") for block in listing.split("\0\0") if block]
        matches = [fields[0][9:] for fields in entries if "branch " + branch_ref in fields]
        if rc or len(matches) != 1:
            raise RuntimeError(f"无法定位唯一的来源工作树：{err or branch_name}")
        worktree_path = matches[0]
    binding = validate_worktree(repo_root, worktree_path, branch_name)
    head = binding["headSha"]
    if expected_head and expected_head != head:
        raise RuntimeError("工作树提交与验收时不一致，请重新验收。")
    rc, dirty, err = _run_git(Path(worktree_path), ["status", "--porcelain", "-uall"])
    if rc or dirty:
        raise RuntimeError(f"来源工作树有未提交改动或无法读取状态，已阻止合入：{err or dirty[:500]}")
    rc_log, commits_out, log_err = _run_git(repo_root, ["rev-list", "--reverse", f"HEAD..{head}", "--"])
    if rc_log != 0:
        raise RuntimeError(f"无法读取待合入提交: {log_err or commits_out}")
    commits = [c.strip() for c in commits_out.splitlines() if c.strip()]
    if not commits:
        return {"ok": False, "mode": mode, "branch": branch_name, "mergedCommits": 0, "error": "无可合入内容。"}

    args = (["cherry-pick", *commits] if mode == "cherry-pick" else
            ["merge", "--no-ff", head, "-m", f"swarm: merge {branch_name}"])
    if _branch(repo_root) != binding["baseBranch"] or get_head_commit(Path(worktree_path)) != head:
        raise RuntimeError("合入期间目标分支或来源提交发生变化，请重新检查。")
    # A managed merge also needs a committer on a fresh machine. Preserve a
    # configured identity and scope the fallback to this one Git subprocess.
    if _run_git(repo_root, ["var", "GIT_COMMITTER_IDENT"])[0]:
        args = ["-c", "user.name=MultiAIHub", "-c", "user.email=merge@multiaihub.invalid", *args]
    if expected_target:
        dest = merge_destination(repo_root)
        if (dest["targetHead"] != expected_target or dest["targetBranch"] != binding["baseBranch"]
                or dest["targetDirty"] or dest["gitBusy"]):
            raise RuntimeError("目标分支、提交或工作区在确认后发生变化，已停止合入。")
    rc, out, err = _run_git(repo_root, args, timeout=60.0)
    if rc != 0:
        abort_rc, abort_out, abort_err = _run_git(repo_root, [mode, "--abort"])
        status = "已自动中止" if abort_rc == 0 else f"自动中止失败，请检查主工作区：{abort_err or abort_out}"
        raise RuntimeError(f"{mode} 失败：{err or out}；{status}")
    result = {"ok": True, "mode": mode, "branch": branch_name, "mergedCommits": len(commits), "output": out}
    if expected_target:
        rc, line, _ = _run_git(repo_root, ["rev-list", "-1", "--parents", "HEAD"])
        chain = line.split()
        if rc or not chain or (mode == "merge" and chain[1:] != [expected_target, head]):
            raise RuntimeError("Git 已执行，但无法确认合入后的父提交，请检查频道历史。")
        result["targetHead"] = chain[0]
    return result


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
    if repo_root is None:
        raise RuntimeError(f"主目录 {repo_cwd} 不是 Git 仓库")
    if wt.exists():
        if wt.resolve() == repo_root.resolve() or not (wt / ".git").is_file():
            raise RuntimeError(f"拒绝移除非独立 worktree 目录: {wt}")
        if branch_name:
            rc, actual, err = _run_git(wt, ["symbolic-ref", "HEAD"])
            if rc != 0 or actual != f"refs/heads/{branch_name}":
                raise RuntimeError(f"worktree 分支与绑定不一致: {err or actual}")
        args = ["worktree", "remove"]
        if force:
            args.append("--force")
        args.extend(["--", str(wt)])
        rc, out, err = _run_git(repo_root, args, timeout=30.0)
        if rc != 0 or wt.exists():
            raise RuntimeError(f"移除 worktree 失败，保留分支: {err or out or wt}")

    if branch_name:
        rc, out, err = _run_git(repo_root, ["branch", "-D" if force else "-d", "--", branch_name])
        if rc != 0:
            raise RuntimeError(f"worktree 目录已移除，但删除分支 {branch_name} 失败: {err or out}")

    return {"ok": True, "removed": True, "branch": branch_name, "workspacePath": str(wt)}
