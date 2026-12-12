import type { ReviewCard } from "./review-diff";

export interface GitFileEntry {
  path: string;
  status: string;
  xy: string;
  staged: boolean;
  untracked: boolean;
  added: number;
  deleted: number;
  netChanged?: boolean;
  diff?: string;
  previousPath?: string;
}

export interface GitStatusPayload {
  ok?: boolean;
  error?: string;
  isGitRepo: boolean;
  branches?: string[];
  repoRoot?: string;
  branch?: string;
  headSha?: string;
  isWorktree?: boolean;
  mainRepoRoot?: string;
  aheadCount?: number;
  files?: GitFileEntry[];
  fileCount?: number;
  totalAdded?: number;
  totalDeleted?: number;
  recentCommits?: string[];
}

export interface HubCheckpoint {
  id: string;
  roomId: string;
  msgSeq: number;
  taskId: string;
  label: string;
  sender: string;
  cwd: string;
  gitRef: string;
  commitSha: string;
  headSha: string;
  branch: string;
  summary: string;
  createdAtMs: number;
}

export interface GitPanelHost {
  callTool: (name: string, args: Record<string, unknown>) => Promise<Record<string, unknown>>;
  getRoomId: () => string;
  showHint: (text: string, ttlMs?: number) => void;
  insertFeedback?: (text: string, roomId: string) => void;
  refreshRoom: () => Promise<void>;
}

interface PullRequest {
  number: number;
  title: string;
  state: string;
  draft: boolean;
  author: string;
  head: string;
  base: string;
  headSha: string;
  decision: string;
}

interface ReviewChoice {
  source: "checkpoint" | "branch" | "commit" | "pr";
  pr?: PullRequest;
  target?: string;
  ref?: string;
  checkpointId?: string;
  endCheckpointId?: string;
}

const FILES_PER_PAGE = 50;

function fmtClock(ms: number): string {
  if (!ms) return "";
  try {
    const d = new Date(ms);
    const pad = (n: number) => String(n).padStart(2, "0");
    return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  } catch {
    return "";
  }
}

export class GitDiffPanelController {
  private readonly root: HTMLElement;
  private readonly host: GitPanelHost;
  private status: GitStatusPayload | null = null;
  private checkpoints: HubCheckpoint[] = [];
  private roomWorktreeBranch = "";
  private selectedFile = "";
  private selectedDiffText = "";
  private loading = false;
  private loadingDiff = false;
  private commitDraft = "";
  private renderedOnce = false;
  private roomId: string;
  private generation = 0;
  private statusRequest = 0;
  private diffRequest = 0;
  private writing = false;
  private review: ReviewChoice | null = null;
  private reviewed: GitStatusPayload | null = null;
  private picked = new Set<string>();
  private previewPaths: string[] = [];
  private page = 0;
  private composing = false;
  private previewing = false;
  private prList: {remote: string; target: string; rows: PullRequest[]} | null = null;
  private prRequest = 0;
  private prBusy = false;
  private viewError = "";
  private cards: ReviewCard[] = [];


  constructor(root: HTMLElement, host: GitPanelHost) {
    this.root = root;
    this.host = host;
    this.roomId = host.getRoomId();
  }

  public resetWorkspace(): void {
    this.cards = [];
    this.roomId = this.host.getRoomId();
    this.generation++;
    this.prRequest++;
    this.prList = null;
    this.prBusy = this.previewing = this.composing = false;
    this.reviewed = this.review = null;
    this.picked.clear();
    this.page = 0;
    this.previewPaths = [];
    this.viewError = "";
    this.status = null;
    this.checkpoints = [];
    this.roomWorktreeBranch = "";
    this.commitDraft = "";
    this.writing = this.loading = this.renderedOnce = false;
    this.clearDiff();
    this.render();
  }

  private clearDiff(): void {
    this.diffRequest++;
    this.selectedFile = this.selectedDiffText = "";
    this.loadingDiff = false;
  }

  private isCurrent(generation: number): boolean {
    return generation === this.generation && this.roomId === this.host.getRoomId();
  }

  public async refresh(silent = false): Promise<void> {
    if (this.roomId !== this.host.getRoomId()) this.resetWorkspace();
    if (this.writing || (silent && this.loading)) return;
    const generation = this.generation;
    const request = ++this.statusRequest;
    const current = () => this.isCurrent(generation) && this.statusRequest === request;
    this.loading = true;
    if (!this.renderedOnce && !silent) this.render();
    try {
      const res = await this.host.callTool("collab_set_pipeline", {
        action: "git_status",
        roomId: this.roomId,
      });
      if (!current()) return;
      if (res.ok === false || (res.roomId && res.roomId !== this.roomId)) {
        throw new Error(String(res.error || "频道不匹配"));
      }
      const status = (res.git as GitStatusPayload) || { isGitRepo: false, files: [] };
      if (status.ok === false) throw new Error(status.error || "无法读取 Git 工作区");
      this.status = status;
      this.checkpoints = Array.isArray(res.checkpoints)
        ? (res.checkpoints as HubCheckpoint[]).filter((cp) => cp.roomId === this.roomId) : [];
      this.roomWorktreeBranch = typeof res.roomWorktreeBranch === "string" ? res.roomWorktreeBranch : "";
      if (this.review && this.review.source !== "pr") {
        if (this.review.source === "checkpoint") {
          const cp = this.checkpoints.find((row) => row.id === this.review?.checkpointId);
          if (cp) this.review = this.turnChoice(cp);
        }
        const reviewed = await this.host.callTool("collab_set_pipeline", {
          action: "git_review", roomId: this.roomId, ...this.review,
        });
        if (!current()) return;
        if (reviewed.ok !== true || !Array.isArray(reviewed.files)) {
          throw new Error(String(reviewed.error || "无法读取所选来源"));
        }
        this.reviewed = { ...reviewed, isGitRepo: true } as GitStatusPayload;
      }
      this.viewError = "";
      const files = (this.review ? this.reviewed : this.status)?.files || [];
      const selectable = new Set((this.status.files || []).filter(f => f.netChanged !== false).map(f => f.path));
      for (const name of this.picked) {
        if (!selectable.has(name)) {
          this.picked.delete(name);
          this.previewPaths = [];
        }
      }
      this.page = Math.min(this.page, Math.max(0, Math.ceil(files.length / FILES_PER_PAGE) - 1));
      if (this.selectedFile && !files.some((f) => f.path === this.selectedFile)) this.clearDiff();
      if (files.length) {
        void this.loadFileDiff(this.selectedFile || files[this.page * FILES_PER_PAGE].path, silent);
      }
      this.renderedOnce = true;
    } catch (err) {
      if (current()) {
        this.viewError = String(err);
        this.clearDiff();
        if (!silent) this.host.showHint(`读取 Git 变更失败：${String(err)}`, 3200);
      }
    } finally {
      if (current()) {
        this.loading = false;
        this.render();
      }
    }
  }

  private async loadFileDiff(path: string, silent = false): Promise<void> {
    const generation = this.generation;
    if (!this.isCurrent(generation) || this.writing) return;
    const request = ++this.diffRequest;
    const current = () => this.isCurrent(generation) && this.diffRequest === request && this.selectedFile === path;
    if (this.review?.source === "pr") {
      // No automatic network reads during polling, pagination or drill-down.
      this.selectedFile = path;
      this.selectedDiffText = this.reviewed?.files?.find(f => f.path === path)?.diff || "无可用文本差异";
      this.loadingDiff = false;
      this.render();
      return;
    }
    const reload = silent && this.selectedFile === path && !!this.selectedDiffText;
    this.selectedFile = path;
    if (!reload) {
      this.selectedDiffText = "";
      this.loadingDiff = true;
      this.render();
    }
    try {
      const res = await this.host.callTool("collab_set_pipeline", {
        action: this.review ? "git_review" : "git_file_diff",
        ...this.review,
        roomId: this.roomId,
        path,
      });
      if (!current()) return;
      if (res.ok === false || (res.path && res.path !== path)) {
        this.selectedDiffText = `读取差异失败：${String(res.error || "")}`;
      } else {
        this.selectedDiffText = String(res.diff || "(无文本差异)");
      }
    } catch (err) {
      if (current()) this.selectedDiffText = `读取差异失败：${String(err)}`;
    } finally {
      if (current()) {
        this.loadingDiff = false;
        this.render();
      }
    }
  }

  // A write invalidates any pending reads. An old room's result must never
  // clear a newer room's draft, toggle its controls, or request a refresh.
  private async mutate(
    action: string,
    args: Record<string, unknown>,
    label: string,
    message: (res: Record<string, unknown>) => string,
    refreshRoom = false,
  ): Promise<void> {
    const generation = this.generation;
    if (!this.isCurrent(generation) || this.writing) return;
    this.prRequest++;
    this.prBusy = false;
    this.writing = true;
    this.statusRequest++;
    this.loading = false;
    this.clearDiff();
    this.render();
    let succeeded = false;
    try {
      const res = await this.host.callTool("collab_set_pipeline", { action, roomId: this.roomId, ...args });
      if (!this.isCurrent(generation)) return;
      if (res.ok !== true) throw new Error(String(res.error || "后端未确认操作结果"));
      this.host.showHint(message(res), 3000);
      succeeded = true;
    } catch (err) {
      if (this.isCurrent(generation)) this.host.showHint(`${label}失败：${String(err)}`, 5000);
    } finally {
      if (this.isCurrent(generation)) {
        this.writing = false;
        this.render();
        await this.refresh(true);
      }
    }
    if (succeeded && refreshRoom && this.isCurrent(generation)) {
      try {
        await this.host.refreshRoom();
      } catch (err) {
        if (this.isCurrent(generation)) this.host.showHint(`频道刷新失败：${String(err)}`, 3800);
      }
    }
  }

  private async createManualCheckpoint(): Promise<void> {
    await this.mutate("checkpoint_create", { label: "手动快照" }, "创建快照",
      () => "✓ 已保存工作区隐形 Git 快照（不污染 git log）");
  }

  private async runCommit(msg: string, confirmed = false): Promise<void> {
    const clean = msg.trim();
    if (!clean) {
      this.host.showHint("请先填写提交说明", 2200);
      return;
    }
    if (this.review || this.viewError) return;
    if (!confirmed && this.status) {
      if (!this.picked.size) {
        this.host.showHint("请勾选要提交的文件。", 2200);
        return;
      }
      this.previewPaths = Array.from(this.picked);
      this.render();
      return;
    }
    const files = [...this.previewPaths];
    this.previewPaths = [];
    await this.mutate("git_commit", { commitMessage: clean, files }, "提交", (res) => {
      this.commitDraft = "";
      this.picked.clear();
      return `✓ 已提交 ${String(res.commitSha || "")} · ${files.length} 个文件`;
    });
  }

  private async editFile(path = "", line = 1): Promise<void> {
    const generation = this.generation;
    const current = () => this.isCurrent(generation);
    if (!current() || this.writing) return;
    if (!(window as Window & { __HUB_STANDALONE__?: unknown }).__HUB_STANDALONE__ ||
        !["127.0.0.1", "localhost"].includes(location.hostname)) {
      this.host.showHint("请在本机独立协同台窗口使用文件编辑器。", 3600);
      return;
    }
    try {
      const { openWorkspaceEditor } = await import("./workspace-editor");
      if (!current()) return;
      await openWorkspaceEditor(this.host, current, () => {
        if (current()) void this.refresh(false);
      }, this.status?.repoRoot, path, line);
    } catch (err) {
      if (current()) this.host.showHint(`打开编辑器失败：${String(err)}`, 4000);
    }
  }

  private async readPullRequests(prNumber?: number): Promise<void> {
    const generation = this.generation;
    if (this.writing || this.prBusy || !this.isCurrent(generation)) return;
    const remote = prNumber ? this.prList?.remote :
      window.prompt("联网只读 · 输入 GitHub 远程仓库名称以列出同仓 PR", this.prList?.remote || "origin")?.trim();
    if (!remote) return;
    const request = ++this.prRequest;
    const current = () => this.isCurrent(generation) && this.prRequest === request;
    this.prBusy = true;
    this.render();
    try {
      const res = await this.host.callTool("collab_set_pipeline", {
        action: "git_publish", roomId: this.roomId, remote, prNumber,
        operation: prNumber ? "review_pr" : "list_pr",
      });
      if (!current()) return;
      if (res.ok !== true || !res.target) throw new Error(String(res.error || "没有收到 PR 数据"));
      if (!prNumber) {
        if (!Array.isArray(res.pullRequests)) throw new Error("无效的 PR 列表");
        this.prList = { remote, target: String(res.target), rows: res.pullRequests as PullRequest[] };
      } else {
        const pr = res.pr as PullRequest;
        if (pr?.number !== prNumber || this.prList?.target !== res.target || !Array.isArray(res.files)) {
          throw new Error("远程仓库或 PR 已变化，请重新加载列表。");
        }
        this.statusRequest++;
        this.loading = false;
        this.clearDiff();
        this.viewError = "";
        this.review = { source: "pr", ref: String(prNumber), pr, target: String(res.target) };
        this.reviewed = { ...res, isGitRepo: true } as GitStatusPayload;
        this.previewPaths = [];
        this.page = 0;
        const first = this.reviewed.files?.[0];
        if (first) void this.loadFileDiff(first.path);
      }
    } catch (err) {
      if (current()) this.host.showHint(`读取 PR 失败：${String(err)}`, 4800);
    } finally {
      if (current()) {
        this.prBusy = false;
        this.render();
      }
    }
  }

  private renderPullRequests(current: () => boolean): HTMLElement {
    const box = document.createElement("div");
    box.className = "git-section";
    const heading = document.createElement("div");
    heading.className = "git-sec-head";
    heading.textContent = this.prBusy ? "正在读取 GitHub…" : "同仓 PR · " + this.prList?.target;
    const close = document.createElement("button");
    close.type = "button";
    close.className = "sw-control";
    close.textContent = "收起";
    close.onclick = () => {
      if (!current()) return;
      this.prRequest++;
      this.prBusy = false;
      this.prList = null;
      this.render();
    };
    heading.appendChild(close);
    box.appendChild(heading);
    const list = document.createElement("div");
    list.className = "git-cp-list";
    for (const pr of this.prList?.rows || []) {
      const option = document.createElement("button");
      option.type = "button";
      option.className = "git-file-row" + (this.review?.pr?.number === pr.number ? " active" : "");
      option.disabled = this.prBusy;
      option.textContent = `#${pr.number} ${pr.draft ? "草稿 · " : ""}${pr.title}`;
      option.title = `点击联网读取 · ${pr.author} · ${pr.head} → ${pr.base}`;
      option.onclick = () => { if (current()) void this.readPullRequests(pr.number); };
      list.appendChild(option);
    }
    const hint = document.createElement("div");
    hint.className = "git-sec-sub";
    hint.textContent = this.prList?.rows.length
      ? "最近 50 个开放 PR 中的同仓项目。点击读取最新差异，反馈仅写入本地草稿。"
      : this.prBusy ? "仅读取差异，不切换本地分支。" : "最近 50 个开放 PR 中没有同仓项目。";
    box.append(list, hint);
    return box;
  }

  private async publish(operation: "push" | "pr"): Promise<void> {
    const generation = this.generation;
    if (this.writing || this.previewing || !this.isCurrent(generation)) return;
    const remote = window.prompt("远程仓库名称", "origin")?.trim();
    if (!remote) return;
    const pr = operation === "pr";
    const base = pr ? window.prompt("PR 目标分支", "main")?.trim() : "";
    if (pr && !base) return;
    const title = pr ? window.prompt("PR 标题")?.trim() : "";
    if (pr && !title) return;
    const body = pr ? window.prompt("PR 说明（可留空）", "") : "";
    if (body === null) return;
    const args = { remote, base, title, body };
    this.previewing = true;
    try {
      const preview = await this.host.callTool("collab_set_pipeline", {
        action: "git_publish", operation: "preview_" + operation, roomId: this.roomId, ...args,
      });
      if (!this.isCurrent(generation) || this.writing) return;
      if (preview.ok !== true || preview.preview !== true || !preview.confirmHead) {
        throw new Error(String(preview.error || "没有有效的发布预览"));
      }
      const summary = [
        pr ? "预览 · 创建 GitHub PR（需已推送当前分支）" : "预览 · 推送已提交的变更（不强制推送）",
        `远程仓库  ${remote} · ${preview.target}`,
        `分支  ${preview.branch} → ${pr ? base : preview.branch}`,
        `提交  ${preview.headSha}`,
        pr ? `标题  ${title}\n说明  ${body || "（空）"}` : "未提交的工作区文件不会推送。",
        pr ? "确认在远程创建 PR？" : "确认推送至远程仓库？",
      ];
      if (!window.confirm(summary.join("\n\n")) || !this.isCurrent(generation)) return;
      await this.mutate("git_publish", { operation, ...args, confirmHead: preview.confirmHead },
        pr ? "创建 PR" : "推送", (res) => {
          if (res.preview !== false) throw new Error("服务端未确认发布结果。");
          return pr ? `✓ PR 已创建 ${String(res.url || "")}` : `✓ 已推送至 ${preview.target} · ${preview.branch}`;
        });
    } catch (err) {
      if (this.isCurrent(generation)) this.host.showHint(`发布预览失败：${String(err)}`, 4800);
    } finally {
      if (this.isCurrent(generation)) this.previewing = false;
    }
  }

  private async runRollback(cp: HubCheckpoint, restoreFiles: boolean): Promise<void> {
    if (!cp.id || cp.roomId !== this.roomId || !this.isCurrent(this.generation)) {
      this.host.showHint("快照与当前频道不匹配，已取消回滚。", 3600);
      return;
    }
    if (restoreFiles && !window.confirm(
      `确定将文件和对话还原至快照「${cp.label || cp.id}」？\n\n回滚前将自动备份工作区文件。备份不包含被删除的对话。`
    )) return;
    await this.mutate("checkpoint_rollback", { checkpointId: cp.id, restoreFiles }, "回滚", (res) => {
      if (!restoreFiles) return "✓ 已仅回退对话记录（保留当前工作区文件）";
      const restore = res.restoreResult as Record<string, unknown> | undefined;
      const backup = restore?.backupCheckpoint as Record<string, unknown> | undefined;
      if (res.restoredFiles !== true || restore?.ok !== true || backup?.ok !== true || !backup.id) {
        throw new Error("后端未确认文件还原或安全备份，请核对工作区和快照后再操作。");
      }
      return "✓ 工作区文件与对话均已还原（已保存回滚前文件备份）";
    }, true);
  }

  private async mergeWorktree(): Promise<void> {
    await this.mutate("merge_room_worktree", {}, "合入",
      (res) => Number(res.mergedCommits) > 0 ? `✓ 已合入主仓库（${Number(res.mergedCommits)} 个提交）` : "无可合入内容", true);
  }

  private async cleanupWorktree(): Promise<void> {
    if (!window.confirm("清理此频道的独立 Worktree 并切回主仓库目录？（若有未提交/未合入改动会自动拦截）")) return;
    await this.mutate("cleanup_room_worktree", {}, "清理", () => "✓ 已清理独立 Worktree 并切回主仓库", true);
  }

  private turnChoice(cp: HubCheckpoint): ReviewChoice {
    // Automatic checkpoints delimit turns. Manual snapshots compare to the current workspace.
    const automatic = (row: HubCheckpoint) => !["user", "git", "system"].includes(row.sender);
    const newer = this.checkpoints.slice(0, this.checkpoints.indexOf(cp)).reverse();
    const end = automatic(cp) ? newer.find(row => row.branch === cp.branch && automatic(row)) : undefined;
    return { source: "checkpoint", checkpointId: cp.id, endCheckpointId: end?.id };
  }

  private selectReview(choice: ReviewChoice | null): void {
    if (this.writing || !this.isCurrent(this.generation)) return;
    this.statusRequest++;
    if (choice?.source === "pr") return;
    this.prRequest++;
    this.prBusy = false;
    this.review = choice;
    this.reviewed = null;
    this.previewPaths = [];
    this.page = 0;
    this.viewError = "";
    this.clearDiff();
    void this.refresh();
    this.render();
  }

  private sourceTitle(): string {
    if (!this.review) return "工作区";
    const { source, ref, checkpointId, endCheckpointId } = this.review;
    if (source === "pr") return `PR #${ref} · ${this.review.pr?.headSha?.slice(0, 10)} · ${this.review.target}`;
    if (source === "commit") return "提交 " + ref?.slice(0, 10);
    if (source === "branch") return "分支 " + ref + "（自共同祖先）";
    const sequence = (id?: string) => this.checkpoints.find(cp => cp.id === id)?.msgSeq ?? id;
    return `快照 #${sequence(checkpointId)} → ${endCheckpointId ? "#" + sequence(endCheckpointId) : "当前工作区"}`;
  }

  private sourcePicker(st: GitStatusPayload, current: () => boolean): HTMLElement {
    const select = document.createElement("select");
    select.className = "input-sm git-commit-input";
    select.title = "选择审阅来源 · 分支差异以与当前 HEAD 的共同祖先为起点";
    const choices: (ReviewChoice | null)[] = [];
    const option = (name: string, choice: ReviewChoice | null) => {
      const opt = document.createElement("option");
      opt.value = String(choices.length);
      opt.textContent = name;
      opt.selected = choice?.source === this.review?.source && choice?.ref === this.review?.ref &&
        choice?.checkpointId === this.review?.checkpointId;
      choices.push(choice);
      select.appendChild(opt);
    };
    option("工作区 · 相对 HEAD 的净变化", null);
    for (const cp of this.checkpoints) {
      const choice = this.turnChoice(cp);
      option(`快照 #${cp.msgSeq} · ${cp.label || cp.id} → ${choice.endCheckpointId ? "下一轮" : "当前工作区"}`, choice);
    }
    for (const ref of st.branches || []) {
      if (ref !== st.branch) option("分支 · " + ref, { source: "branch", ref });
    }
    for (const entry of st.recentCommits || []) {
      const ref = entry.split(" ")[0];
      option(`提交 · ${ref.slice(0, 9)}${entry.slice(ref.length, ref.length + 90)}`, { source: "commit", ref });
    }
    if (this.review && !choices.some(c => c?.source === this.review?.source && c?.ref === this.review?.ref &&
        c?.checkpointId === this.review?.checkpointId)) option(this.sourceTitle(), this.review);
    select.onchange = () => { if (current()) this.selectReview(choices[Number(select.value)]); };
    const bySha = document.createElement("button");
    bySha.type = "button";
    bySha.className = "sw-control";
    bySha.textContent = "查提交";
    bySha.onclick = () => {
      if (!current()) return;
      const ref = window.prompt("输入本地分支上提交的 SHA（至少 7 位）")?.trim();
      if (ref) this.selectReview({ source: "commit", ref });
    };
    const row = document.createElement("div");
    row.className = "git-commit-row";
    row.append(select, bySha);
    return row;
  }

  private async reviewFiles(): Promise<void> {
    const generation = this.generation, source = this.sourceTitle(), review = this.review;
    const root = this.status?.repoRoot;
    const current = () => this.isCurrent(generation) && !this.writing && root === this.status?.repoRoot &&
      this.sourceTitle() === source;
    const files = (review ? this.reviewed : this.status)?.files || [];
    const path = this.selectedFile;
    if (!current()) return;
    try {
      const { openReview } = await import("./review-diff");
      if (!current()) return;
      openReview({
        files, path, source, current, cards: this.cards,
        load: async name => {
          if (!current()) throw new Error("审阅来源已改变");
          if (review?.source === "pr") return files.find(f => f.path === name)?.diff || "此文件无可用补丁";
          const result = await this.host.callTool("collab_set_pipeline", {
            action: review ? "git_review" : "git_file_diff", ...review, path: name, roomId: this.roomId,
          });
          if (result.ok !== true || (result.path && result.path !== name) || !current()) {
            throw new Error(String(result.error || "文件或审阅来源已改变"));
          }
          return String(result.diff || "无文本差异");
        },
        edit: review ? undefined : (name, line) => { if (current()) void this.editFile(name, line); },
        submit: this.host.insertFeedback ? text => {
          if (!current()) return false;
          this.host.insertFeedback!(text, this.roomId);
          return true;
        } : undefined,
        close: () => { if (current()) this.render(); },
      });
    } catch (err) {
      if (current()) this.host.showHint("打开审阅失败 " + String(err), 4000);
    }
  }

  private renderDiffBody(diffText: string): HTMLElement {
    const pre = document.createElement("div");
    pre.className = "git-diff-code";
    const path = this.selectedFile;
    const generation = this.generation;
    const request = this.diffRequest;
    const previousPath = this.reviewed?.files?.find(f => f.path === path)?.previousPath;
    const source = this.sourceTitle();
    let oldLine = 0, newLine = 0, inHunk = false;
    for (const ln of diffText.split(/\r?\n/)) {
      const row = document.createElement("div");
      row.className = "git-diff-line";
      const hunk = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(ln);
      if (hunk) {
        oldLine = Number(hunk[1]);
        newLine = Number(hunk[2]);
        inHunk = true;
        row.classList.add("hunk");
      } else if (inHunk && /^[ +\-]/.test(ln)) {
        const removed = ln.startsWith("-");
        const line = removed ? oldLine : newLine;
        if (removed) row.classList.add("del");
        if (ln.startsWith("+")) row.classList.add("add");
        if (!ln.startsWith("+")) oldLine++;
        if (!removed) newLine++;
        if (this.host.insertFeedback) {
          const location = `${removed && previousPath ? previousPath : path}:${line}${removed ? "（旧版）" : ""}`;
          const editable = !removed && !this.review;
          row.title = location + " · 点击写反馈" + (editable ? " · Shift + 点击定位编辑" : "");
          row.tabIndex = 0;
          if (row.style) row.style.cursor = "pointer";
          row.onclick = (ev) => {
            if (!this.isCurrent(generation) || request !== this.diffRequest || this.writing) return;
            if (editable && ev.shiftKey) { void this.editFile(path, line); return; }
            const text = window.prompt(`反馈到输入框 · ${location}\n${ln.slice(0, 200)}`)?.trim();
            if (!text || !this.isCurrent(generation) || request !== this.diffRequest) return;
            this.host.insertFeedback?.(`【Git 审阅 · ${source}】${location}\n> ${ln.slice(0, 500)}\n${text}`, this.roomId);
          };
          row.onkeydown = (ev) => {
            if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); row.click(); }
          };
          row.textContent = `${String(line).padStart(4)}  ${ln}`;
        }
      } else {
        row.classList.add("meta");
      }
      if (!row.textContent) row.textContent = ln || " ";
      pre.appendChild(row);
    }
    return pre;
  }

  public render(): void {
    const generation = this.generation;
    const current = () => this.isCurrent(generation) && !this.writing;
    if (this.composing && !this.writing) return;
    const button = (text: string, click: () => void) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "sw-control";
      btn.textContent = text;
      btn.onclick = () => { if (current()) click(); };
      return btn;
    };
    const draft = this.root.querySelector?.<HTMLInputElement>("input.git-commit-input");
    const selection = draft && draft === document.activeElement ? [draft.selectionStart, draft.selectionEnd] : null;
    const scroll = [".git-file-list", ".git-diff-code", ".git-cp-list"].map(selector => {
      const old = this.root.querySelector?.<HTMLElement>(selector);
      return { selector, top: old?.scrollTop || 0, left: old?.scrollLeft || 0 };
    });
    this.root.innerHTML = "";
    const wrap = document.createElement("div");
    wrap.className = "git-panel-wrap";

    // Header
    const head = document.createElement("div");
    head.className = "git-panel-head";
    const branchInfo = document.createElement("div");
    branchInfo.className = "git-branch-pill";
    const st = this.status;
    if (st && st.isGitRepo) {
      branchInfo.textContent = `${st.isWorktree ? "🌿 WT · " : "⎇ "}${st.branch || "HEAD"}${st.headSha ? ` (${st.headSha})` : ""}`;
      branchInfo.title = st.repoRoot || "";
    } else {
      branchInfo.textContent = this.loading ? "检测 Git 仓库中…" : "当前目录非 Git 仓库";
    }
    const actions = document.createElement("div");
    actions.className = "git-head-actions";
    const snapBtn = document.createElement("button");
    snapBtn.type = "button";
    snapBtn.className = "sw-control";
    snapBtn.textContent = "📸 快照";
    snapBtn.title = "立即保存一次隐藏 Git 快照（不污染 git log）";
    snapBtn.disabled = !st?.isGitRepo;
    snapBtn.onclick = () => { if (current()) void this.createManualCheckpoint(); };
    const refBtn = document.createElement("button");
    refBtn.type = "button";
    refBtn.className = "sw-control";
    refBtn.textContent = this.loading ? "…" : "↻";
    refBtn.title = "刷新变更与快照";
    refBtn.onclick = () => { if (current()) void this.refresh(false); };
    if (actions.style) actions.style.flexWrap = "wrap";
    actions.appendChild(button("文件", () => { void this.editFile(); }));
    if (st?.isGitRepo) actions.appendChild(button("PR / CI", () => {
      void import("./forge").then(({openForge}) => {
        if (current()) openForge(this.host, () => this.isCurrent(generation));
      }).catch(err => { if (current()) this.host.showHint("打开 PR / CI 失败 " + String(err), 4000); });
    }));
    if (st?.isGitRepo || this.cards.length) actions.appendChild(button("分栏审阅" + (this.cards.length ? " · " + this.cards.length : ""), () => { void this.reviewFiles(); }));
    if (st?.isGitRepo) actions.appendChild(button("审 PR…", () => { void this.readPullRequests(); }));
    if (st?.isGitRepo && st.headSha) {
      actions.append(button("推送…", () => { void this.publish("push"); }),
        button("建 PR…", () => { void this.publish("pr"); }));
    }
    actions.append(snapBtn, refBtn);
    head.append(branchInfo, actions);
    wrap.appendChild(head);
    if (this.prList || this.prBusy) wrap.appendChild(this.renderPullRequests(current));

    // Worktree action bar if isolated worktree
    if (st?.isGitRepo && (st.isWorktree || this.roomWorktreeBranch)) {
      const wtBar = document.createElement("div");
      wtBar.className = "git-wt-bar";
      const wtTxt = document.createElement("span");
      wtTxt.className = "git-wt-txt";
      wtTxt.textContent = `独立隔离分支 · 领先主分支 ${st.aheadCount || 0} 次提交`;
      const wtBtns = document.createElement("div");
      wtBtns.className = "git-wt-btns";
      const mergeBtn = document.createElement("button");
      mergeBtn.type = "button";
      mergeBtn.className = "sw-control primary";
      mergeBtn.textContent = "⚡ 合入主分支";
      mergeBtn.onclick = () => { if (current()) void this.mergeWorktree(); };
      const rmBtn = document.createElement("button");
      rmBtn.type = "button";
      rmBtn.className = "sw-control";
      rmBtn.textContent = "清理";
      rmBtn.onclick = () => { if (current()) void this.cleanupWorktree(); };
      wtBtns.append(mergeBtn, rmBtn);
      wtBar.append(wtTxt, wtBtns);
      wrap.appendChild(wtBar);
    }

    if (st?.isGitRepo) {
      const view = this.review ? this.reviewed : st;
      const files = view?.files || [];
      const filesSec = document.createElement("div");
      filesSec.className = "git-section";
      filesSec.appendChild(this.sourcePicker(st, current));
      if (this.review?.pr) {
        const pr = this.review.pr;
        const info = document.createElement("div");
        info.className = "git-sec-sub";
        info.textContent = `${pr.title} · ${pr.author} · ${pr.head} → ${pr.base} · ${pr.draft ? "草稿" : pr.state} · ${pr.decision || "暂无审核结论"} · 已加载快照`;
        filesSec.appendChild(info);
      }
      const filesHead = document.createElement("div");
      filesHead.className = "git-sec-head";
      const source = document.createElement("span");
      source.textContent = `${this.sourceTitle()} · ${files.length} 项`;
      const counts = document.createElement("span");
      counts.className = "git-stat-badges";
      counts.innerHTML = `<em class="add">+${Number(view?.totalAdded || 0)}</em> <em class="del">-${Number(view?.totalDeleted || 0)}</em>`;
      filesHead.append(source, counts);
      filesSec.appendChild(filesHead);
      if (this.viewError || files.length === 0) {
        const clean = document.createElement("div");
        clean.className = "git-empty";
        clean.textContent = this.viewError || (this.loading ? "读取差异中…" :
          this.review ? "所选范围内没有文件变化" : "✓ 工作区干净，暂无未提交变更");
        filesSec.appendChild(clean);
      } else {
        const bar = document.createElement("div");
        bar.className = "git-commit-row";
        if (!this.review) {
          const eligible = files.filter(f => f.netChanged !== false);
          const all = eligible.every(f => this.picked.has(f.path));
          const toggle = button(all ? "清空勾选" : "全选", () => {
            this.picked = new Set(all ? [] : eligible.map(f => f.path));
            this.previewPaths = [];
            this.render();
          });
          toggle.disabled = !eligible.length;
          const picked = document.createElement("span");
          picked.className = "git-sec-sub";
          picked.textContent = `已选 ${this.picked.size}`;
          bar.append(toggle, picked);
        }
        const pages = Math.ceil(files.length / FILES_PER_PAGE);
        if (pages > 1) {
          const go = (delta: number) => {
            this.page = Math.min(pages - 1, Math.max(0, this.page + delta));
            void this.loadFileDiff(files[this.page * FILES_PER_PAGE].path);
          };
          const back = button("上一页", () => go(-1));
          back.disabled = this.page === 0;
          const next = button("下一页", () => go(1));
          next.disabled = this.page + 1 >= pages;
          const page = document.createElement("span");
          page.textContent = `${this.page + 1}/${pages}`;
          bar.append(back, page, next);
        }
        if (!this.review || pages > 1) filesSec.appendChild(bar);
        const list = document.createElement("div");
        list.className = "git-file-list";
        const start = this.page * FILES_PER_PAGE;
        for (const f of files.slice(start, start + FILES_PER_PAGE)) {
          const entry = document.createElement("div");
          entry.className = "git-head-actions";
          if (entry.style) entry.style.minWidth = "0";
          if (!this.review) {
            const check = document.createElement("input");
            check.type = "checkbox";
            check.title = f.netChanged === false ? "无净变化，请检查暂存区" : "提交 " + f.path;
            check.checked = this.picked.has(f.path);
            check.disabled = f.netChanged === false;
            check.onchange = () => {
              if (!current()) return;
              if (check.checked) this.picked.add(f.path);
              else this.picked.delete(f.path);
              this.previewPaths = [];
              this.render();
            };
            entry.appendChild(check);
          }
          const row = button("", () => { void this.loadFileDiff(f.path); });
          row.className = `git-file-row${f.path === this.selectedFile ? " active" : ""}`;
          if (row.style) row.style.minWidth = "0";
          const stChip = document.createElement("span");
          stChip.className = `git-st-chip st-${f.untracked ? "u" : (f.status || "m").toLowerCase()}`;
          stChip.textContent = f.untracked ? "U" : f.status || "M";
          stChip.title = f.untracked ? "未跟踪" : f.staged ? (f.xy?.[1] !== " " ? "已暂存及未暂存" : "已暂存") : this.review ? "历史变更" : "未暂存";
          const pathEl = document.createElement("span");
          pathEl.className = "git-file-path";
          pathEl.textContent = f.path;
          pathEl.title = f.path;
          const cnt = document.createElement("span");
          cnt.className = "git-file-counts";
          if (f.netChanged === false) cnt.textContent = "无净变化";
          else cnt.innerHTML = `${f.added ? `<em class="add">+${Number(f.added)}</em>` : ""}${f.deleted ? ` <em class="del">-${Number(f.deleted)}</em>` : ""}`;
          row.append(stChip, pathEl, cnt);
          entry.appendChild(row);
          list.appendChild(entry);
        }
        filesSec.appendChild(list);
        if (this.selectedFile) {
          const diffBox = document.createElement("div");
          diffBox.className = "git-diff-box";
          const diffHead = document.createElement("div");
          diffHead.className = "git-diff-head";
          diffHead.appendChild(button("选行批注", () => { void this.reviewFiles(); }));
          if (!this.review) diffHead.appendChild(button("编辑", () => { void this.editFile(this.selectedFile); }));
          diffHead.append((this.host.insertFeedback ? " 点击行写反馈 · " : "") + this.selectedFile);
          diffHead.title = this.selectedFile;
          diffBox.appendChild(diffHead);
          if (this.loadingDiff) {
            const ld = document.createElement("div");
            ld.className = "git-empty";
            ld.textContent = "加载行级 Diff…";
            diffBox.appendChild(ld);
          } else {
            diffBox.appendChild(this.renderDiffBody(this.selectedDiffText || "(无文本差异)"));
          }
          filesSec.appendChild(diffBox);
        }
        if (!this.review) {
          const commitRow = document.createElement("div");
          commitRow.className = "git-commit-row";
          const inp = document.createElement("input");
          inp.type = "text";
          inp.className = "input-sm git-commit-input";
          inp.placeholder = "填写本次提交说明…";
          inp.value = this.commitDraft;
          inp.oninput = () => { if (current()) this.commitDraft = inp.value; };
          inp.addEventListener?.("compositionstart", () => { this.composing = true; });
          inp.addEventListener?.("compositionend", () => { this.composing = false; });
          inp.onkeydown = (ev) => {
            if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing && !this.composing) {
              ev.preventDefault();
              if (current()) void this.runCommit(inp.value);
            }
          };
          const cBtn = button("预览提交", () => { void this.runCommit(inp.value); });
          cBtn.disabled = !this.picked.size;
          commitRow.append(inp, cBtn);
          filesSec.appendChild(commitRow);
          if (this.previewPaths.length) {
            inp.readOnly = true;
            cBtn.disabled = true;
            const preview = document.createElement("div");
            preview.className = "git-file-list";
            for (const path of this.previewPaths) {
              const line = document.createElement("div");
              line.textContent = path;
              preview.appendChild(line);
            }
            const controls = document.createElement("div");
            controls.className = "git-commit-row";
            controls.append(
              button("取消", () => { this.previewPaths = []; this.render(); }),
              button(`确认提交这 ${this.previewPaths.length} 项`, () => { void this.runCommit(inp.value, true); }),
            );
            filesSec.append(preview, controls);
          }
        }
      }
      wrap.appendChild(filesSec);
    }

    // Time-Machine Checkpoints Section
    const cpSec = document.createElement("div");
    cpSec.className = "git-section";
    const cpHead = document.createElement("div");
    cpHead.className = "git-sec-head";
    cpHead.innerHTML = `<span>⏳ 时光机快照 (${this.checkpoints.length})</span><span class="git-sec-sub">发送前尝试存档 · 以列表为准</span>`;
    cpSec.appendChild(cpHead);

    if (this.checkpoints.length === 0) {
      const emp = document.createElement("div");
      emp.className = "git-empty";
      emp.textContent = "暂无可用快照。可点上方「📸 快照」手动存档。";
      cpSec.appendChild(emp);
    } else {
      const cpList = document.createElement("div");
      cpList.className = "git-cp-list";
      for (const cp of this.checkpoints) {
        const card = document.createElement("div");
        card.className = "git-cp-card";
        const top = document.createElement("div");
        top.className = "git-cp-top";
        const lbl = document.createElement("span");
        lbl.className = "git-cp-label";
        lbl.textContent = cp.label || cp.id;
        lbl.title = `${cp.label}\nRef: ${cp.gitRef}`;
        const tm = document.createElement("span");
        tm.className = "git-cp-time";
        tm.textContent = fmtClock(cp.createdAtMs);
        top.append(lbl, tm);

        const meta = document.createElement("div");
        meta.className = "git-cp-meta";
        meta.textContent = `${cp.summary || "快照"} · #${cp.msgSeq}`;

        const btns = document.createElement("div");
        btns.className = "git-cp-btns";
        const bChat = document.createElement("button");
        bChat.type = "button";
        bChat.className = "git-cp-btn";
        bChat.textContent = "↩ 仅退对话";
        bChat.title = "仅回退协同台对话记录到此节点，保留当前硬盘上的所有文件改动";
        bChat.onclick = () => { if (current()) void this.runRollback(cp, false); };

        const bAll = document.createElement("button");
        bAll.type = "button";
        bAll.className = "git-cp-btn danger";
        bAll.textContent = "⏪ 还原文件+对话";
        bAll.title = "先自动保存回滚前安全备份，再把工作区文件与对话记录一起还原到此快照";
        bAll.onclick = () => { if (current()) void this.runRollback(cp, true); };

        const reviewBtn = button("看变化", () => this.selectReview(this.turnChoice(cp)));
        reviewBtn.className = "git-cp-btn";
        btns.append(reviewBtn, bChat, bAll);
        card.append(top, meta, btns);
        cpList.appendChild(card);
      }
      cpSec.appendChild(cpList);
    }
    wrap.appendChild(cpSec);

    if (this.writing) {
      wrap.querySelectorAll<HTMLButtonElement | HTMLInputElement>("button,input,select").forEach((el) => { el.disabled = true; });
    }
    this.root.appendChild(wrap);
    for (const {selector, top, left} of scroll) {
      const node = wrap.querySelector?.<HTMLElement>(selector);
      if (node) { node.scrollTop = top; node.scrollLeft = left; }
    }
    if (selection && !this.writing) {
      const next = wrap.querySelector?.<HTMLInputElement>("input.git-commit-input");
      next?.focus({ preventScroll: true });
      next?.setSelectionRange(selection[0], selection[1]);
    }
  }
}
