"""Local Git comparisons and explicit, single-use publish confirmations."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from git_checkpoint_service import (
    _empty_tree, _git_output, _review_diff, get_git_file_diff, get_git_status_and_summary,
)
from swarm_worktree import _branch, _run_git, get_head_commit, resolve_git_root


def review_git(cwd: str | Path, *, source: str = "workspace", ref: str = "",
               end_ref: str = "", path: str = "") -> dict[str, Any]:
    """Only accept local branch names, commit IDs, or checkpoint IDs resolved by the room handler."""
    if source == "workspace":
        return get_git_file_diff(cwd, path) if path else get_git_status_and_summary(cwd)
    root = resolve_git_root(cwd)
    if root is None:
        return {"ok": False, "error": "当前目录不是 Git 仓库"}

    def commit(sha: str) -> str:
        if not re.fullmatch(r"[0-9a-fA-F]{7,64}", sha):
            raise ValueError("请提供有效的提交 SHA。")
        return _git_output(root, "rev-parse", "--verify", f"{sha}^{{commit}}").strip()

    try:
        head = get_head_commit(root)
        if source == "branch":
            if ref not in _git_output(root, "for-each-ref", "--format=%(refname:strip=2)", "refs/heads").splitlines():
                raise ValueError("找不到所选本地分支。")
            tip = _git_output(root, "rev-parse", "--verify", f"refs/heads/{ref}").strip()
            revisions = [_git_output(root, "merge-base", head, tip).strip(), tip]
        elif source == "commit":
            tip = commit(ref)
            if not _git_output(root, "for-each-ref", "--count=1", "--contains", tip, "refs/heads").strip():
                raise ValueError("所选提交不属于本地分支。")
            parents = _git_output(root, "rev-list", "-1", "--parents", tip, "--").split()
            revisions = [parents[1] if len(parents) > 1 else _empty_tree(root), tip]
        elif source == "checkpoint":
            revisions = [commit(ref)]
            if end_ref:
                revisions.append(commit(end_ref))
        else:
            raise ValueError("未知差异来源。")
        return {**_review_diff(root, revisions, path, head=head), "source": source,
                "fromSha": revisions[0], "toSha": revisions[1] if len(revisions) > 1 else ""}
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": str(exc)}


# Confirmation data never includes the raw remote URL or PR text. A preview is
# intentionally local: authentication and network requests require a second action.
_confirmations: dict[str, tuple[float, bytes]] = {}
_confirmation_lock = threading.Lock()


def _confirm(fingerprint: bytes, preview: bool, token: str) -> str:
    with _confirmation_lock:
        now = time.monotonic()
        for key in [k for k, (expiry, _) in _confirmations.items() if now >= expiry]:
            del _confirmations[key]
        if preview:
            if len(_confirmations) >= 512:
                del _confirmations[next(iter(_confirmations))]
            token = secrets.token_urlsafe(32)
            _confirmations[token] = (now + 300, fingerprint)
        else:
            saved = _confirmations.pop(token, None)
            if saved is None or not secrets.compare_digest(saved[1], fingerprint):
                raise ValueError("预览已失效、已使用或发布内容已变化，请重新预览并确认。")
    return token


def _remote_target(url: str) -> tuple[str, str]:
    # Explicitly support standard HTTPS/SSH destinations. Reject local transports,
    # query strings and custom helpers. Never include userinfo in diagnostics.
    if re.fullmatch(r"[\w.-]+@[\w.-]+:.+", url):
        url = "ssh://" + url.replace(":", "/", 1)
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        port = parsed.port
    except ValueError:
        raise ValueError("远程仓库地址格式无效。") from None
    path = parsed.path.lstrip("/").removesuffix(".git")
    if (parsed.scheme not in {"https", "ssh"} or not re.fullmatch(r"[\w.-]+", host)
            or parsed.query or parsed.fragment or not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)+", path)
            or any(p in (".", "..") for p in path.split("/"))):
        raise ValueError("仅支持标准 HTTPS 或 SSH 仓库地址。")
    return (host + (f":{port}" if port else ""), path)


def _run_publish(root: Path, args: list[str]) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1", "GCM_INTERACTIVE": "never"}
    try:
        proc = subprocess.run(args, cwd=root, env=env, capture_output=True, stdin=subprocess.DEVNULL,
                              encoding="utf-8", errors="replace", timeout=90,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except FileNotFoundError:
        if args[0] == "gh":
            raise RuntimeError("未检测到 GitHub CLI（gh）。如需审阅或创建 PR，请安装并登录 gh，再重启协同台后台。") from None
        raise RuntimeError("未检测到 Git，请检查后台的 PATH。") from None
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("发布命令无法启动或超时，请检查 Git、GitHub CLI、登录状态和远程结果。") from None
    if proc.returncode:
        raise RuntimeError("远程操作未成功，请检查权限、网络、远程分支及 GitHub CLI 登录状态。")
    return proc.stdout.strip()


_PR_FIELDS = ("number,title,state,isDraft,isCrossRepository,headRefName,baseRefName,"
              "headRefOid,baseRefOid,reviewDecision,author")


def _pr_info(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "number": raw["number"], "title": raw["title"], "state": raw["state"],
        "draft": bool(raw["isDraft"]), "author": (raw.get("author") or {}).get("login", ""),
        "head": raw["headRefName"], "base": raw["baseRefName"],
        "headSha": raw["headRefOid"], "baseSha": raw["baseRefOid"],
        "decision": raw.get("reviewDecision") or "",
    }


def _read_pr(root: Path, project: str, operation: str, number: int) -> dict[str, Any]:
    """Read GitHub metadata and JSON patches. Never fetch, check out or run PR contents."""
    target = "github.com/" + project

    def gh(*args: str) -> Any:
        return json.loads(_run_publish(root, ["gh", *args]))

    try:
        if operation == "list_pr":
            rows = gh("pr", "list", "--repo", target, "--state", "open", "--limit", "50", "--json", _PR_FIELDS)
            items = [_pr_info(row) for row in rows if row.get("isCrossRepository") is False]
            return {"ok": True, "target": target, "pullRequests": items}
        if type(number) is not int or not 1 <= number <= 2147483647:
            raise ValueError("请选择有效 PR 编号。")
        query = ("pr", "view", str(number), "--repo", target, "--json")
        raw = gh(*query, _PR_FIELDS + ",changedFiles,additions,deletions")
        if raw["number"] != number or raw.get("isCrossRepository") is not False:
            raise ValueError("仅支持所选 GitHub 仓库的同仓 PR。")
        pr = _pr_info(raw)
        if not 0 <= raw["changedFiles"] <= 3000:
            raise ValueError("该 PR 超出 GitHub 文件列表上限，请在 GitHub 直接审阅。")
        files = []
        budget = 1_000_000
        for page in range(1, (raw["changedFiles"] + 99) // 100 + 1):
            rows = gh("api", "--hostname", "github.com", "--method", "GET",
                      f"repos/{project}/pulls/{number}/files?per_page=100&page={page}")
            for row in rows:
                patch = row.get("patch") or ""
                limit = min(budget, 64000)
                text = patch[:limit]
                budget -= len(text)
                if len(text) < len(patch):
                    text += "\n…（超出预览大小，剩余差异请在 GitHub 查看）"
                elif not text:
                    text = "GitHub 未提供文本差异，可能是二进制、重命名或文件过大。"
                code = {"added": "A", "removed": "D", "renamed": "R"}.get(row["status"], "M")
                files.append({"path": row["filename"], "status": code, "xy": " " + code, "staged": False,
                              "untracked": False, "added": row["additions"], "deleted": row["deletions"],
                              "diff": text, "previousPath": row.get("previous_filename", "")})
        # If the head or base moved while paginating, never mix patches from two revisions.
        last = gh(*query, "headRefOid,baseRefOid")
        if (last["headRefOid"] != pr["headSha"] or last["baseRefOid"] != pr["baseSha"]
                or len(files) != raw["changedFiles"] or len({f["path"] for f in files}) != len(files)):
            raise ValueError("读取时 PR 内容已变更或文件列表不完整，请重新读取。")
        return {"ok": True, "target": target, "pr": pr, "files": files, "fileCount": len(files),
                "totalAdded": raw["additions"], "totalDeleted": raw["deletions"]}
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError):
        raise ValueError("GitHub CLI 返回的数据不完整，请检查登录状态和 CLI 版本。") from None


def publish_git(cwd: str | Path, *, operation: str, remote: str = "origin", base: str = "",
                title: str = "", body: str = "", confirm_head: str = "", room_id: str = "",
                pr_number: int = 0) -> dict[str, Any]:
    """Preview locally, then perform precisely the confirmed non-force push or GitHub PR."""
    try:
        root = resolve_git_root(cwd)
        if root is None:
            raise ValueError("当前目录不是 Git 仓库。")
        if operation not in {"preview_push", "preview_pr", "push", "pr", "list_pr", "review_pr"}:
            raise ValueError("未知发布操作。")
        preview = operation.startswith("preview_")
        action = operation.removeprefix("preview_")
        if (not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", remote)
                or remote not in _git_output(root, "remote").splitlines()):
            raise ValueError("指定的远程仓库不存在。")
        if operation in {"list_pr", "review_pr"}:
            rc, fetch_url, _ = _run_git(root, ["remote", "get-url", remote])
            host, project = _remote_target(fetch_url)
            if rc or host != "github.com" or not re.fullmatch(r"[\w.-]+/[\w.-]+", project):
                raise ValueError("仅支持 GitHub.com 远程仓库的 PR 审阅。")
            return _read_pr(root, project, operation, pr_number)
        branch, head = _branch(root), get_head_commit(root)
        if not head:
            raise ValueError("当前分支没有可发布的提交。")
        rc, url, _ = _run_git(root, ["remote", "get-url", "--push", "--all", remote])
        if rc or len(url.splitlines()) != 1:
            raise ValueError("请配置唯一的远程推送地址。")
        host, project = _remote_target(url)
        target = f"{host}/{project}"
        if action == "pr":
            rc, fetch_url, _ = _run_git(root, ["remote", "get-url", remote])
            if rc or host != "github.com" or project.count("/") != 1 or _remote_target(fetch_url) != (host, project):
                raise ValueError("创建 PR 需要一致的 GitHub.com 读取和推送仓库。")
            if (not base or base == branch or base.startswith("-")
                    or _run_git(root, ["check-ref-format", "refs/heads/" + base])[0]):
                raise ValueError("请选择与当前分支不同的有效 PR 目标分支。")
            if not title.strip() or len(title) > 256 or len(body) > 8000 or "\x00" in title + body:
                raise ValueError("请检查 PR 标题和说明长度。")
        request = (room_id, str(Path(cwd).resolve()), str(root.resolve()), action, branch, head,
                   remote, url, base, title, body)
        token = _confirm(hashlib.sha256(repr(request).encode()).digest(), preview, confirm_head)
        result = {"ok": True, "operation": operation, "remote": remote, "target": target,
                  "branch": branch, "headSha": head, "base": base}
        if preview:
            return {**result, "confirmHead": token, "preview": True}
        if action == "push":
            _run_publish(root, ["git", "-c", f"remote.{remote}.mirror=false", "push",
                                "--no-follow-tags", "--recurse-submodules=no", "--",
                                remote, f"{head}:refs/heads/{branch}"])
        else:
            # --head makes gh skip its implicit push. Refuse a stale/missing remote head.
            remote_sha = _run_publish(root, ["git", "ls-remote", "--refs", "--", remote, f"refs/heads/{branch}"])
            if remote_sha.split() != [head, f"refs/heads/{branch}"]:
                raise ValueError("远程分支与预览提交不一致，请先单独推送当前分支。")
            output = _run_publish(root, ["gh", "pr", "create", "--repo", target, "--base", base,
                                         "--head", branch, "--title", title, "--body", body])
            if re.fullmatch(r"https://" + re.escape(target) + r"/pull/\d+", output):
                result["url"] = output
        return {**result, "preview": False}
    except (RuntimeError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
    except (OSError, subprocess.SubprocessError):
        return {"ok": False, "error": "读取 Git 状态失败，请检查本地仓库。"}
