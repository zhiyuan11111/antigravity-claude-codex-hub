export interface SwarmMember {
  roomId: string;
  name: string;
  role: "coordinator" | "worker" | "verifier" | "narrator" | "monitor" | string;
  vendor: "antigravity" | "claude" | "codex" | string;
  engine: string;
  model: string;
  effort?: string;
  permMode?: string;
  sessionRef?: string;
  workspaceMode: "inherit" | "share" | "branch" | string;
  workspacePath?: string;
  workspaceBranch?: string;
  baseCommit?: string;
  state: "waiting" | "working" | "stopped" | "killed" | string;
  brief?: string;
  groupName?: string;
  channels: string[];
  lastReadSeq: number;
  lastPostSeq: number;
  lastPostMs: number;
  activeStartedMs: number;
  quotaError?: string;
  worktreeStatus?: {
    exists: boolean;
    branch: string;
    dirtyCount: number;
    dirtyFiles: string[];
    unmergedCount: number;
    unmergedCommits: string[];
    diffStat: string;
    hasUnsavedWork: boolean;
  } | null;
}

export interface SwarmChannel {
  roomId: string;
  channel: string;
  topic: string;
  creator: string;
  archived: boolean;
  subscribers: number;
}

export interface SwarmBoardPost {
  roomId: string;
  seq: number;
  channel: string;
  author: string;
  mentions: string[];
  text: string;
  isDone: boolean;
  screenshots?: Array<{ path: string; caption?: string }>;
  tsMs: number;
}

export interface SwarmBlueprint {
  preset: string;
  label?: string;
  desc?: string;
  kickoffMode: "meeting_then_spawn" | "direct_spawn" | string;
  planner: { enabled: boolean; vendor: string; model: string; workspace: string };
  implementer: { vendor: string; model: string; count: number; workspace: string; permMode?: string };
  verifier: { enabled: boolean; vendor: string; model: string; workspace: string };
  helpers: { autoNarrator: boolean; autoMonitor: boolean; vendor: string; model: string };
}

export interface SwarmBlueprintBundle {
  useGlobal: boolean;
  effective: SwarmBlueprint;
  global?: SwarmBlueprint;
  roomOverride?: SwarmBlueprint | null;
  presets?: Array<{ id: string; label: string; desc: string }>;
  summary?: string;
}

export interface SwarmStateBundle {
  roomId: string;
  title?: string;
  swarmEnabled: boolean;
  swarmDone: boolean;
  maxWorkers: number;
  autoMonitor: boolean;
  autoNarrator: boolean;
  blueprint?: SwarmBlueprintBundle;
  boardHead: number;
  channels: SwarmChannel[];
  members: SwarmMember[];
  posts?: SwarmBoardPost[];
  liveItems?: Array<Record<string, unknown>>;
  overview?: {
    source: "narrator" | "fallback" | string;
    view: Record<string, unknown>;
    hasCustomHtml?: boolean;
    customHtml?: string;
  };
}

export type SwarmTab = "board" | "overview" | "roster";

export interface SwarmUiHost {
  callTool: (name: string, args: Record<string, unknown>) => Promise<Record<string, unknown>>;
  getRoomId: () => string;
  getDefaultVendor?: () => "codex" | "claude" | "antigravity";
  showHint: (text: string, ttlMs?: number) => void;
  fetchImagePreview: (path: string, maxWidth?: number) => Promise<{ dataUrl: string; width?: number; height?: number; sizeBytes?: number; name?: string }>;
  openLightbox: (title: string, target: string, info: { dataUrl: string; width?: number; height?: number; sizeBytes?: number; name?: string }) => void;
  insertComposerPrefix: (prefix: string) => void;
  refreshRoom: () => Promise<void>;
  onTabChange: (tab: SwarmTab, opener?: HTMLButtonElement) => void;
}

const VENDOR_MODELS: Record<string, string[]> = {
  antigravity: [
    "gemini-4-neon-high",
    "gemini-4-neon-xhigh",
    "gemini-4-neon-medium",
    "gemini-4-carbon-high",
    "claude-opus-5-5-high",
    "claude-sonnet-5-5-high",
  ],
  claude: ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"],
  codex: ["gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-terra", "gpt-6.1-sol", "gpt-6-luna"],
};

function fmtDur(ms: number): string {
  const s = Math.max(0, Math.floor(ms / 1000));
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return m > 0 ? `${m}m ${rem}s` : `${rem}s`;
}

export class SwarmUiController {
  private host: SwarmUiHost;
  private activeTab: SwarmTab = "board";
  private docked = false;
  private readonly dockTabs = Array.from(document.querySelectorAll<HTMLButtonElement>("[data-dock-tab]"));
  private readonly dockStatus = document.getElementById("shellDockStatus") as HTMLElement;
  private selectedChannel = "*";
  private focusedMember = "";
  private showCustomHtml = false;
  private addDrawerOpen = false;
  private addDraft = {
    name: "",
    vendor: "",
    role: "worker",
    workspace: "inherit",
    model: "",
    channel: "",
    brief: "",
  };
  private feedbackDraft = "";
  private lastDigest = "";
  private state: SwarmStateBundle | null = null;

  private subbarEl: HTMLElement;
  private tabOverviewBtn: HTMLButtonElement;
  private tabBoardBtn: HTMLButtonElement;
  private tabRosterBtn: HTMLButtonElement;
  private overviewBadgeEl: HTMLElement;
  private rosterBadgeEl: HTMLElement;
  private chanBarEl: HTMLElement;
  private kickoffBtn: HTMLButtonElement | null;
  private quickAddBtn: HTMLButtonElement;
  private overviewPane: HTMLElement;
  private rosterPane: HTMLElement;

  constructor(host: SwarmUiHost) {
    this.host = host;
    this.subbarEl = document.getElementById("swarmSubbar") as HTMLElement;
    this.tabOverviewBtn = document.getElementById("swarmTabOverview") as HTMLButtonElement;
    this.tabBoardBtn = document.getElementById("swarmTabBoard") as HTMLButtonElement;
    this.tabRosterBtn = document.getElementById("swarmTabRoster") as HTMLButtonElement;
    this.overviewBadgeEl = document.getElementById("swarmOverviewBadge") as HTMLElement;
    this.rosterBadgeEl = document.getElementById("swarmRosterBadge") as HTMLElement;
    this.chanBarEl = document.getElementById("swarmChanPills") as HTMLElement;
    this.kickoffBtn = document.getElementById("swarmKickoffBtn") as HTMLButtonElement | null;
    this.quickAddBtn = document.getElementById("swarmQuickAddBtn") as HTMLButtonElement;
    this.overviewPane = document.getElementById("swarmOverviewPane") as HTMLElement;
    this.rosterPane = document.getElementById("swarmRosterPane") as HTMLElement;

    this.tabOverviewBtn.onclick = () => this.setTab("overview");
    this.tabBoardBtn.onclick = () => this.setTab("board");
    this.tabRosterBtn.onclick = () => this.setTab("roster");
    for (const btn of this.dockTabs) {
      const tab = btn.dataset.dockTab as SwarmTab;
      btn.onclick = () => this.setTab(tab, btn);
    }
    if (this.kickoffBtn) {
      this.kickoffBtn.onclick = () => {
        const bp = this.state?.blueprint?.effective;
        const lbl = bp?.label || "默认蓝图";
        const pace = bp?.kickoffMode === "direct_spawn" ? "直接拆分开工" : "先开短会再派人";
        const prefix = `请按当前默认蜂群蓝图（${lbl} · ${pace}）开会并派群推进以下目标：\n`;
        this.setTab("board");
        this.host.insertComposerPrefix(prefix);
        this.host.showHint(`已载入「${lbl}」开会派群指令，补全目标后 Ctrl+Enter 即可发给主脑`, 3000);
      };
    }
    this.quickAddBtn.onclick = () => {
      const onRoster = this.activeTab === "roster";
      this.addDrawerOpen = true;
      this.setTab("roster", this.quickAddBtn);
      if (onRoster) this.renderRoster(false);
    };
  }

  public getBlueprintBundle(): SwarmBlueprintBundle | null {
    return this.state?.blueprint || null;
  }

  public getTab(): SwarmTab {
    return this.activeTab;
  }

  public getSelectedChannel(): string {
    return this.selectedChannel;
  }

  public getLiveMemberNames(): string[] {
    if (!this.state) return [];
    const names = new Set<string>();
    for (const m of this.state.members || []) {
      if (m.state === "killed") continue;
      names.add(m.name);
      if (m.groupName) names.add(m.groupName);
    }
    return Array.from(names);
  }

  public setVisible(visible: boolean): void {
    this.subbarEl.classList.toggle("hidden", !visible);
    for (const btn of this.dockTabs) {
      btn.classList.toggle("hidden", !visible && btn.dataset.dockTab !== "board");
    }
    if (!visible && this.activeTab !== "board") {
      this.setTab("board");
    }
  }

  public setDocked(docked: boolean): void {
    this.docked = docked;
    this.syncChannelVisibility();
  }

  public setTab(tab: SwarmTab, opener?: HTMLButtonElement): void {
    const changed = tab !== this.activeTab;
    this.activeTab = tab;
    for (const [button, selected] of [
      [this.tabBoardBtn, tab === "board"],
      [this.tabOverviewBtn, tab === "overview"],
      [this.tabRosterBtn, tab === "roster"],
      ...this.dockTabs.filter((btn) => btn.getAttribute("role") === "tab")
        .map((btn) => [btn, btn.dataset.dockTab === tab] as const),
    ] as const) {
      button.classList.toggle("active", selected);
      button.setAttribute("aria-selected", String(selected));
    }
    this.dockStatus.classList.toggle("hidden", tab !== "board");
    this.overviewPane.classList.toggle("hidden", tab !== "overview");
    this.rosterPane.classList.toggle("hidden", tab !== "roster");
    this.syncChannelVisibility();
    this.host.onTabChange(tab, opener);
    if (tab === "overview" && (changed || !this.overviewPane.childElementCount)) this.renderOverview(true);
    if (tab === "roster" && (changed || !this.rosterPane.childElementCount)) this.renderRoster(false);
  }

  public applyState(raw: unknown): void {
    if (!raw || typeof raw !== "object") return;
    const next = raw as SwarmStateBundle;
    this.state = next;
    const liveMembers = (next.members || []).filter((m) => m.state !== "killed");
    const workingCount = liveMembers.filter((m) => m.state === "working").length;
    const viewObj = (next.overview?.view || {}) as Record<string, unknown>;
    const attArr = Array.isArray(viewObj.attention) ? viewObj.attention : [];

    for (const badge of [this.rosterBadgeEl, ...document.querySelectorAll('[data-dock-badge="roster"]')]) {
      badge.textContent = String(liveMembers.length);
      badge.classList.toggle("is-working", workingCount > 0);
    }
    for (const badge of [this.overviewBadgeEl, ...document.querySelectorAll('[data-dock-badge="overview"]')]) {
      badge.textContent = attArr.length > 0 ? String(attArr.length) : "";
      badge.classList.toggle("hidden", attArr.length === 0);
    }

    // Render channel pills when > 1 channel
    this.renderChannelPills();

    const digest = JSON.stringify({
      t: this.activeTab,
      en: next.swarmEnabled,
      h: next.boardHead,
      d: next.swarmDone,
      m: liveMembers.map((x) => `${x.name}:${x.state}:${x.model}:${x.quotaError || ""}:${x.worktreeStatus?.dirtyCount || 0}:${x.worktreeStatus?.unmergedCount || 0}`),
      ov: next.overview?.source,
      as: viewObj.as_of_seq,
      hl: viewObj.headline || "",
      att: attArr.length,
      ws: Array.isArray(viewObj.workstreams) ? viewObj.workstreams.length : 0,
      ch: this.selectedChannel,
      fm: this.focusedMember,
      ad: this.addDrawerOpen,
    });
    if (digest === this.lastDigest) return;
    this.lastDigest = digest;

    if (this.activeTab === "overview") {
      // Never blow away the Narrator feedback input while the user is actively typing in it
      if (!this.overviewPane.contains(document.activeElement)) {
        this.renderOverview(false);
      }
    }
    if (this.activeTab === "roster") this.renderRoster(false);
  }

  private syncChannelVisibility(): boolean {
    const show = (this.docked || this.activeTab === "board") && (this.state?.channels.length ?? 0) > 1;
    this.chanBarEl.classList.toggle("hidden", !show);
    return show;
  }

  private renderChannelPills(): void {
    const chs = this.state?.channels || [];
    this.syncChannelVisibility();
    if (chs.length <= 1) return;
    this.chanBarEl.innerHTML = "";
    const makePill = (id: string, label: string) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `swarm-chan-pill${this.selectedChannel === id ? " active" : ""}`;
      btn.textContent = label;
      btn.onclick = () => {
        this.selectedChannel = id;
        this.renderChannelPills();
      };
      this.chanBarEl.appendChild(btn);
    };
    makePill("*", "全部频道");
    for (const c of chs) {
      makePill(c.channel, `#${c.channel}${c.archived ? " (归档)" : ""}`);
    }
  }

  private renderOverview(force: boolean): void {
    if (!this.state) return;
    if (force) this.lastDigest = "";
    const ov = this.state.overview;
    const view = (ov?.view || {}) as Record<string, unknown>;
    this.overviewPane.innerHTML = "";

    const wrap = document.createElement("div");
    wrap.className = "sw-ov-wrap";

    // Optional toggle if Narrator authored custom view.html
    if (ov?.hasCustomHtml && ov.customHtml) {
      const bar = document.createElement("div");
      bar.className = "sw-ov-switch";
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "ghost-link-btn";
      btn.textContent = this.showCustomHtml ? "← 返回标准总览" : "✦ 打开 Narrator 定制视图 (view.html)";
      btn.onclick = () => {
        this.showCustomHtml = !this.showCustomHtml;
        this.renderOverview(true);
      };
      bar.appendChild(btn);
      wrap.appendChild(bar);

      if (this.showCustomHtml) {
        const frame = document.createElement("iframe");
        frame.className = "sw-custom-frame";
        frame.setAttribute("sandbox", "allow-scripts");
        frame.srcdoc = ov.customHtml;
        wrap.appendChild(frame);
        this.overviewPane.appendChild(wrap);
        return;
      }
    }

    // 1. Hero Goal Card
    const goal = (view.goal && typeof view.goal === "object" ? view.goal : {}) as Record<string, unknown>;
    const phase = (view.phase && typeof view.phase === "object" ? view.phase : null) as Record<string, unknown> | null;
    const hero = document.createElement("div");
    hero.className = "sw-hero";
    const hTop = document.createElement("div");
    hTop.className = "sw-hero-top";
    const hTitle = document.createElement("div");
    hTitle.className = "sw-hero-title";
    hTitle.textContent = String(goal.title || this.state.title || "多端异构 Swarm");
    hTop.appendChild(hTitle);

    const badge = document.createElement("span");
    badge.className = `sw-phase-badge${this.state.swarmDone ? " done" : ""}`;
    badge.textContent = this.state.swarmDone
      ? "✓ 已完成"
      : phase && phase.label
        ? `${phase.label}${phase.index && phase.total ? ` ${phase.index}/${phase.total}` : ""}`
        : ov?.source === "narrator"
          ? "Narrator 实时"
          : "自动汇总";
    hTop.appendChild(badge);
    hero.appendChild(hTop);

    const hLine = document.createElement("div");
    hLine.className = "sw-hero-line";
    hLine.textContent = String(goal.line || view.headline || view.running_summary || "在「成员」页签添加多端 Worker 即可启动并行蜂群。");
    hero.appendChild(hLine);

    if (view.running_summary && view.running_summary !== hLine.textContent) {
      const rSum = document.createElement("div");
      rSum.className = "sw-running-summary";
      rSum.textContent = String(view.running_summary);
      hero.appendChild(rSum);
    }

    // Quick active roster pills in hero
    const nowMap = (view.now && typeof view.now === "object" ? view.now : {}) as Record<string, string>;
    const live = (this.state.members || []).filter((m) => m.state !== "killed");
    if (live.length) {
      const strip = document.createElement("div");
      strip.className = "sw-now-strip";
      for (const m of live) {
        const pill = document.createElement("button");
        pill.type = "button";
        pill.className = `sw-now-pill ${m.state}`;
        pill.innerHTML = `<span class="sw-dot ${m.state}"></span><strong>${this.esc(m.name)}</strong><span>${this.esc(nowMap[m.name] || (m.state === "working" ? "执行中" : "待命"))}</span>`;
        pill.onclick = () => {
          this.focusedMember = m.name;
          this.setTab("roster");
        };
        strip.appendChild(pill);
      }
      hero.appendChild(strip);
    }
    wrap.appendChild(hero);

    // Wide-screen 2-column dashboard container (stacks vertically on narrow panes)
    const grid = document.createElement("div");
    grid.className = "sw-ov-grid";
    const mainCol = document.createElement("div");
    mainCol.className = "sw-ov-main";
    const sideCol = document.createElement("div");
    sideCol.className = "sw-ov-side";

    // 2. Attention Items
    const attention = Array.isArray(view.attention) ? (view.attention as Array<Record<string, unknown>>) : [];
    if (attention.length) {
      const sec = document.createElement("div");
      sec.className = "sw-section";
      sec.innerHTML = `<div class="sw-sec-title">需要关注 (${attention.length})</div>`;
      for (const att of attention) {
        const card = document.createElement("div");
        card.className = `sw-att-card sev-${String(att.severity || "med")}`;
        const sh = (att.short && typeof att.short === "object" ? att.short : {}) as Record<string, unknown>;
        card.innerHTML = `
          <div class="sw-att-head">
            <span class="sw-att-kind">${this.esc(String(att.kind || "fyi"))}</span>
            <span class="sw-att-title">${this.esc(String(sh.title || att.title || ""))}</span>
          </div>
          <div class="sw-att-why">${this.esc(String(sh.line || att.why || ""))}</div>
        `;
        const actions = Array.isArray(att.actions) ? (att.actions as Array<Record<string, unknown>>) : [];
        if (actions.length) {
          const actRow = document.createElement("div");
          actRow.className = "sw-att-actions";
          for (const a of actions) {
            const ab = document.createElement("button");
            ab.type = "button";
            ab.className = "icon-btn compact-btn";
            ab.textContent = String(a.label || a.target || "查看");
            ab.onclick = () => {
              if (a.type === "open_conv") {
                this.focusedMember = String(a.target || "");
                this.setTab("roster");
              } else {
                this.setTab("board");
              }
            };
            actRow.appendChild(ab);
          }
          card.appendChild(actRow);
        }
        sec.appendChild(card);
      }
      mainCol.appendChild(sec);
    }

    // 3. Deliverable Threads + Workstreams
    const workstreams = Array.isArray(view.workstreams) ? (view.workstreams as Array<Record<string, unknown>>) : [];
    const wsById = new Map<string, Record<string, unknown>>();
    for (const w of workstreams) wsById.set(String(w.id || ""), w);
    const threads = Array.isArray(view.threads) ? (view.threads as Array<Record<string, unknown>>) : [];

    if (threads.length) {
      const sec = document.createElement("div");
      sec.className = "sw-section";
      sec.innerHTML = `<div class="sw-sec-title">成果进展 (${threads.length})</div>`;
      for (const th of threads) {
        const card = document.createElement("div");
        card.className = "sw-thread-card";
        card.innerHTML = `
          <div class="sw-thread-head">
            <span class="sw-thread-title">${this.esc(String(th.title || ""))}</span>
            <span class="sw-thread-now">${this.esc(String(th.now || ""))}</span>
          </div>
          <div class="sw-thread-goal">${this.esc(String(th.goal || ""))}</div>
        `;
        const wsIds = Array.isArray(th.workstreams) ? (th.workstreams as string[]) : [];
        if (wsIds.length) {
          const list = document.createElement("div");
          list.className = "sw-ws-list";
          for (const wid of wsIds) {
            const ws = wsById.get(wid);
            if (!ws) continue;
            const sh = (ws.short && typeof ws.short === "object" ? ws.short : {}) as Record<string, unknown>;
            const prog = (ws.progress && typeof ws.progress === "object" ? ws.progress : null) as Record<string, number> | null;
            const row = document.createElement("div");
            row.className = "sw-ws-row";
            const st = String(ws.state || "queued");
            const pct = prog && prog.total > 0 ? Math.min(100, Math.round((prog.done / prog.total) * 100)) : (st === "done" ? 100 : st === "active" ? 50 : 8);
            row.innerHTML = `
              <div class="sw-ws-top">
                <span class="sw-ws-state st-${this.esc(st)}">${this.esc(st)}</span>
                <span class="sw-ws-title">${this.esc(String(sh.title || ws.title || wid))}</span>
                <span class="sw-ws-meta">${prog ? `${prog.done}/${prog.total}` : this.esc(Array.isArray(ws.owners) ? (ws.owners as string[]).join(",") : "")}</span>
              </div>
              <div class="sw-ws-bar"><div class="sw-ws-fill st-${this.esc(st)}" style="width:${pct}%"></div></div>
              <div class="sw-ws-note">${this.esc(String(sh.line || ws.note || ""))}</div>
            `;
            list.appendChild(row);
          }
          card.appendChild(list);
        }
        sec.appendChild(card);
      }
      mainCol.appendChild(sec);
    }

    // 4. Visual Progress Reel (Screenshots)
    const reel = (view.reel && typeof view.reel === "object" ? view.reel : null) as Record<string, unknown> | null;
    const frames = reel && Array.isArray(reel.frames) ? (reel.frames as Array<Record<string, unknown>>) : [];
    if (frames.length) {
      const sec = document.createElement("div");
      sec.className = "sw-section";
      sec.innerHTML = `<div class="sw-sec-title">视觉进展时间线 (${frames.length})</div>`;
      const strip = document.createElement("div");
      strip.className = "sw-reel-strip";
      for (const fr of frames) {
        const fPath = String(fr.path || "");
        const cap = String(fr.caption || `#${fr.seq || ""}`);
        const item = document.createElement("div");
        item.className = "sw-reel-card";
        const imgSlot = document.createElement("div");
        imgSlot.className = "sw-reel-img-slot";
        imgSlot.textContent = "加载中…";
        const capEl = document.createElement("div");
        capEl.className = "sw-reel-cap";
        capEl.textContent = cap;
        item.appendChild(imgSlot);
        item.appendChild(capEl);
        strip.appendChild(item);

        if (fPath) {
          void this.host.fetchImagePreview(fPath, 640).then((info) => {
            if (!imgSlot.isConnected) return;
            imgSlot.innerHTML = "";
            const img = document.createElement("img");
            img.src = info.dataUrl;
            img.alt = cap;
            img.onclick = () => this.host.openLightbox(cap, fPath, info);
            imgSlot.appendChild(img);
          }).catch(() => {
            if (imgSlot.isConnected) imgSlot.textContent = "预览不可用";
          });
        }
      }
      sec.appendChild(strip);
      sideCol.appendChild(sec);
    }

    // 5. Narrator Feedback Loop
    const fbAck = (view.feedback_ack && typeof view.feedback_ack === "object" ? view.feedback_ack : null) as Record<string, unknown> | null;
    const fbBox = document.createElement("div");
    fbBox.className = "sw-feedback-box";
    if (fbAck && fbAck.text) {
      const ack = document.createElement("div");
      ack.className = "sw-fb-ack";
      ack.textContent = `Narrator 已应用：${String(fbAck.text)}`;
      fbBox.appendChild(ack);
    }
    const fbRow = document.createElement("div");
    fbRow.className = "sw-feedback-row";
    const fbInput = document.createElement("input");
    fbInput.type = "text";
    fbInput.className = "input-sm";
    fbInput.placeholder = "向 Narrator 提总览排版建议（如：改成按模块看板）...";
    const fbDefaultLbl = document.createElement("label");
    fbDefaultLbl.className = "sw-fb-chk";
    const fbDefChk = document.createElement("input");
    fbDefChk.type = "checkbox";
    fbDefaultLbl.appendChild(fbDefChk);
    fbDefaultLbl.appendChild(document.createTextNode("全局默认"));
    const fbBtn = document.createElement("button");
    fbBtn.type = "button";
    fbBtn.className = "icon-btn compact-btn primary";
    fbBtn.textContent = "发给 Narrator";
    fbBtn.onclick = async () => {
      const txt = fbInput.value.trim();
      if (!txt) return;
      fbBtn.disabled = true;
      try {
        const prefix = fbDefChk.checked ? "@narrator user feedback (default): " : "@narrator user feedback: ";
        await this.host.callTool("hub_post_message", {
          roomId: this.host.getRoomId(),
          asMember: "coordinator",
          channel: "main",
          text: `${prefix}${txt}`,
        });
        fbInput.value = "";
        this.feedbackDraft = "";
        this.host.showHint("✓ 已向 Narrator 发送总览反馈", 2600);
        await this.host.refreshRoom();
      } catch (err) {
        this.host.showHint(`反馈发送失败: ${String(err)}`, 4000);
      } finally {
        fbBtn.disabled = false;
      }
    };
    fbInput.value = this.feedbackDraft;
    fbInput.oninput = () => {
      this.feedbackDraft = fbInput.value;
    };
    fbRow.appendChild(fbInput);
    fbRow.appendChild(fbDefaultLbl);
    fbRow.appendChild(fbBtn);
    fbBox.appendChild(fbRow);
    sideCol.appendChild(fbBox);

    if (mainCol.childElementCount > 0) {
      grid.appendChild(mainCol);
      grid.appendChild(sideCol);
      wrap.appendChild(grid);
    } else {
      wrap.appendChild(sideCol);
    }

    this.overviewPane.appendChild(wrap);
  }

  private renderRoster(force: boolean): void {
    if (!this.state) return;
    if (force) this.lastDigest = "";

    const liveWorkers = (this.state.members || []).filter((m) => m.state !== "killed" && (m.role === "worker" || m.role === "verifier"));
    const summaryText = `活跃 Worker：${liveWorkers.length} / ${this.state.maxWorkers} · 留言板 #${this.state.boardHead}`;

    // If this is a background poll refresh while the Add Worker drawer is open,
    // update ONLY the summary + member grid in-place so typing / IME / presets are never wiped!
    if (!force && this.addDrawerOpen) {
      const existingSummary = this.rosterPane.querySelector(".sw-roster-summary");
      const existingGrid = this.rosterPane.querySelector(".sw-member-grid");
      const existingDrawer = this.rosterPane.querySelector(".sw-add-drawer");
      if (existingSummary && existingGrid && existingDrawer) {
        existingSummary.textContent = summaryText;
        const freshGrid = this.buildMemberGrid();
        existingGrid.replaceWith(freshGrid);
        return;
      }
    }

    this.rosterPane.innerHTML = "";

    const wrap = document.createElement("div");
    wrap.className = "sw-roster-wrap";

    // Toolbar
    const bar = document.createElement("div");
    bar.className = "sw-roster-toolbar";
    const info = document.createElement("span");
    info.className = "sw-roster-summary";
    info.textContent = summaryText;
    bar.appendChild(info);

    const actions = document.createElement("div");
    actions.className = "sw-roster-actions";
    const addBtn = document.createElement("button");
    addBtn.type = "button";
    addBtn.className = "icon-btn compact-btn primary";
    addBtn.textContent = this.addDrawerOpen ? "收起添加" : "+ 添加 Worker";
    addBtn.onclick = () => {
      this.addDrawerOpen = !this.addDrawerOpen;
      this.renderRoster(true);
    };
    actions.appendChild(addBtn);
    bar.appendChild(actions);
    wrap.appendChild(bar);

    // Inline Add Worker Drawer
    if (this.addDrawerOpen) {
      wrap.appendChild(this.buildAddWorkerDrawer());
    }

    wrap.appendChild(this.buildMemberGrid());
    this.rosterPane.appendChild(wrap);
  }

  private buildMemberGrid(): HTMLElement {
    // Member Cards
    const grid = document.createElement("div");
    grid.className = "sw-member-grid";
    for (const m of this.state?.members || []) {
      const card = document.createElement("div");
      card.className = `sw-member-card state-${m.state}${this.focusedMember === m.name ? " focused" : ""}`;

      const top = document.createElement("div");
      top.className = "sw-mem-top";
      const left = document.createElement("div");
      left.className = "sw-mem-id";
      const dur = m.state === "working" && m.activeStartedMs > 0 ? ` · ${fmtDur(Date.now() - m.activeStartedMs)}` : "";
      left.innerHTML = `
        <span class="sw-dot ${this.esc(m.state)}"></span>
        <strong>${this.esc(m.name)}</strong>
        <span class="sw-role-tag">${this.esc(m.role)}</span>
        <span class="model-prov-tag ${this.esc(m.vendor)}">${m.vendor === "antigravity" ? "AG" : m.vendor === "claude" ? "CL" : "CX"}</span>
      `;
      const stateBadge = document.createElement("span");
      stateBadge.className = `sw-state-lbl st-${m.state}`;
      stateBadge.textContent = `${m.state}${dur}`;
      top.appendChild(left);
      top.appendChild(stateBadge);
      card.appendChild(top);

      const meta = document.createElement("div");
      meta.className = "sw-mem-meta";
      const wsLabel = m.workspaceMode === "share" ? `worktree: ${m.workspaceBranch || "share"}` : "共享主目录 (inherit)";
      meta.textContent = `${m.model || "默认模型"} · ${wsLabel} · 频道 ${m.channels.map((c) => `#${c}`).join(" ")}`;
      card.appendChild(meta);

      if (m.quotaError) {
        const qe = document.createElement("div");
        qe.className = "sw-mem-quota-err";
        qe.textContent = `⚠ 额度不足：${m.quotaError}`;
        card.appendChild(qe);
      }

      if (m.worktreeStatus && m.state !== "killed") {
        const wsBox = document.createElement("div");
        wsBox.className = "sw-wt-box";
        wsBox.textContent = `改动状态：未提交 ${m.worktreeStatus.dirtyCount} 个 · 未合入提交 ${m.worktreeStatus.unmergedCount} 个`;
        card.appendChild(wsBox);
      }

      // Controls row
      if (m.state !== "killed") {
        const ctrl = document.createElement("div");
        ctrl.className = "sw-mem-controls";

        const mentionBtn = document.createElement("button");
        mentionBtn.type = "button";
        mentionBtn.className = "icon-btn compact-btn";
        mentionBtn.textContent = `@${m.name}`;
        mentionBtn.onclick = () => {
          this.host.insertComposerPrefix(`@${m.name} `);
          this.setTab("board");
        };
        ctrl.appendChild(mentionBtn);

        const viewBtn = document.createElement("button");
        viewBtn.type = "button";
        viewBtn.className = "icon-btn compact-btn";
        viewBtn.textContent = this.focusedMember === m.name ? "收起详情" : "详情流";
        viewBtn.onclick = () => {
          this.focusedMember = this.focusedMember === m.name ? "" : m.name;
          this.renderRoster(true);
        };
        ctrl.appendChild(viewBtn);

        if (m.name !== "coordinator" && m.state !== "working") {
          const modelSel = document.createElement("select");
          modelSel.className = "sw-model-select";
          modelSel.title = "原地切换模型（保留上下文）";
          const opts = VENDOR_MODELS[m.vendor] || [];
          const list = opts.includes(m.model) ? opts : [m.model, ...opts].filter(Boolean);
          for (const mid of list) {
            const o = document.createElement("option");
            o.value = mid;
            o.textContent = mid;
            o.selected = mid === m.model;
            modelSel.appendChild(o);
          }
          modelSel.onchange = async () => {
            try {
              await this.host.callTool("hub_swarm", {
                action: "model",
                roomId: this.host.getRoomId(),
                name: m.name,
                model: modelSel.value,
                reason: "用户手动在成员面板切换",
              });
              this.host.showHint(`✓ 已将 ${m.name} 切换为 ${modelSel.value}`, 2500);
              await this.host.refreshRoom();
            } catch (err) {
              this.host.showHint(`换模失败: ${String(err)}`, 4000);
            }
          };
          ctrl.appendChild(modelSel);
        }

        if (m.workspaceMode === "share" && m.workspaceBranch) {
          const mergeBtn = document.createElement("button");
          mergeBtn.type = "button";
          mergeBtn.className = "icon-btn compact-btn primary";
          mergeBtn.textContent = "合入主分支";
          mergeBtn.onclick = async () => {
            mergeBtn.disabled = true;
            try {
              const res = await this.host.callTool("hub_swarm", {
                action: "merge",
                roomId: this.host.getRoomId(),
                name: m.name,
                mergeMode: "merge",
              });
              this.host.showHint(`✓ 合入完成 (${String(res.mergedCommits ?? 0)} 个提交)`, 3200);
              await this.host.refreshRoom();
            } catch (err) {
              this.host.showHint(`合入拦截: ${String(err)}`, 5000);
            } finally {
              mergeBtn.disabled = false;
            }
          };
          ctrl.appendChild(mergeBtn);
        }

        if (m.state === "working" && m.name !== "coordinator") {
          const stopBtn = document.createElement("button");
          stopBtn.type = "button";
          stopBtn.className = "icon-btn compact-btn danger";
          stopBtn.textContent = "中断";
          stopBtn.onclick = async () => {
            await this.host.callTool("hub_swarm", {
              action: "interrupt",
              roomId: this.host.getRoomId(),
              name: m.name,
            });
            this.host.showHint(`已中断 ${m.name}`, 2000);
            await this.host.refreshRoom();
          };
          ctrl.appendChild(stopBtn);
        }

        if (m.name !== "coordinator") {
          const killBtn = document.createElement("button");
          killBtn.type = "button";
          killBtn.className = "icon-btn compact-btn danger";
          killBtn.textContent = "退场 Kill";
          killBtn.onclick = async () => {
            killBtn.disabled = true;
            try {
              await this.host.callTool("hub_swarm", {
                action: "kill",
                roomId: this.host.getRoomId(),
                name: m.name,
                force: false,
              });
              this.host.showHint(`✓ 已回收成员 ${m.name}`, 2400);
              await this.host.refreshRoom();
            } catch (err) {
              this.host.showHint(String(err), 5500);
            } finally {
              killBtn.disabled = false;
            }
          };
          ctrl.appendChild(killBtn);
        }

        card.appendChild(ctrl);
      }

      // Expanded member detail stream
      if (this.focusedMember === m.name) {
        const detail = document.createElement("div");
        detail.className = "sw-mem-detail";
        const myPosts = (this.state?.posts || []).filter((p) => p.author === m.name || p.mentions.includes(m.name)).slice(-8);
        const myLive = (this.state?.liveItems || []).filter((it) => String(it.memberName || "").toLowerCase() === m.name);
        if (m.brief) {
          const br = document.createElement("div");
          br.className = "sw-mem-brief";
          br.textContent = `简报：${m.brief}`;
          detail.appendChild(br);
        }
        if (myLive.length) {
          for (const it of myLive) {
            const lv = document.createElement("div");
            lv.className = "sw-mem-live-line";
            lv.textContent = `[实时] ${String(it.title || "")}: ${String(it.text || "").slice(-260)}`;
            detail.appendChild(lv);
          }
        }
        if (myPosts.length) {
          for (const p of myPosts) {
            const pl = document.createElement("div");
            pl.className = "sw-mem-post-line";
            pl.textContent = `#${p.seq} [${p.author}] ${p.text.slice(0, 220)}`;
            detail.appendChild(pl);
          }
        } else if (!myLive.length) {
          const em = document.createElement("div");
          em.className = "sw-mem-brief";
          em.textContent = "该成员暂无留言板交互记录。";
          detail.appendChild(em);
        }
        card.appendChild(detail);
      }

      grid.appendChild(card);
    }
    return grid;
  }

  private buildAddWorkerDrawer(): HTMLElement {
    const box = document.createElement("div");
    box.className = "sw-add-drawer";
    box.innerHTML = `
      <div class="sw-add-head">
        <span class="sw-add-title">添加并发成员</span>
        <div class="sw-presets">
          <button type="button" class="sw-preset-btn" data-preset="codex-dev">+ Codex 实施</button>
          <button type="button" class="sw-preset-btn" data-preset="claude-ver">+ Claude 验收</button>
          <button type="button" class="sw-preset-btn" data-preset="ag-res">+ AG 调研</button>
        </div>
      </div>
      <div class="sw-add-grid">
        <label class="sw-field">
          <span class="sw-field-lbl">成员代号</span>
          <input id="swAddName" class="input-sm" type="text" placeholder="如 codex-map / verifier" />
        </label>
        <label class="sw-field">
          <span class="sw-field-lbl">执行引擎</span>
          <div class="select-wrap">
            <select id="swAddVendor" class="thread-select">
              <option value="codex">Codex CLI (exec)</option>
              <option value="claude">Claude Code CLI</option>
              <option value="antigravity">Antigravity (Neon High)</option>
            </select>
            <svg class="select-caret" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"></polyline></svg>
          </div>
        </label>
        <label class="sw-field">
          <span class="sw-field-lbl">角色定位</span>
          <div class="select-wrap">
            <select id="swAddRole" class="thread-select">
              <option value="worker">执行作者 (Worker)</option>
              <option value="verifier">独立验收 (Verifier · 只读)</option>
              <option value="narrator">总览叙事 (Narrator)</option>
              <option value="monitor">防卡死巡检 (Monitor)</option>
            </select>
            <svg class="select-caret" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"></polyline></svg>
          </div>
        </label>
        <label class="sw-field">
          <span class="sw-field-lbl">工作区隔离</span>
          <div class="select-wrap">
            <select id="swAddWs" class="thread-select">
              <option value="inherit">共享主目录 (inherit)</option>
              <option value="share">独立 git worktree (share)</option>
            </select>
            <svg class="select-caret" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"></polyline></svg>
          </div>
        </label>
        <label class="sw-field">
          <span class="sw-field-lbl">指定模型（可选）</span>
          <input id="swAddModel" class="input-sm" type="text" placeholder="留空走默认锁定模型" />
        </label>
        <label class="sw-field">
          <span class="sw-field-lbl">子频道（可选）</span>
          <input id="swAddChannel" class="input-sm" type="text" placeholder="留空为 main" />
        </label>
      </div>
      <label class="sw-field">
        <span class="sw-field-lbl">公开任务简报 (Brief)</span>
        <textarea id="swAddBrief" class="sw-add-brief" rows="3" placeholder="写明负责文件、禁改边界与验收标准..."></textarea>
      </label>
      <div class="sw-add-foot">
        <span class="settings-desc">首次添人将按设置自动挂载 Narrator + Monitor</span>
        <button id="swAddSubmitBtn" class="icon-btn compact-btn primary" type="button">加入并启动</button>
      </div>
    `;
    const nameInput = box.querySelector("#swAddName") as HTMLInputElement;
    const vendorSel = box.querySelector("#swAddVendor") as HTMLSelectElement;
    const roleSel = box.querySelector("#swAddRole") as HTMLSelectElement;
    const wsSel = box.querySelector("#swAddWs") as HTMLSelectElement;
    const modelInput = box.querySelector("#swAddModel") as HTMLInputElement;
    const chInput = box.querySelector("#swAddChannel") as HTMLInputElement;
    const briefInput = box.querySelector("#swAddBrief") as HTMLTextAreaElement;

    const bpImpl = this.state?.blueprint?.effective?.implementer;
    const defVendor = bpImpl?.vendor || this.host.getDefaultVendor?.();
    const initialVendor =
      this.addDraft.vendor ||
      (defVendor && ["codex", "claude", "antigravity"].includes(defVendor) ? defVendor : "codex");
    nameInput.value = this.addDraft.name;
    vendorSel.value = initialVendor;
    roleSel.value = this.addDraft.role || "worker";
    wsSel.value = this.addDraft.workspace || bpImpl?.workspace || "share";
    modelInput.value = this.addDraft.model || (bpImpl?.model && initialVendor === bpImpl.vendor ? bpImpl.model : "");
    chInput.value = this.addDraft.channel;
    briefInput.value = this.addDraft.brief;

    const syncDraft = () => {
      this.addDraft = {
        name: nameInput.value,
        vendor: vendorSel.value,
        role: roleSel.value,
        workspace: wsSel.value,
        model: modelInput.value,
        channel: chInput.value,
        brief: briefInput.value,
      };
    };
    nameInput.oninput = syncDraft;
    vendorSel.onchange = syncDraft;
    roleSel.onchange = syncDraft;
    wsSel.onchange = syncDraft;
    modelInput.oninput = syncDraft;
    chInput.oninput = syncDraft;
    briefInput.oninput = syncDraft;

    box.querySelectorAll<HTMLButtonElement>(".sw-preset-btn").forEach((btn) => {
      btn.onclick = () => {
        const p = btn.dataset.preset;
        if (p === "codex-dev") {
          nameInput.value = "codex-dev";
          vendorSel.value = "codex";
          roleSel.value = "worker";
          wsSel.value = "share";
        } else if (p === "claude-ver") {
          nameInput.value = "verifier";
          vendorSel.value = "claude";
          roleSel.value = "verifier";
          wsSel.value = "inherit";
        } else if (p === "ag-res") {
          nameInput.value = "researcher";
          vendorSel.value = "antigravity";
          roleSel.value = "worker";
          wsSel.value = "inherit";
        }
        syncDraft();
        briefInput.focus();
      };
    });
    const submitBtn = box.querySelector("#swAddSubmitBtn") as HTMLButtonElement;
    submitBtn.onclick = async () => {
      const name = (box.querySelector("#swAddName") as HTMLInputElement).value.trim().toLowerCase();
      const vendor = (box.querySelector("#swAddVendor") as HTMLSelectElement).value;
      const role = (box.querySelector("#swAddRole") as HTMLSelectElement).value;
      const workspace = (box.querySelector("#swAddWs") as HTMLSelectElement).value;
      const model = (box.querySelector("#swAddModel") as HTMLInputElement).value.trim();
      const chRaw = (box.querySelector("#swAddChannel") as HTMLInputElement).value.trim();
      const brief = (box.querySelector("#swAddBrief") as HTMLTextAreaElement).value.trim();
      if (!name) {
        this.host.showHint("请输入小写英文成员名（如 codex-map）", 3000);
        return;
      }
      if (!brief && role !== "narrator" && role !== "monitor") {
        this.host.showHint("请输入该成员的任务简报 (Brief)", 3000);
        return;
      }
      submitBtn.disabled = true;
      try {
        const res = await this.host.callTool("hub_swarm", {
          action: "add",
          roomId: this.host.getRoomId(),
          name,
          vendor,
          role,
          workspace,
          ...(model ? { model } : {}),
          ...(chRaw ? { channels: [chRaw] } : {}),
          brief,
        });
        const helpers = Array.isArray(res.autoAttachedHelpers) && res.autoAttachedHelpers.length
          ? `（已自动挂载 ${res.autoAttachedHelpers.join(" + ")}）`
          : "";
        this.addDrawerOpen = false;
        this.addDraft = { name: "", vendor: "", role: "worker", workspace: "inherit", model: "", channel: "", brief: "" };
        this.host.showHint(`✓ 已加入成员 @${name}${helpers}`, 3000);
        await this.host.refreshRoom();
      } catch (err) {
        this.host.showHint(`添加失败: ${String(err)}`, 4800);
      } finally {
        submitBtn.disabled = false;
      }
    };
    return box;
  }

  private esc(raw: string): string {
    return String(raw || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }
}
