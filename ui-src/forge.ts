import type { GitPanelHost } from "./git-panel";
import { openSelectiveRestore } from "./selective-restore";

type Args = Record<string, unknown>;
type Pull = {
  number: number; title: string; source: string; base: string; headSha: string;
  baseSha: string; author: string; state: string; draft: boolean;
};
type Patch = { path: string; oldPath: string; patch: string };
type Check = { name: string; status: string; jobId?: number };
type Comment = { author: string; body: string; date: string; state: string; path: string; line?: number };
type LocalFile = { path: string; xy: string; conflict: boolean };
type Result = Args & {
  target?: string; lab?: boolean; request?: Pull; rows?: Pull[]; files?: Patch[];
  checks?: Check[]; comments?: Comment[]; branches?: string[]; branch?: string; headSha?: string;
};

function add<K extends keyof HTMLElementTagNameMap>(
  parent: HTMLElement, tag: K, cls = "", text = "",
): HTMLElementTagNameMap[K] {
  const el = document.createElement(tag);
  el.className = cls;
  el.textContent = text;
  parent.appendChild(el);
  return el;
}

const short = (sha?: string) => sha?.slice(0, 10) || "—";
const describe = (pr: Pull) => "#" + pr.number + "  " + pr.title + "\n" + pr.author + " · " +
  pr.source + " → " + pr.base + " · " + (pr.draft ? "草稿 · " : "") + pr.state + " · " + short(pr.headSha);

export function openForge(host: GitPanelHost, isCurrent: () => boolean): void {
  const roomId = host.getRoomId();
  const dialog = add(document.body, "dialog", "hub-forge");
  dialog.setAttribute("aria-label", "版本管理和远程审核");
  const top = add(dialog, "div", "forge-tools forge-top");
  add(top, "strong", "", "版本管理 · PR / MR / CI");
  const body = add(dialog, "div", "forge-body");
  const nav = add(body, "div", "forge-stack forge-nav");
  const detail = add(body, "div", "forge-stack forge-detail");
  const footer = add(dialog, "div");
  const notice = add(dialog, "div", "forge-status forge-note");
  notice.setAttribute("role", "status");
  let busy = false, closed = false;
  const valid = () => !closed && isCurrent() && host.getRoomId() === roomId;

  function status(text: string, error = false): void {
    notice.textContent = text;
    notice.className = "forge-status " + (error ? "forge-error" : "forge-note");
  }
  function button(parent: HTMLElement, text: string, click: () => unknown, cls = "sw-control"): HTMLButtonElement {
    const el = add(parent, "button", cls, text);
    el.type = "button";
    el.onclick = () => {
      if (busy) return;
      if (!valid()) { status("频道已变化，请关闭后重新打开。", true); return; }
      void click();
    };
    return el;
  }
  function lock(on: boolean): void {
    top.inert = body.inert = on;
  }
  async function run(operation: string, args: Args, done: (result: Result) => void): Promise<void> {
    if (busy || !valid()) return;
    busy = true;
    lock(true);
    footer.replaceChildren();
    status(operation.endsWith("apply") ? "正在执行已确认操作…" : "正在核对仓库和版本…");
    try {
      const result = await host.callTool("collab_set_pipeline", {
        ...args, action: "git_forge", operation, roomId,
      }) as Result;
      if (!valid()) throw new Error("频道已变化，请重新检查远程和本地状态。");
      if (result.ok !== true) throw new Error(String(result.error || "操作未获确认"));
      status("已读取。仅在点击时刷新，远程操作不会自动重试。");
      done(result);
    } catch (error) {
      status(String(error), true);
    } finally {
      busy = false;
      lock(footer.childElementCount > 0);
    }
  }

  function preview(title: string, args: Args, local = false): void {
    const prefix = local ? "local_" : "";
    void run(prefix + "preview", args, res => {
      if (res.preview !== true || !res.token) throw new Error("预览缺少确认凭证。");
      const box = add(footer, "div", "forge-confirm");
      const pr = res.request;
      const note = [title, local ? "本地分支 " + res.branch : res.target,
        pr ? (pr.number ? "#" + pr.number + " · " : "") + pr.title + "\n" + pr.source + " → " + pr.base : "",
        "提交 " + (pr?.headSha || res.headSha), pr?.baseSha ? "基线 " + pr.baseSha : "",
        args.path ? String(args.path) + (args.line ? " · " + args.side + " " + args.line : "") : "",
        args.branchName, args.body,
      ].filter(Boolean).join("\n");
      add(box, "pre", "forge-log", note);
      const controls = add(box, "div", "forge-tools");
      button(controls, "取消", () => { footer.replaceChildren(); lock(false); status("已取消。"); });
      button(controls, local ? "确认修改本地仓库" : "确认发送到远程平台", () => {
        void run(prefix + "apply", { ...args, token: res.token }, result => {
          if (result.preview !== false) throw new Error("执行结果未确认，请手动核对。");
          detail.replaceChildren();
          nav.replaceChildren();
          add(detail, "strong", "forge-label", "操作已完成");
          add(detail, "div", "forge-note", title + (result.request?.number ? " · #" + result.request.number : ""));
          if (result.backup) add(detail, "pre", "forge-log", "修改前文件备份\n" + String(result.backup));
          status(local ? "请点击本地状态复查。" : "请手动重新读取远端，确认最新状态。");
        });
      });
      status("请核对完整操作内容，五分钟内仅可确认一次。");
    });
  }

  function localState(): void {
    void run("local", {}, result => {
      nav.replaceChildren();
      detail.replaceChildren();
      const context = { branch: result.branch, headSha: result.headSha };
      add(nav, "strong", "forge-label", "当前分支 · " + context.branch);
      add(nav, "div", "forge-note", "HEAD " + short(context.headSha));
      button(nav, "新建并切换分支…", () => {
        const branchName = window.prompt("从当前 HEAD 创建分支")?.trim();
        if (branchName) preview("新建并切换分支", { ...context, kind: "branch", branchName }, true);
      });
      for (const branchName of result.branches || []) {
        if (branchName === context.branch) continue;
        const block = add(nav, "div", "forge-row");
        add(block, "div", "forge-label", branchName);
        const row = add(block, "div", "forge-tools");
        button(row, "切换…", () => preview("切换本地分支", { ...context, kind: "switch", branchName }, true));
        button(row, "合入当前…", () => preview("合入当前分支，保留待检查的变更，不自动提交。冲突时需手动处理。",
          { ...context, kind: "combine", branchName }, true));
      }
      const files = (result.files || []) as unknown as LocalFile[];
      add(detail, "strong", "forge-label", "本地变更 · " + files.length + " 项");
      if (result.merging) {
        add(detail, "div", "forge-note", "合并尚未完成。请先在文件编辑器中保存解决方案，或选用冲突一方，再标为已解决。");
        button(detail, "完成合并…", () => preview("提交当前已解决并暂存的合并结果", { ...context, kind: "finish" }, true));
      }
      for (const file of files) {
        const block = add(detail, "div", "forge-row");
        add(block, "div", "forge-label", (file.conflict ? "冲突 · " : "") + file.xy + "  " + file.path);
        const controls = add(block, "div", "forge-tools");
        const action = (label: string, kind: string, note = "") => button(controls, label + "…",
          () => preview(label + note, { ...context, path: file.path, kind }, true));
        if (file.conflict) {
          action("使用当前分支", "ours", " · 将备份后覆盖冲突文件，完成后仍需检查和暂存");
          action("使用合入分支", "theirs", " · 将备份后覆盖冲突文件，完成后仍需检查和暂存");
          action("标为已解决", "stage", " · 将当前文件写入索引");
        } else {
          if (file.xy[1] !== " ") action("暂存", "stage");
          if (!" ?".includes(file.xy[0])) action("取消暂存", "unstage");
        }
      }
      if (!files.length) add(detail, "div", "forge-note", "没有未提交的文件变化。");
    });
  }

  function renderPatch(parent: HTMLElement, file: Patch, context: Args, draft: HTMLTextAreaElement): void {
    parent.replaceChildren();
    const code = add(parent, "div", "forge-log forge-diff");
    let before = 0, after = 0, hunk = false;
    for (const line of file.patch.split(/\r?\n/)) {
      const match = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
      if (match) {
        before = Number(match[1]);
        after = Number(match[2]);
        hunk = true;
      }
      if (!hunk || !/^[ +\-]/.test(line)) {
        add(code, "div", "forge-note", line);
        continue;
      }
      const removed = line.startsWith("-"), added = line.startsWith("+");
      const number = removed ? before : after;
      if (!added) before++;
      if (!removed) after++;
      const text = String(number).padStart(5) + "  " + line;
      if (!added && !removed) {
        add(code, "div", "", text);
        continue;
      }
      const btn = button(code, text, () => {
        const body = window.prompt(file.path + " · 第 " + number + " 行\n填写行内批注，下一步预览。", draft.value)?.trim();
        if (body) preview("发布行内批注", {
          ...context, kind: "inline", body, path: file.path, oldPath: file.oldPath, line: number,
          side: removed ? "LEFT" : "RIGHT",
        });
      }, added ? "added" : "deleted");
      btn.title = "点击预览行内批注";
    }
  }
  function showDetail(remote: string, res: Result): void {
    if (!res.request) throw new Error("未返回请求详情。");
    const item = res.request;
    const context = { remote, target: res.target, number: item.number, headSha: item.headSha, baseSha: item.baseSha };
    detail.replaceChildren();
    add(detail, "strong", "forge-label", describe(item));
    add(detail, "div", "forge-note", res.target + " · " + item.headSha);
    const tabs = add(detail, "div", "forge-tools");
    const panel = add(detail, "div");
    const draft = add(detail, "textarea", "input-sm");
    draft.placeholder = "评论或审核意见。点击差异中的增删行可添加行内批注。";
    const controls = add(detail, "div", "forge-tools");
    const act = (title: string, kind: string) => button(controls, title + "…", () => {
      if (draft.value.trim() && (kind === "merge" || (res.lab && kind !== "comment"))) {
        status("此操作不带正文，请先单独发送评论或清空文本。", true);
        return;
      }
      preview(title, { ...context, kind, body: draft.value.trim() });
    });
    act("发布评论", "comment");
    act("请求修改", "changes");
    act("批准", "approve");
    act("合入目标分支", "merge");
    function files(): void {
      panel.replaceChildren();
      const rows = res.files || [];
      if (!rows.length) { add(panel, "div", "forge-note", "没有可供审阅的文件。"); return; }
      const select = add(panel, "select", "input-sm");
      for (const row of rows) add(select, "option", "", row.path);
      add(panel, "div", "forge-note", "点击增删行写批注 · " + rows.length + " 个文件" + (res.more ? " · 最多显示 3000 项" : ""));
      const content = add(panel, "div");
      select.onchange = () => renderPatch(content, rows[select.selectedIndex], context, draft);
      renderPatch(content, rows[0], context, draft);
    }
    button(tabs, "差异", files);
    button(tabs, "读取讨论", () => run("comments", context, r => {
      panel.replaceChildren();
      add(panel, "div", "forge-note", "讨论与审核 · 最多显示 100 条");
      for (const row of r.comments || []) {
        add(panel, "pre", "forge-log", [row.author, row.date, row.state, row.path, row.line].filter(Boolean).join(" · ") + "\n" + row.body);
      }
    }));
    button(tabs, "读取 CI 检查", () => run("checks", context, r => {
      panel.replaceChildren();
      add(panel, "div", "forge-note", "检查项 · " + (r.checks || []).length + " · 最多 100 项，点击可用任务读取日志");
      const jobs = add(panel, "div", "forge-tools");
      const logs = add(panel, "div");
      for (const job of r.checks || []) {
        const label = job.status + " · " + job.name;
        if (!job.jobId) { add(jobs, "span", "forge-note", label); continue; }
        button(jobs, label, () => run("log", { ...context, jobId: job.jobId }, log => {
          logs.replaceChildren();
          add(logs, "strong", "forge-label", label);
          add(logs, "pre", "forge-log", String(log.log || "暂无日志。"));
        }));
      }
    }));
    files();
  }
  function list(remote: string): void {
    void run("list", { remote }, result => {
      nav.replaceChildren();
      detail.replaceChildren();
      add(nav, "strong", "forge-label", String(result.target));
      add(nav, "div", "forge-note", "开放的 " + (result.lab ? "MR" : "PR") + " · 最多 100 条");
      add(detail, "div", "forge-note", result.rows?.length ? "点击请求，读取文件差异和版本信息。" : "当前没有开放的请求。");
      for (const item of result.rows || []) {
        const btn = button(nav, describe(item), () => run("detail", {
          remote, target: result.target, number: item.number, headSha: item.headSha, baseSha: item.baseSha,
        }, res => {
          nav.querySelectorAll("button").forEach(other => other.classList.toggle("active", other === btn));
          showDetail(remote, res);
        }), "forge-row");
      }
    });
  }

  button(top, "本地状态", localState);
  button(top, "恢复单文件", () => openSelectiveRestore(host, valid));
  const remote = add(top, "input", "input-sm");
  remote.value = "origin";
  remote.setAttribute("aria-label", "远程仓库名称");
  button(top, "读取 PR / MR", () => list(remote.value.trim() || "origin"));
  button(top, "新建请求…", () => {
    const base = window.prompt("远程目标分支（会联网核对当前分支是否已推送）", "main")?.trim();
    if (!base) return;
    const title = window.prompt("PR / MR 标题")?.trim();
    if (!title) return;
    const body = window.prompt("说明（可选）", "");
    if (body !== null) preview("新建远程合并请求", { remote: remote.value.trim() || "origin", kind: "create", base, title, body });
  });
  const close = add(top, "button", "sw-control", "关闭");
  close.onclick = () => { if (!busy) dialog.close(); };
  dialog.oncancel = ev => { if (busy) ev.preventDefault(); };
  dialog.onclose = () => { closed = true; dialog.remove(); };
  add(nav, "strong", "forge-label", "本地 Git");
  add(nav, "div", "forge-note", "检查工作区、暂存文件、新建或切换分支、处理合并冲突。");
  button(nav, "查看本地状态", localState);
  add(detail, "strong", "forge-label", "GitHub · GitLab");
  add(detail, "div", "forge-note", "通过已登录的 gh 或 glab 查看远程请求、讨论、CI 状态和日志。只在点击时联网。修改仓库或发送审核前均需预览并再次确认。");
  status("尚未连接远程仓库。");
  dialog.showModal();
}
