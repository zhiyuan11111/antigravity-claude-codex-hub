"""Interactive review of hosted pull/merge requests. No timers or checkout of remote code."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any
from urllib.parse import quote

from git_review import _confirm, _remote_target
from swarm_worktree import _branch, _run_git, get_head_commit, resolve_git_root


class ForgeError(RuntimeError):
    """Only explicit, credential-free messages may be returned to the client."""


def scrub(text: str) -> str:
    text = re.sub(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|$))", "", text)
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]", "", text)
    text = re.sub(r"(?s)-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|$)", "[已隐藏]", text)
    text = re.sub(r"(?i)([a-z][\w+.-]{0,16}://)[^/\s@]+@", r"\1[已隐藏]@", text)
    text = re.sub(r"(?i)\b(?:gh[pousr]_|github_pat_|glpat-|glrt-|gldt-|sk-|xox[baprs]-|AKIA|ASIA)[\w.-]{5,}", "[已隐藏]", text)
    text = re.sub(r"(?i)\b(?:Bearer|Basic)\s+[^\s\"']+", "[已隐藏]", text)
    text = re.sub(r"(?im)(?<![\w.-])(?:[\w.-]{0,96}(?:token|secret|password|passwd|authorization|api[_-]?key|private[_-]?key|signature|credential|cookie|access[_-]?key|sessionid)|sig)[\"']?\s*[:=]\s*[^\n]*", "[已隐藏]", text)
    return text


def _clean(v: Any) -> Any:
    if isinstance(v, str):
        return scrub(v)
    if isinstance(v, list):
        return [_clean(item) for item in v]
    if isinstance(v, dict):
        return {key: _clean(val) for key, val in v.items()}
    return v


def _id(value: Any) -> int:
    if type(value) is not int or value < 1 or value > 2**53 - 1:
        raise ForgeError("无效的请求或任务编号。")
    return value


def _sha(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", value):
        raise ForgeError("服务端未返回有效提交，稍后再试。")
    return value


def _request(root: Path, command: list[str], data: dict | None) -> str:
    env = {**os.environ, "GH_PROMPT_DISABLED": "1", "GIT_TERMINAL_PROMPT": "0",
           "GLAB_NO_PROMPT": "1", "NO_COLOR": "1"}
    for variable in ("GH_DEBUG", "GLAB_DEBUG_HTTP", "GLAB_DEBUG"):
        env.pop(variable, None)
    payload = json.dumps(data).encode() if data is not None else b""
    try:
        result = subprocess.run(command, input=payload, cwd=root, capture_output=True, timeout=45, env=env,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except FileNotFoundError:
        raise ForgeError(f"未找到 {command[0]}，请安装对应 CLI 并登录。") from None
    except (OSError, subprocess.SubprocessError):
        raise ForgeError("远程操作超时或 CLI 不可用。写入可能已生效，请先核对远程状态再重试。") from None
    if result.returncode:
        error = result.stderr.decode("utf-8", "replace")
        if re.search(r"\b(409|422)\b", error):
            raise ForgeError("远程版本冲突或参数已失效，请重新读取差异和检查状态。")
        if re.search(r"\b(401|403)\b", error):
            raise ForgeError("登录或仓库权限不足，请检查 CLI 登录及保护分支规则。")
        raise ForgeError("远程调用失败，请检查 CLI、权限、网络和远程实际状态。")
    return result.stdout.decode("utf-8", "replace")


@dataclass
class Repo:
    root: Path
    host: str
    project: str

    @property
    def lab(self) -> bool:
        return self.host == "gitlab.com"

    @property
    def target(self) -> str:
        return f"{self.host}/{self.project}"

    @property
    def requests(self) -> str:
        return "merge_requests" if self.lab else "pulls"

    def api(self, endpoint: str, method: str = "GET", data: dict | None = None, *, log: bool = False) -> Any:
        prefix = "projects/" + quote(self.project, safe="") if self.lab else "repos/" + self.project
        cmd = ["glab" if self.lab else "gh", "api", "--hostname", self.host, "--method", method]
        if data is not None:
            cmd += ["--input", "-"]
        output = _request(self.root, [*cmd, f"{prefix}/{endpoint}"], data)
        if log:
            return output
        return json.loads(output)

    def pack(self, row: dict) -> dict:
        if self.lab:
            number = row["iid"]
            source, target = row["source_branch"], row["target_branch"]
            head = row["sha"]
            base = (row.get("diff_refs") or {}).get("base_sha", "")
            state = row.get("detailed_merge_status") or row["state"]
        else:
            number = row["number"]
            source, target = row["head"]["ref"], row["base"]["ref"]
            head, base = row["head"]["sha"], row["base"]["sha"]
            state = row.get("mergeable_state") or row["state"]
        return dict(number=_id(number), title=row["title"], source=source, base=target,
                    headSha=_sha(head), baseSha=base, state=state, draft=bool(row.get("draft")),
                    author=(row.get("author") or row.get("user") or {}).get("username" if self.lab else "login", ""))

    def current(self, args: dict) -> tuple[dict, dict]:
        row = self.api(f"{self.requests}/{_id(args.get('number'))}")
        info = self.pack(row)
        if info["number"] != args["number"] or row["state"] not in {"open", "opened"}:
            raise ForgeError("请求已关闭、已合入或编号不匹配。")
        if info["headSha"] != args.get("headSha") or (args.get("baseSha") and info["baseSha"] != args["baseSha"]):
            raise ForgeError("请求头提交或目标已变化，请重新加载列表并审阅。")
        return row, info

    def view(self, args: dict, info: dict) -> dict:
        key = f"{self.requests}/{info['number']}"
        files = []
        capacity = 800000
        suffix = "diffs" if self.lab else "files"
        more = False
        for page in range(1, 31):
            rows = self.api(f"{key}/{suffix}?per_page=100&page={page}")
            for entry in rows:
                path = entry["new_path" if self.lab else "filename"]
                old = entry.get("old_path" if self.lab else "previous_filename", path)
                patch = entry.get("diff" if self.lab else "patch") or ""
                text = patch[:min(64000, capacity)]
                capacity -= len(text)
                if len(text) != len(patch):
                    text += "\n… 超出预览上限，剩余差异请在平台查看。"
                files.append(dict(path=path, oldPath=old, patch=text or "平台未提供文本差异。"))
            if len(rows) < 100:
                break
        else:
            more = True
        _, last = self.current(args)
        if info != last and (info["headSha"], info["baseSha"]) != (last["headSha"], last["baseSha"]):
            raise ForgeError("读取期间差异已变化，请重新审阅。")
        return {"request": info, "files": files, "more": more}

    def comments(self, number: int) -> list[dict]:
        key = f"{self.requests}/{number}"
        endpoints = [key + "/notes"] if self.lab else [f"issues/{number}/comments", key + "/comments", key + "/reviews"]
        result = []
        for endpoint in endpoints:
            rows = self.api(endpoint + "?per_page=100")
            for row in rows:
                position = row.get("position") or {}
                result.append(dict(author=(row.get("author") or row.get("user") or {}).get("username" if self.lab else "login", ""),
                                   body=(row.get("body") or "")[:2500], state=row.get("state", ""),
                                   date=row.get("created_at") or row.get("submitted_at") or "",
                                   path=row.get("path") or position.get("new_path") or "",
                                   line=row.get("line") or position.get("new_line") or position.get("old_line")))
        return sorted(result, key=lambda item: item["date"], reverse=True)[:100]

    def checks(self, sha: str) -> list[dict]:
        if self.lab:
            pipelines = self.api(f"pipelines?sha={sha}&per_page=1")
            if not pipelines:
                return []
            pipeline = _id(pipelines[0]["id"])
            rows = self.api(f"pipelines/{pipeline}/jobs?per_page=100")
            return [dict(name=f"{r['stage']} / {r['name']}", status=r["status"], jobId=_id(r["id"])) for r in rows]
        runs = self.api(f"commits/{sha}/check-runs?per_page=100")["check_runs"]
        jobs = []
        for run in runs:
            url = run.get("details_url") or ""
            match = re.fullmatch(r"https://github\.com/" + re.escape(self.project) + r"/actions/runs/\d+/job/(\d+)", url, re.I)
            jobs.append(dict(name=run["name"], status=run.get("conclusion") or run["status"],
                             jobId=_id(int(match[1])) if match else None))
        return jobs

    def log(self, sha: str, job: int) -> str:
        key = ("jobs/" if self.lab else "actions/jobs/") + str(_id(job))
        row = self.api(key)
        if row["id"] != job or (row["commit"]["id"] if self.lab else row["head_sha"]) != sha:
            raise ForgeError("CI 任务不属于当前头提交，已停止读取。")
        raw = self.api(key + ("/trace" if self.lab else "/logs"), log=True)
        clean = scrub(raw)
        return ("… 仅显示末尾 64000 字符\n" if len(clean) > 64000 else "") + clean[-64000:]

    def plan(self, args: dict, info: dict, row: dict) -> tuple[str, str, dict]:
        kind = args.get("kind")
        text = str(args.get("body") or "").strip()
        if len(text) > 12000 or scrub(text) != text or (self.lab and re.search(r"(?m)^\s*/\w", text)):
            raise ForgeError("正文包含敏感字段、快捷命令或超过 12000 字符，请核对。")
        if kind in ("comment", "inline") or (kind == "changes" and not self.lab):
            if not text:
                raise ForgeError("请填写审核意见。")
        number = info["number"]
        key, head = f"{self.requests}/{number}", info["headSha"]
        if kind == "merge":
            if info["draft"]:
                raise ForgeError("请先在远程平台结束草稿状态。")
            return "PUT", key + "/merge", {"sha": head}
        if kind == "comment":
            return ("POST", key + "/notes" if self.lab else f"issues/{number}/comments", {"body": text})
        if kind == "inline":
            path, line, side = args["path"], _id(args["line"]), args["side"]
            if side not in ("LEFT", "RIGHT") or not path or not isinstance(path, str):
                raise ForgeError("请选择变更文件中的行。")
            if self.lab:
                refs = row["diff_refs"]
                if refs["head_sha"] != head:
                    raise ForgeError("差异版本正在更新，请稍后再试。")
                position = dict(base_sha=_sha(refs["base_sha"]), start_sha=_sha(refs["start_sha"]),
                                head_sha=head, position_type="text", new_path=path, old_path=args.get("oldPath") or path)
                position["old_line" if side == "LEFT" else "new_line"] = line
                return "POST", key + "/discussions", dict(body=text, position=position)
            return "POST", key + "/comments", dict(commit_id=head, path=path, line=line, side=side, body=text)
        if kind not in ("approve", "changes"):
            raise ForgeError("不支持该操作。")
        if not self.lab:
            event = "APPROVE" if kind == "approve" else "REQUEST_CHANGES"
            data = {"event": event, "commit_id": head}
            if text:
                data["body"] = text
            return "POST", key + "/reviews", data
        if text:
            raise ForgeError("GitLab 审核动作不带正文，请单独发布评论。")
        if kind == "approve":
            return "POST", key + "/approve", {"sha": head}
        query = ("mutation($input:MergeRequestRequestChangesInput!){"
                 "mergeRequestRequestChanges(input:$input){errors}}")
        return "POST", "graphql", {"query": query, "variables": {"input": {"iid": str(number), "projectPath": self.project}}}

    def create(self, args: dict) -> tuple[dict, tuple[str, str, dict]]:
        source = _branch(self.root)
        base, title, body = (str(args.get(k) or "").strip() for k in ("base", "title", "body"))
        if (not title or len(title) > 255 or len(body) > 12000 or scrub(title + "\n" + body) != title + "\n" + body
                or (self.lab and re.search(r"(?m)^\s*/\w", body))):
            raise ForgeError("请检查标题、正文长度及是否包含敏感字段或快捷命令。")
        if not base or base == source or _run_git(self.root, ["check-ref-format", "refs/heads/" + base])[0]:
            raise ForgeError("目标分支无效或与当前分支相同。")
        def tip(name: str) -> str:
            prefix = "repository/branches/" if self.lab else "branches/"
            return _sha(self.api(prefix + quote(name, safe=""))["commit"]["id" if self.lab else "sha"])
        head = tip(source)
        if head != get_head_commit(self.root):
            raise ForgeError("远程提交与本地 HEAD 不一致，请先单独确认并推送。")
        info = dict(source=source, base=base, headSha=head, baseSha=tip(base), title=title)
        data = (dict(source_branch=source, target_branch=base, title=title, description=body) if self.lab
                else dict(head=source, base=base, title=title, body=body))
        return info, ("POST", self.requests, data)

    def change(self, args: dict, room: str) -> dict:
        kind = args["kind"]
        if kind == "create":
            info, plan = self.create(args)
        else:
            row, info = self.current(args)
            if not args.get("baseSha") or info["baseSha"] != args["baseSha"]:
                raise ForgeError("缺少审核基线，请重新加载详情。")
            plan = self.plan(args, info, row)
        method, endpoint, data = plan
        token = _authorize(args, room, self.root, [self.target, info, plan])
        if token:
            return {"preview": True, "token": token, "request": info}
        if endpoint == "graphql":
            command = ["glab", "api", "--hostname", self.host, "--method", "POST", "--input", "-", "graphql"]
            result = json.loads(_request(self.root, command, data))
            if result.get("errors") or result["data"]["mergeRequestRequestChanges"]["errors"]:
                raise ForgeError("GitLab 未确认请求修改，请检查项目权限与审核规则。")
        else:
            result = self.api(endpoint, method, data)
            if kind == "merge":
                if (result.get("state") != "merged" if self.lab else result.get("merged") is not True):
                    raise ForgeError("平台未确认已合入，请刷新并检查冲突、审批和 CI 状态。")
            elif kind in {"comment", "inline"} and not result.get("id"):
                raise ForgeError("平台未确认评论状态，请先核对远程结果。")
            elif kind in {"approve", "changes"}:
                if self.lab:
                    if result.get("iid") != info["number"] or not result.get("approved_by"):
                        raise ForgeError("平台未确认批准状态，请核对远程结果。")
                elif result.get("state") != ("APPROVED" if kind == "approve" else "CHANGES_REQUESTED"):
                    raise ForgeError("平台未确认审核状态，请核对远程结果。")
            elif kind == "create":
                info["number"] = _id(result.get("iid" if self.lab else "number"))
        return {"preview": False, "request": info}


def _authorize(args: dict, room: str, root: Path, details: list) -> str:
    preview = args.get("operation") in {"preview", "local_preview"}
    scope = [room, str(root), args.get("remote"), args["kind"], details]
    fingerprint = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).digest()
    try:
        token = _confirm(fingerprint, preview, str(args.get("token") or ""))
    except ValueError:
        raise ForgeError("预览已使用、已过期或内容已变化，请重新核对。") from None
    return token if preview else ""


def forge_command(cwd: str | Path, *, room_id: str, args: dict) -> dict:
    try:
        root = resolve_git_root(cwd)
        if root is None or not room_id:
            raise ForgeError("请先绑定频道 Git 仓库。")
        op = args.get("operation")
        if op in {"local", "local_preview", "local_apply"}:
            return {"ok": True, **_clean(_local(root, room_id, args))}
        remote = args.get("remote") or "origin"
        if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", remote):
            raise ForgeError("远端名称无效。")
        rc, url, _ = _run_git(root, ["remote", "get-url", remote])
        if rc:
            raise ForgeError("未找到指定远端。")
        host, project = _remote_target(url)
        if host not in {"github.com", "gitlab.com"} or (host == "github.com" and project.count("/") != 1):
            raise ForgeError("仅支持 GitHub.com 和 GitLab.com。")
        repo = Repo(root, host, project)
        if args.get("target") and args["target"] != repo.target:
            raise ForgeError("远程仓库已变化，请重新读取。")
        if op == "list":
            query = "state=opened&scope=all" if repo.lab else "state=open"
            rows = repo.api(f"{repo.requests}?{query}&per_page=100")
            result = {"rows": [repo.pack(row) for row in rows]}
        elif op in {"preview", "apply"}:
            result = repo.change(args, room_id)
        else:
            _, info = repo.current(args)
            if op == "detail":
                result = repo.view(args, info)
            elif op == "comments":
                result = {"comments": repo.comments(info["number"])}
            elif op == "checks":
                result = {"checks": repo.checks(info["headSha"])}
            elif op == "log":
                result = {"log": repo.log(info["headSha"], args.get("jobId"))}
            else:
                raise ForgeError("未知请求。")
        return {"ok": True, "target": repo.target, "lab": repo.lab, **_clean(result)}
    except ForgeError as exc:
        return {"ok": False, "error": str(exc)}
    except (TypeError, ValueError, KeyError, OSError, RuntimeError, AttributeError, subprocess.SubprocessError):
        return {"ok": False, "error": "仓库、分支或返回数据无效。若已确认写入，请先核对实际状态，避免重复操作。"}

def _local(root: Path, room: str, args: dict) -> dict:
    """No reset/clean/force. All local writes are bound to the inspected index and HEAD."""
    import tempfile
    from git_checkpoint_service import _check_path, _git_output, _status_paths
    from workspace_editor import _read, _resolve

    root = root.resolve()
    branch = _branch(root)
    sha = _sha(get_head_commit(root))
    paths = _status_paths(root)
    names = _git_output(root, "for-each-ref", "--format=%(refname:strip=2)", "refs/heads").splitlines()
    merge = _run_git(root, ["rev-parse", "--verify", "MERGE_HEAD"])[1]
    conflicts = {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}
    entries = [{"path": p, "xy": xy, "conflict": xy in conflicts} for p, xy in paths.items()]
    info = dict(branch=branch, headSha=sha, merging=bool(merge))
    if args["operation"] == "local":
        return {**info, "files": entries, "branches": names}
    if args.get("headSha") != sha or args.get("branch") != branch:
        raise ForgeError("分支或本地提交已变化，请重新检查。")
    branch_target = str(args.get("branchName") or "")
    kind, path = args["kind"], args.get("path")
    key = [info, merge, _git_output(root, "ls-files", "--stage", "-z"), entries]
    backup = ""
    original = None
    if kind in {"stage", "unstage", "ours", "theirs"}:
        _check_path(path)
        if path not in paths:
            raise ForgeError("文件状态已变化，请重新加载。")
        conflict = paths[path] in conflicts
        if kind in {"ours", "theirs"} and not conflict:
            raise ForgeError("文件没有合并冲突。")
        if kind == "unstage" and (conflict or paths[path][0] in " ?"):
            raise ForgeError("请选择已暂存且没有冲突的文件。")
        if (root / path).is_symlink():
            raise ForgeError("不对符号链接进行写入操作。")
        if (root / path).exists():
            file = _resolve(root, path)
            if conflict:
                original, stamp, _ = _read(file)
                if kind == "stage" and re.search(br"(?m)^(?:<<<<<<<|=======|>>>>>>>)(?: |$|\r)", original):
                    raise ForgeError("文件仍含冲突标记，请先处理并保存。")
            else:
                if not file.is_file():
                    raise ForgeError("请选择普通文件。")
                stamp = _git_output(root, "hash-object", "--no-filters", "--", path).strip()
        else:
            if kind in {"ours", "theirs"}:
                raise ForgeError("该冲突文件不存在，请手动处理。")
            stamp = "deleted"
        key += [path, stamp]
        if kind == "stage":
            command = ["add", "-A", "--", path]
        elif kind == "unstage":
            command = ["restore", "--staged", "--", path]
        else:
            command = ["restore", "--worktree", "--" + kind, "--", path]
    elif kind == "finish":
        if not merge or any(f["conflict"] or f["xy"][1] != " " for f in entries):
            raise ForgeError("存在未解决、未暂存文件或当前没有进行中的合并。")
        command = ["commit", "--no-edit"]
    elif kind in {"branch", "switch", "combine"}:
        if paths or merge:
            raise ForgeError("请先提交或处理工作区中的改动。")
        if (branch_target == branch or branch_target.startswith("-") or not branch_target
                or _run_git(root, ["check-ref-format", "refs/heads/" + branch_target])[0]):
            raise ForgeError("分支名无效或与当前分支一致。")
        if kind == "branch":
            if branch_target in names:
                raise ForgeError("分支已存在。")
            command = ["switch", "-c", branch_target]
        else:
            if branch_target not in names:
                raise ForgeError("未找到本地分支。")
            tip = _sha(_git_output(root, "rev-parse", "--verify", "refs/heads/" + branch_target).strip())
            key.append(tip)
            if kind == "switch":
                command = ["checkout", "--no-guess", "--no-overwrite-ignore", branch_target]
            else:
                if not _git_output(root, "rev-list", "-1", "HEAD.." + tip, "--").strip():
                    raise ForgeError("该分支没有可合入内容。")
                command = ["merge", "--no-overwrite-ignore", "--no-ff", "--no-commit", tip]
        key.append(branch_target)
    else:
        raise ForgeError("不支持的本地操作。")
    token = _authorize(args, room, root, key)
    if token:
        return {"preview": True, "token": token, **info}
    if original is not None and kind in {"ours", "theirs"}:
        gitdir = Path(_git_output(root, "rev-parse", "--absolute-git-dir").strip()).resolve()
        with tempfile.NamedTemporaryFile(prefix="hub-resolution-", suffix=".bak", dir=gitdir, delete=False) as f:
            f.write(original)
            backup = f.name
    rc, _, _ = _run_git(root, ["--literal-pathspecs", *command], timeout=60)
    if rc:
        msg = "本地操作失败，请检查工作区、索引及分支状态。"
        if kind == "combine" and _run_git(root, ["rev-parse", "--verify", "MERGE_HEAD"])[0] == 0:
            msg = "已进入合并冲突，请检查文件并处理后完成合并。"
        if backup:
            msg += " 备份保存在 " + scrub(backup)
        raise ForgeError(msg)
    if kind in {"switch", "branch"} and _branch(root) != branch_target:
        raise ForgeError("目标分支未生效，请重新读取本地状态。")
    return {"preview": False, "branch": _branch(root), "backup": backup}
