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

const MEMBER_STATES: Record<string, string> = {
  working: "运行中",
  waiting: "待命",
  stopped: "已停止",
  killed: "已退场",
};

const WORKSTREAM_STATES: Record<string, string> = {
  queued: "待开始",
  active: "进行中",
  review: "待复核",
  blocked: "受阻",
  failed: "失败",
  done: "已完成",
};

function fmtDur(ms: number): string {
  const s = Math.max(0, Math.floor(ms / 1000));
  if (s < 60) return `${s}s`;
  const hours = Math.floor(s / 3600);
  const minutes = Math.floor((s % 3600) / 60);
  const seconds = String(s % 60).padStart(2, "0");
  return hours ? `${hours}h${String(minutes).padStart(2, "0")}m${seconds}s` : `${minutes}m${seconds}s`;
}

function shortModelName(model: string): string {
  return model
    .replace(/^gpt-/i, "GPT-")
    .replace(/^gemini-/i, "Gemini ")
    .replace(/^claude-/i, "")
    .replace(/(\d)-(\d+)(?=-|$)/g, "$1.$2")
    .replace(/(^|-)([a-z])/g, (_, sep: string, ch: string) => (sep ? " " : "") + ch.toUpperCase()) ||
    "默认模型";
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
  private feedbackDefault = false;
  private readonly memberActionsInFlight = new Set<string>();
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
      room: next.roomId,
      t: this.activeTab,
      en: next.swarmEnabled,
      h: next.boardHead,
      d: next.swarmDone,
      m: (next.members || []).map((m) => this.activeTab === "roster" ? [
        m.name, m.state, m.role, m.vendor, m.model, m.activeStartedMs, m.workspaceMode, m.workspaceBranch,
        m.workspacePath, m.quotaError, m.worktreeStatus?.dirtyCount, m.worktreeStatus?.unmergedCount,
        m.name === this.focusedMember ? [m.brief, m.channels, m.lastPostSeq] : null,
      ] : [m.name, m.state]),
      max: next.maxWorkers,
      title: next.title,
      ov: this.activeTab === "overview" ? [
        next.overview?.source, next.overview?.hasCustomHtml, viewObj,
        this.showCustomHtml ? next.overview?.customHtml : undefined,
      ] : undefined,
      live: this.activeTab === "roster" && this.focusedMember ? next.liveItems : undefined,
      ch: this.selectedChannel,
      fm: this.focusedMember,
      ad: this.addDrawerOpen,
    });
    if (digest === this.lastDigest) return;
    // Let the next poll apply the change once the feedback editor loses focus.
    if (this.activeTab === "overview" && this.overviewPane.contains(document.activeElement)) return;
    this.lastDigest = digest;
    if (this.activeTab === "overview") this.renderOverview(false);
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
    this.overviewPane.replaceChildren();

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

    const goal = (view.goal && typeof view.goal === "object" ? view.goal : {}) as Record<string, unknown>;
    const phase = (view.phase && typeof view.phase === "object" ? view.phase : null) as Record<string, unknown> | null;
    const hero = document.createElement("div");
    hero.className = "sw-hero";
    const hTop = document.createElement("div");
    hTop.className = "sw-hero-top";
    const hTitle = document.createElement("h3");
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
    hLine.textContent = String(goal.line || view.headline || view.running_summary || "在「编队」添加 Worker，启动并行协作。");
    if (view.running_summary && view.running_summary !== hLine.textContent) hLine.title = String(view.running_summary);
    hero.appendChild(hLine);

    const nowMap = (view.now && typeof view.now === "object" ? view.now : {}) as Record<string, string>;
    const live = (this.state.members || []).filter((m) => m.state !== "killed");
    if (live.length) {
      const strip = document.createElement("div");
      strip.className = "sw-now-strip";
      for (const m of live) {
        const pill = document.createElement("button");
        pill.type = "button";
        pill.className = "sw-now-pill";
        const label = nowMap[m.name] || MEMBER_STATES[m.state] || m.state;
        pill.title = `${m.name} · ${label}`;
        pill.setAttribute("aria-label", pill.title);
        const dot = document.createElement("span");
        dot.className = `sw-dot ${m.state}`;
        const name = document.createElement("span");
        name.textContent = m.name;
        pill.append(dot, name);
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

    const workstreams = Array.isArray(view.workstreams) ? (view.workstreams as Array<Record<string, unknown>>) : [];
    const wsById = new Map(workstreams.map((ws) => [String(ws.id || ""), ws]));
    const rendered = new Set<Record<string, unknown>>();
    const threads = Array.isArray(view.threads) ? (view.threads as Array<Record<string, unknown>>) : [];

    if (threads.length || workstreams.length) {
      const sec = document.createElement("section");
      sec.className = "sw-section";
      const title = document.createElement("h3");
      title.className = "sw-sec-title";
      title.textContent = "成果进展";
      sec.appendChild(title);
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
        const list = document.createElement("div");
        list.className = "sw-ws-list";
        for (const id of Array.isArray(th.workstreams) ? th.workstreams : []) {
          const ws = wsById.get(String(id));
          if (!ws) continue;
          list.appendChild(this.buildWorkstreamRow(ws));
          rendered.add(ws);
        }
        if (list.childElementCount) card.appendChild(list);
        sec.appendChild(card);
      }
      const ungrouped = workstreams.filter((ws) => !rendered.has(ws));
      if (ungrouped.length) {
        const list = document.createElement("div");
        list.className = "sw-ws-list sw-thread-card";
        for (const ws of ungrouped) list.appendChild(this.buildWorkstreamRow(ws));
        sec.appendChild(list);
      }
      mainCol.prepend(sec);
    }

    const reel = (view.reel && typeof view.reel === "object" ? view.reel : null) as Record<string, unknown> | null;
    const frames = reel && Array.isArray(reel.frames) ? (reel.frames as Array<Record<string, unknown>>) : [];
    if (frames.length) {
      const sec = document.createElement("div");
      sec.className = "sw-section";
      sec.innerHTML = `<h3 class="sw-sec-title">视觉进展 <span>${frames.length}</span></h3>`;
      const strip = document.createElement("div");
      strip.className = "sw-reel-strip";
      for (const fr of frames) {
        const fPath = String(fr.path || "");
        const cap = String(fr.caption || `#${fr.seq || ""}`);
        const item = document.createElement("button");
        item.type = "button";
        item.disabled = true;
        item.className = "sw-reel-card";
        const imgSlot = document.createElement("div");
        imgSlot.className = "sw-reel-img-slot";
        imgSlot.textContent = "加载中…";
        const capEl = document.createElement("div");
        capEl.className = "sw-reel-cap";
        capEl.textContent = cap;
        capEl.title = cap;
        item.appendChild(imgSlot);
        item.appendChild(capEl);
        strip.appendChild(item);

        if (fPath) {
          void this.host.fetchImagePreview(fPath, 640).then((info) => {
            if (!imgSlot.isConnected) return;
            const img = document.createElement("img");
            img.src = info.dataUrl;
            img.alt = "";
            item.disabled = false;
            item.onclick = () => this.host.openLightbox(cap, fPath, info);
            imgSlot.replaceChildren(img);
          }).catch(() => {
            if (imgSlot.isConnected) imgSlot.textContent = "预览不可用";
          });
        } else imgSlot.textContent = "预览不可用";
      }
      sec.appendChild(strip);
      sideCol.appendChild(sec);
    }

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
    fbInput.placeholder = "向 Narrator 提建议...";
    fbInput.setAttribute("aria-label", fbInput.placeholder);
    const fbDefaultLbl = document.createElement("label");
    fbDefaultLbl.className = "sw-fb-chk";
    const fbDefChk = document.createElement("input");
    fbDefChk.type = "checkbox";
    fbDefChk.checked = this.feedbackDefault;
    fbDefChk.onchange = () => { this.feedbackDefault = fbDefChk.checked; };
    fbDefaultLbl.appendChild(fbDefChk);
    fbDefaultLbl.appendChild(document.createTextNode("全局默认"));
    const fbBtn = document.createElement("button");
    fbBtn.type = "button";
    fbBtn.className = "icon-btn compact-btn primary";
    fbBtn.textContent = "发送";
    fbBtn.onclick = async () => {
      const txt = fbInput.value.trim();
      if (!txt || fbBtn.disabled) return;
      const roomId = this.host.getRoomId();
      fbBtn.disabled = true;
      try {
        const prefix = fbDefChk.checked ? "@narrator user feedback (default): " : "@narrator user feedback: ";
        await this.host.callTool("hub_post_message", {
          roomId,
          asMember: "coordinator",
          channel: "main",
          text: `${prefix}${txt}`,
        });
        if (fbInput.value.trim() === txt) {
          fbInput.value = "";
          if (this.feedbackDraft.trim() === txt) this.feedbackDraft = "";
        }
        this.host.showHint("✓ 已向 Narrator 发送总览反馈", 2600);
        if (roomId === this.host.getRoomId()) await this.host.refreshRoom();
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
    fbInput.onkeydown = (event) => {
      if (event.key !== "Enter" || event.isComposing) return;
      event.preventDefault();
      fbBtn.click();
    };
    fbRow.append(fbInput, fbBtn);
    fbBox.append(fbRow, fbDefaultLbl);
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

  private buildWorkstreamRow(ws: Record<string, unknown>): HTMLElement {
    const short = (ws.short && typeof ws.short === "object" ? ws.short : {}) as Record<string, unknown>;
    const title = String(short.title || ws.title || ws.id || "成果");
    const rawState = String(ws.state || "queued");
    const state = Object.hasOwn(WORKSTREAM_STATES, rawState) ? rawState : "queued";
    const progress = (ws.progress && typeof ws.progress === "object" ? ws.progress : {}) as Record<string, unknown>;
    const { done, total } = progress;
    const counted = typeof done === "number" && Number.isFinite(done) &&
      typeof total === "number" && Number.isFinite(total) && total > 0;
    const percent = counted ? Math.max(0, Math.min(100, Math.round(done / total * 100))) :
      state === "done" ? 100 : undefined;
    const row = document.createElement("div");
    row.className = "sw-ws-row";
    const head = document.createElement("div");
    head.className = "sw-ws-top";
    const label = document.createElement("strong");
    label.className = "sw-ws-title";
    label.textContent = title;
    label.title = title;
    const badge = document.createElement("span");
    badge.className = `sw-ws-state st-${state}`;
    badge.textContent = WORKSTREAM_STATES[state];
    head.append(label, badge);
    if (counted) {
      const counter = document.createElement("span");
      counter.className = "sw-ws-meta";
      counter.textContent = `${done}/${total}`;
      head.appendChild(counter);
    }
    row.appendChild(head);

    if (percent !== undefined || state === "active") {
      const bar = document.createElement("div");
      bar.className = "sw-ws-bar";
      bar.setAttribute("role", "progressbar");
      bar.setAttribute("aria-label", title);
      const fill = document.createElement("div");
      fill.className = `sw-ws-fill st-${state}`;
      if (percent !== undefined) {
        bar.setAttribute("aria-valuenow", String(percent));
        fill.style.width = `${percent}%`;
      } else fill.classList.add("indeterminate");
      bar.appendChild(fill);
      row.appendChild(bar);
    } else {
      const track = document.createElement("div");
      track.className = "sw-ws-bar";
      track.setAttribute("aria-hidden", "true");
      row.appendChild(track);
    }
    const note = String(short.line || ws.note || "");
    if (note) {
      const noteEl = document.createElement("div");
      noteEl.className = "sw-ws-note";
      noteEl.textContent = note;
      row.appendChild(noteEl);
    }
    const owners = Array.isArray(ws.owners) ? ws.owners.filter(Boolean) : [];
    if (owners.length) {
      const names = document.createElement("div");
      names.className = "sw-ws-owners";
      names.setAttribute("aria-label", "负责人");
      for (const owner of owners) {
        const chip = document.createElement("span");
        chip.className = "sw-ws-owner";
        chip.textContent = String(owner);
        chip.title = chip.textContent;
        names.appendChild(chip);
      }
      row.appendChild(names);
    }
    return row;
  }

  private renderRoster(force: boolean): void {
    if (!this.state) return;
    if (force) this.lastDigest = "";

    const members = this.state.members || [];
    const execution = members.filter((m) => m.role === "worker" || m.role === "verifier");
    const activeCount = execution.filter((m) => m.state !== "killed").length;
    const summaryText = `${activeCount}/${this.state.maxWorkers} 活跃 · #${this.state.boardHead}`;
    const active = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const activeMember = active?.closest<HTMLElement>(".sw-member-card")?.dataset.memberName;
    const activeControl = active?.dataset.rosterControl;
    const existingSummary = this.rosterPane.querySelector(".sw-roster-summary");
    const existingGroups = this.rosterPane.querySelector(".sw-roster-groups");
    const existingDrawer = this.rosterPane.querySelector(".sw-add-drawer");
    if (existingSummary) existingSummary.textContent = summaryText;

    // A poll may arrive while Windows has the native model picker open.
    if (!force && this.rosterPane.contains(active) && active?.matches(".sw-model-select")) {
      this.lastDigest = "";
      return;
    }

    const groups = document.createElement("div");
    groups.className = "sw-roster-groups";
    const system = members.filter((m) => m.role !== "worker" && m.role !== "verifier");
    for (const [kind, title, items] of [
      ["execution", "执行编队", execution],
      ["system", "协管与系统", system],
    ] as const) {
      if (!items.length) continue;
      const section = document.createElement("section");
      section.className = "sw-roster-group";
      section.dataset.group = kind;
      const heading = document.createElement("h3");
      heading.className = "sw-roster-group-title";
      heading.textContent = title;
      const grid = document.createElement("div");
      grid.className = "sw-member-grid";
      for (const member of items) grid.appendChild(this.buildMemberCard(member));
      section.append(heading, grid);
      groups.appendChild(section);
    }

    if (existingGroups && Boolean(existingDrawer) === this.addDrawerOpen) {
      // Replacing only the grouped cards keeps the add form's input and IME state.
      existingGroups.replaceWith(groups);
    } else {
      const wrap = document.createElement("div");
      wrap.className = "sw-roster-wrap";
      const bar = document.createElement("div");
      bar.className = "sw-roster-toolbar";
      const summary = document.createElement("span");
      summary.className = "sw-roster-summary";
      summary.textContent = summaryText;
      const add = document.createElement("button");
      add.type = "button";
      add.className = "sw-roster-add";
      add.textContent = this.addDrawerOpen ? "收起添加" : "+ 添成员";
      add.setAttribute("aria-expanded", String(this.addDrawerOpen));
      add.onclick = () => {
        this.addDrawerOpen = !this.addDrawerOpen;
        this.renderRoster(true);
      };
      bar.append(summary, add);
      wrap.appendChild(bar);
      if (this.addDrawerOpen) wrap.appendChild(this.buildAddWorkerDrawer());
      wrap.appendChild(groups);
      this.rosterPane.replaceChildren(wrap);
    }

    if (activeMember && activeControl) {
      const card = groups.querySelector<HTMLElement>(`[data-member-name="${CSS.escape(activeMember)}"]`);
      const control = card?.querySelector<HTMLElement>(`[data-roster-control="${CSS.escape(activeControl)}"]`);
      (control || card?.querySelector<HTMLElement>(".sw-mem-top"))?.focus({ preventScroll: true });
    } else if (active?.classList.contains("sw-roster-add") && !active.isConnected) {
      this.rosterPane.querySelector<HTMLButtonElement>(".sw-roster-add")?.focus({ preventScroll: true });
    }
  }

  private buildMemberCard(m: SwarmMember): HTMLElement {
    const expanded = this.focusedMember === m.name;
    const isCoordinator = m.role === "coordinator" || m.name === "coordinator";
    const card = document.createElement("article");
    card.className = `sw-member-card state-${m.state}${expanded ? " focused" : ""}`;
    card.dataset.memberName = m.name;

    const top = document.createElement("button");
    top.type = "button";
    top.className = "sw-mem-top";
    top.dataset.rosterControl = "header";
    top.setAttribute("aria-expanded", String(expanded));
    top.title = m.name;
    const toggleDetails = () => {
      this.focusedMember = expanded ? "" : m.name;
      this.renderRoster(true);
    };
    top.onclick = toggleDetails;
    card.onclick = (ev) => {
      if (!(ev.target instanceof Element) || ev.target.closest("button, select, .sw-mem-detail")) return;
      top.focus({ preventScroll: true });
      toggleDetails();
    };

    const left = document.createElement("span");
    left.className = "sw-mem-id";
    const dot = document.createElement("span");
    dot.className = `sw-dot ${m.state}`;
    dot.setAttribute("aria-hidden", "true");
    const vendor = document.createElement("span");
    vendor.className = `sw-mem-vendor ${m.vendor}`;
    vendor.textContent = m.vendor === "antigravity" ? "AG" : m.vendor === "claude" ? "CL" : m.vendor === "codex" ? "CX" : m.vendor.slice(0, 2).toUpperCase();
    const name = document.createElement("strong");
    name.className = "sw-mem-name";
    name.textContent = m.name;
    left.append(dot, vendor, name);
    const status = document.createElement("span");
    status.className = `sw-state-lbl st-${m.state}`;
    status.textContent = MEMBER_STATES[m.state] || m.state;
    if (m.state === "working" && m.activeStartedMs > 0) {
      const time = document.createElement("span");
      time.className = "sw-mem-time wx-live-dur";
      time.dataset.liveStartMs = String(m.activeStartedMs);
      time.textContent = fmtDur(Date.now() - m.activeStartedMs);
      status.appendChild(time);
    }
    top.append(left, status);
    card.appendChild(top);

    const meta = document.createElement("div");
    meta.className = "sw-mem-meta";
    const model = document.createElement("span");
    model.className = "sw-mem-model";
    model.textContent = shortModelName(m.model);
    model.title = m.model || "默认模型";
    meta.appendChild(model);
    if (m.workspaceMode && m.workspaceMode !== "inherit") {
      const workspace = document.createElement("span");
      workspace.className = "sw-mem-workspace";
      workspace.textContent = m.workspaceMode === "share" ? "Worktree" : "分支工作区";
      workspace.title = m.workspaceBranch || m.workspacePath || m.workspaceMode;
      meta.appendChild(workspace);
    }
    const dirty = m.worktreeStatus?.dirtyCount || 0;
    const unmerged = m.worktreeStatus?.unmergedCount || 0;
    if (m.state !== "killed" && (dirty || unmerged || m.quotaError)) {
      const warnings = document.createElement("span");
      warnings.className = "sw-mem-warning";
      const problems = [
        dirty ? `未提交 ${dirty}` : "", unmerged ? `未合入 ${unmerged}` : "", m.quotaError ? "额度" : "",
      ].filter(Boolean);
      warnings.textContent = problems.join(" · ");
      warnings.title = [...problems, m.quotaError || ""].filter(Boolean).join("\n");
      meta.appendChild(warnings);
    }
    card.appendChild(meta);

    if (m.state !== "killed") {
      const controls = document.createElement("div");
      controls.className = "sw-mem-controls";
      const mention = document.createElement("button");
      mention.type = "button";
      mention.className = "sw-mem-action";
      mention.dataset.rosterControl = "mention";
      mention.textContent = "@";
      mention.setAttribute("aria-label", `点名 ${m.name}`);
      mention.title = `点名 ${m.name}`;
      mention.onclick = () => {
        this.setTab("board");
        this.host.insertComposerPrefix(`@${m.name} `);
      };
      const details = document.createElement("button");
      details.type = "button";
      details.className = "sw-mem-action";
      details.dataset.rosterControl = "details";
      details.setAttribute("aria-expanded", String(expanded));
      details.textContent = expanded ? "详情 ▴" : "详情 ▾";
      details.onclick = toggleDetails;
      controls.append(mention, details);

      if (m.state === "working" && !isCoordinator) {
        const stop = document.createElement("button");
        stop.type = "button";
        stop.className = "sw-mem-action sw-mem-stop";
        stop.dataset.rosterControl = "stop";
        stop.textContent = "中断";
        stop.onclick = () => void this.runMemberAction(m, stop, { action: "interrupt" },
          () => `已中断 ${m.name}`, "中断失败");
        controls.appendChild(stop);
      }
      card.appendChild(controls);
    }

    if (expanded) card.appendChild(this.buildMemberDetail(m, isCoordinator));
    return card;
  }

  private async runMemberAction(
    m: SwarmMember, control: HTMLButtonElement | HTMLSelectElement, args: Record<string, unknown>,
    success: (result: Record<string, unknown>) => string, failure: string,
  ): Promise<boolean> {
    const key = JSON.stringify([m.roomId, m.name]);
    if (control.disabled || this.memberActionsInFlight.has(key) || m.roomId !== this.host.getRoomId()) return false;
    this.memberActionsInFlight.add(key);
    control.disabled = true;
    try {
      const result = await this.host.callTool("hub_swarm", { ...args, roomId: m.roomId, name: m.name });
      this.host.showHint(success(result), 2800);
      if (m.roomId === this.host.getRoomId()) await this.host.refreshRoom();
      return true;
    } catch (err) {
      this.host.showHint(`${failure} · ${String(err)}`, 5000);
      return false;
    } finally {
      this.memberActionsInFlight.delete(key);
      control.disabled = false;
    }
  }

  private buildMemberDetail(m: SwarmMember, isCoordinator: boolean): HTMLElement {
    const detail = document.createElement("div");
    detail.className = "sw-mem-detail";
    if (m.state !== "killed") {
      const manage = document.createElement("div");
      manage.className = "sw-mem-management";
      if (!isCoordinator && m.state !== "working") {
        const models = [...new Set([m.model, ...(VENDOR_MODELS[m.vendor] || [])].filter(Boolean))];
        if (models.length) {
          const field = document.createElement("label");
          field.className = "sw-model-field";
          const label = document.createElement("span");
          label.textContent = "模型";
          const select = document.createElement("select");
          select.className = "sw-model-select";
          select.dataset.rosterControl = "model";
          select.title = "原地切换模型（保留上下文）";
          const group = document.createElement("optgroup");
          group.label = "可用模型";
          for (const modelId of models) {
            const option = document.createElement("option");
            option.value = modelId;
            option.textContent = modelId;
            option.selected = modelId === m.model;
            group.appendChild(option);
          }
          select.appendChild(group);
          select.onchange = async () => {
            const chosen = select.value;
            if (chosen === m.model) return;
            const ok = await this.runMemberAction(m, select, {
              action: "model", model: chosen, reason: "用户手动在成员面板切换",
            }, () => `已将 ${m.name} 切换为 ${chosen}`, "换模失败");
            if (!ok) select.value = m.model;
          };
          field.append(label, select);
          manage.appendChild(field);
        }
      }
      const actions = document.createElement("div");
      actions.className = "sw-mem-management-actions";
      if (m.workspaceMode === "share" && m.workspaceBranch) {
        const merge = document.createElement("button");
        merge.type = "button";
        merge.className = "sw-mem-action";
        merge.dataset.rosterControl = "merge";
        merge.textContent = "合入主分支";
        merge.onclick = () => void this.runMemberAction(m, merge, { action: "merge", mergeMode: "merge" },
          (res) => `合入完成（${String(res.mergedCommits ?? 0)} 个提交）`, "合入拦截");
        actions.appendChild(merge);
      }
      if (!isCoordinator) {
        const kill = document.createElement("button");
        kill.type = "button";
        kill.className = "sw-mem-action sw-mem-stop";
        kill.dataset.rosterControl = "kill";
        kill.textContent = "退场";
        kill.onclick = () => void this.runMemberAction(m, kill, { action: "kill", force: false },
          () => `已回收成员 ${m.name}`, "退场拦截");
        actions.appendChild(kill);
      }
      if (actions.childElementCount) manage.appendChild(actions);
      if (manage.childElementCount) detail.appendChild(manage);
    }

    const addLine = (className: string, text: string) => {
      const line = document.createElement("div");
      line.className = className;
      line.textContent = text;
      detail.appendChild(line);
    };
    if (m.brief) addLine("sw-mem-brief", `简报 · ${m.brief}`);
    if (m.channels?.length) addLine("sw-mem-brief", m.channels.map((channel) => `#${channel}`).join(" "));
    if (m.quotaError) addLine("sw-mem-warning", `额度 · ${m.quotaError}`);
    const posts = (this.state?.posts || []).filter((p) => p.author === m.name || p.mentions.includes(m.name)).slice(-8);
    const live = (this.state?.liveItems || []).filter((it) => String(it.memberName || "").toLowerCase() === m.name.toLowerCase());
    for (const it of live) addLine("sw-mem-live-line", `[实时] ${String(it.title || "")} ${String(it.text || "").slice(-260)}`);
    for (const post of posts) addLine("sw-mem-post-line", `#${post.seq} [${post.author}] ${post.text.slice(0, 220)}`);
    if (!posts.length && !live.length) addLine("sw-mem-brief", "暂无交互记录");
    return detail;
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
