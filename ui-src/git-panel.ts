export interface GitFileEntry {
  path: string;
  status: string;
  xy: string;
  staged: boolean;
  untracked: boolean;
  added: number;
  deleted: number;
}

export interface GitStatusPayload {
  isGitRepo: boolean;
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
  refreshRoom: () => Promise<void>;
}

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

  constructor(root: HTMLElement, host: GitPanelHost) {
    this.root = root;
    this.host = host;
  }

  public async refresh(silent = false): Promise<void> {
    if (this.loading) return;
    this.loading = true;
    if (!this.renderedOnce && !silent) this.render();
    try {
      const res = await this.host.callTool("collab_set_pipeline", {
        action: "git_status",
        roomId: this.host.getRoomId(),
      });
      this.status = (res.git as GitStatusPayload) || { isGitRepo: false, files: [] };
      this.checkpoints = Array.isArray(res.checkpoints) ? (res.checkpoints as HubCheckpoint[]) : [];
      this.roomWorktreeBranch = typeof res.roomWorktreeBranch === "string" ? res.roomWorktreeBranch : "";
      const files = this.status.files || [];
      if (this.selectedFile && !files.some((f) => f.path === this.selectedFile)) {
        this.selectedFile = "";
        this.selectedDiffText = "";
      }
      if (!this.selectedFile && files.length > 0) {
        this.selectedFile = files[0].path;
        void this.loadFileDiff(this.selectedFile);
      }
      this.renderedOnce = true;
    } catch (err) {
      if (!silent) this.host.showHint(`读取 Git 变更失败：${String(err)}`, 3200);
    } finally {
      this.loading = false;
      this.render();
    }
  }

  private async loadFileDiff(path: string): Promise<void> {
    this.selectedFile = path;
    this.loadingDiff = true;
    this.render();
    try {
      const res = await this.host.callTool("collab_set_pipeline", {
        action: "git_file_diff",
        roomId: this.host.getRoomId(),
        path,
      });
      if (res.ok === false) {
        this.selectedDiffText = `读取差异失败：${String(res.error || "")}`;
      } else {
        this.selectedDiffText = String(res.diff || "(无文本差异)");
      }
    } catch (err) {
      this.selectedDiffText = `读取差异失败：${String(err)}`;
    } finally {
      this.loadingDiff = false;
      this.render();
    }
  }

  private async createManualCheckpoint(): Promise<void> {
    try {
      const res = await this.host.callTool("collab_set_pipeline", {
        action: "checkpoint_create",
        roomId: this.host.getRoomId(),
        label: "手动快照",
      });
      if (res.ok === false) {
        this.host.showHint(`创建快照失败：${String(res.error || "")}`, 3000);
      } else {
        this.checkpoints = Array.isArray(res.checkpoints) ? (res.checkpoints as HubCheckpoint[]) : this.checkpoints;
        this.host.showHint("✓ 已保存工作区隐形 Git 快照（不污染 git log）", 2600);
        this.render();
      }
    } catch (err) {
      this.host.showHint(`创建快照失败：${String(err)}`, 3000);
    }
  }

  private async runCommit(msg: string): Promise<void> {
    const clean = msg.trim();
    if (!clean) {
      this.host.showHint("请先填写提交说明", 2200);
      return;
    }
    try {
      const res = await this.host.callTool("collab_set_pipeline", {
        action: "git_commit",
        roomId: this.host.getRoomId(),
        commitMessage: clean,
      });
      if (res.ok === false) {
        this.host.showHint(`提交失败：${String(res.error || "")}`, 3400);
        return;
      }
      this.commitDraft = "";
      this.selectedFile = "";
      this.selectedDiffText = "";
      this.host.showHint(`✓ 已提交 ${String(res.commitSha || "")}`, 2600);
      await this.refresh(true);
    } catch (err) {
      this.host.showHint(`提交失败：${String(err)}`, 3400);
    }
  }

  private async runRollback(cp: HubCheckpoint, restoreFiles: boolean): Promise<void> {
    if (restoreFiles) {
      const ok = window.confirm(
        `确定将工作区文件 + 对话记录一起还原至快照「${cp.label || cp.id}」？\n\n（系统会先自动保存一份「回滚前自动备份」快照，随时可撤销此次回滚。）`
      );
      if (!ok) return;
    }
    try {
      const res = await this.host.callTool("collab_set_pipeline", {
        action: "checkpoint_rollback",
        roomId: this.host.getRoomId(),
        checkpointId: cp.id,
        restoreFiles,
      });
      if (res.ok === false) {
        this.host.showHint(`回滚失败：${String(res.error || "")}`, 3600);
        return;
      }
      this.host.showHint(
        restoreFiles ? "✓ 工作区文件与对话均已还原（已自动保留回滚前备份）" : "✓ 已仅回退对话记录（保留当前工作区文件）",
        3000
      );
      await this.refresh(true);
      await this.host.refreshRoom();
    } catch (err) {
      this.host.showHint(`回滚失败：${String(err)}`, 3600);
    }
  }

  private async mergeWorktree(): Promise<void> {
    try {
      const res = await this.host.callTool("collab_set_pipeline", {
        action: "merge_room_worktree",
        roomId: this.host.getRoomId(),
      });
      if (res.ok === false) {
        this.host.showHint(`合入失败：${String(res.error || "")}`, 3800);
      } else {
        this.host.showHint(`✓ 已合入主仓库（${Number(res.mergedCommits || 0)} 个提交）`, 3000);
        await this.refresh(true);
        await this.host.refreshRoom();
      }
    } catch (err) {
      this.host.showHint(`合入失败：${String(err)}`, 3800);
    }
  }

  private async cleanupWorktree(): Promise<void> {
    const ok = window.confirm("清理此频道的独立 Worktree 并切回主仓库目录？（若有未提交/未合入改动会自动拦截）");
    if (!ok) return;
    try {
      const res = await this.host.callTool("collab_set_pipeline", {
        action: "cleanup_room_worktree",
        roomId: this.host.getRoomId(),
      });
      if (res.ok === false) {
        this.host.showHint(`清理拦截：${String(res.error || "")}`, 4000);
      } else {
        this.host.showHint("✓ 已清理独立 Worktree 并切回主仓库", 2800);
        await this.refresh(true);
        await this.host.refreshRoom();
      }
    } catch (err) {
      this.host.showHint(`清理失败：${String(err)}`, 3800);
    }
  }

  private renderDiffBody(diffText: string): HTMLElement {
    const pre = document.createElement("div");
    pre.className = "git-diff-code";
    const lines = diffText.split(/\r?\n/);
    for (const ln of lines) {
      const row = document.createElement("div");
      row.className = "git-diff-line";
      if (ln.startsWith("+++") || ln.startsWith("---")) row.classList.add("meta");
      else if (ln.startsWith("@@")) row.classList.add("hunk");
      else if (ln.startsWith("+")) row.classList.add("add");
      else if (ln.startsWith("-")) row.classList.add("del");
      row.textContent = ln || " ";
      pre.appendChild(row);
    }
    return pre;
  }

  public render(): void {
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
    snapBtn.onclick = () => void this.createManualCheckpoint();
    const refBtn = document.createElement("button");
    refBtn.type = "button";
    refBtn.className = "sw-control";
    refBtn.textContent = this.loading ? "…" : "↻";
    refBtn.title = "刷新变更与快照";
    refBtn.onclick = () => void this.refresh(false);
    actions.append(snapBtn, refBtn);
    head.append(branchInfo, actions);
    wrap.appendChild(head);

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
      mergeBtn.onclick = () => void this.mergeWorktree();
      const rmBtn = document.createElement("button");
      rmBtn.type = "button";
      rmBtn.className = "sw-control";
      rmBtn.textContent = "清理";
      rmBtn.onclick = () => void this.cleanupWorktree();
      wtBtns.append(mergeBtn, rmBtn);
      wtBar.append(wtTxt, wtBtns);
      wrap.appendChild(wtBar);
    }

    if (st?.isGitRepo) {
      const files = st.files || [];
      // Changed files section
      const filesSec = document.createElement("div");
      filesSec.className = "git-section";
      const filesHead = document.createElement("div");
      filesHead.className = "git-sec-head";
      filesHead.innerHTML = `<span>工作区变更 (${files.length})</span><span class="git-stat-badges"><em class="add">+${st.totalAdded || 0}</em> <em class="del">-${st.totalDeleted || 0}</em></span>`;
      filesSec.appendChild(filesHead);

      if (files.length === 0) {
        const clean = document.createElement("div");
        clean.className = "git-empty";
        clean.textContent = "✓ 工作区干净，暂无未提交变更";
        filesSec.appendChild(clean);
      } else {
        const list = document.createElement("div");
        list.className = "git-file-list";
        for (const f of files) {
          const row = document.createElement("button");
          row.type = "button";
          row.className = `git-file-row${f.path === this.selectedFile ? " active" : ""}`;
          const stChip = document.createElement("span");
          stChip.className = `git-st-chip st-${f.untracked ? "u" : (f.status || "m").toLowerCase()}`;
          stChip.textContent = f.untracked ? "U" : f.status || "M";
          const pathEl = document.createElement("span");
          pathEl.className = "git-file-path";
          pathEl.textContent = f.path;
          pathEl.title = f.path;
          const cnt = document.createElement("span");
          cnt.className = "git-file-counts";
          cnt.innerHTML = `${f.added ? `<em class="add">+${f.added}</em>` : ""}${f.deleted ? ` <em class="del">-${f.deleted}</em>` : ""}`;
          row.append(stChip, pathEl, cnt);
          row.onclick = () => void this.loadFileDiff(f.path);
          list.appendChild(row);
        }
        filesSec.appendChild(list);

        // Inline diff viewer
        if (this.selectedFile) {
          const diffBox = document.createElement("div");
          diffBox.className = "git-diff-box";
          const diffHead = document.createElement("div");
          diffHead.className = "git-diff-head";
          diffHead.textContent = this.selectedFile;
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

        // 1-Click Commit bar
        const commitRow = document.createElement("div");
        commitRow.className = "git-commit-row";
        const inp = document.createElement("input");
        inp.type = "text";
        inp.className = "input-sm git-commit-input";
        inp.placeholder = "输入提交信息，一键提交当前全部变更…";
        inp.value = this.commitDraft;
        inp.oninput = () => {
          this.commitDraft = inp.value;
        };
        inp.onkeydown = (ev) => {
          if (ev.key === "Enter" && !ev.shiftKey) {
            ev.preventDefault();
            void this.runCommit(inp.value);
          }
        };
        const cBtn = document.createElement("button");
        cBtn.type = "button";
        cBtn.className = "sw-control primary";
        cBtn.textContent = "✓ 提交";
        cBtn.onclick = () => void this.runCommit(inp.value);
        commitRow.append(inp, cBtn);
        filesSec.appendChild(commitRow);
      }
      wrap.appendChild(filesSec);
    }

    // Time-Machine Checkpoints Section
    const cpSec = document.createElement("div");
    cpSec.className = "git-section";
    const cpHead = document.createElement("div");
    cpHead.className = "git-sec-head";
    cpHead.innerHTML = `<span>⏳ 时光机快照 (${this.checkpoints.length})</span><span class="git-sec-sub">每轮自动存档 · 不污染 git log</span>`;
    cpSec.appendChild(cpHead);

    if (this.checkpoints.length === 0) {
      const emp = document.createElement("div");
      emp.className = "git-empty";
      emp.textContent = "发消息前会自动打快照，也可点上方「📸 快照」手动存档。";
      cpSec.appendChild(emp);
    } else {
      const cpList = document.createElement("div");
      cpList.className = "git-cp-list";
      for (const cp of this.checkpoints.slice(0, 20)) {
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
        bChat.onclick = () => void this.runRollback(cp, false);

        const bAll = document.createElement("button");
        bAll.type = "button";
        bAll.className = "git-cp-btn danger";
        bAll.textContent = "⏪ 还原文件+对话";
        bAll.title = "先自动保存回滚前安全备份，再把工作区文件与对话记录一起还原到此快照";
        bAll.onclick = () => void this.runRollback(cp, true);

        btns.append(bChat, bAll);
        card.append(top, meta, btns);
        cpList.appendChild(card);
      }
      cpSec.appendChild(cpList);
    }
    wrap.appendChild(cpSec);

    this.root.appendChild(wrap);
  }
}
