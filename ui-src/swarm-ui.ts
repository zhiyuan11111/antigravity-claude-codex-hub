import { SwarmGraph } from "./swarm-graph";
import {
  avatar, button, el, elapsed, hasMemberWarning, personaFor, postTime, record, records, roleLabels, stateLabels,
  summaryText, svg, swarmWorking, threadsFrom, workTotals, type SwarmThread, type WorkState, type Workstream,
} from "./swarm-view-data";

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
  lastError?: string;
  updatedAtMs?: number;
  createdAtMs?: number;
  createdAtMs?: number;
  updatedAtMs?: number;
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
  authorVendor?: string;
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
  planner: { enabled: boolean; vendor: string; model: string; effort?: string; workspace: string };
  implementer: { vendor: string; model: string; effort?: string; count: number; workspace: string; permMode?: string };
  verifier: { enabled: boolean; vendor: string; model: string; effort?: string; workspace: string };
  helpers: { autoNarrator: boolean; autoMonitor: boolean; vendor: string; model: string; effort?: string };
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

export type SwarmTab = "chat" | "overview" | "board" | "roster" | "graph" | "git";

export interface SwarmUiHost {
  callTool: (name: string, args: Record<string, unknown>) => Promise<Record<string, unknown>>;
  getRoomId: () => string;
  getDefaultVendor?: () => "codex" | "claude" | "antigravity";
  showHint: (text: string, ttlMs?: number) => void;
  fetchImagePreview: (path: string, maxWidth?: number) => Promise<{ dataUrl: string; width?: number; height?: number; sizeBytes?: number; name?: string }>;
  openLightbox: (title: string, target: string, info: { dataUrl: string; width?: number; height?: number; sizeBytes?: number; name?: string }, opener?: HTMLElement) => void;
  renderBoardMarkdown: (text: string, key: string, jump: (seq: number, opener: HTMLButtonElement) => void) => HTMLElement;
  toggleWide: (open: boolean) => void;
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
  codex: ["gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-terra", "gpt-6.1-sol", "gpt-6-luna"],
};

export class SwarmUiController {
  private activeTab: SwarmTab = "chat";
  private docked = false;
  private wide = false;
  private state: SwarmStateBundle | null = null;
  private members = new Map<string, SwarmMember>();
  private postsBySeq = new Map<number, SwarmBoardPost>();
  private posts: SwarmBoardPost[] = [];
  private postsRevision = 0;
  private threads: SwarmThread[] = [];
  private contiguous = 0;
  private historyEpoch = 0;
  private historyFlight: Promise<void> | null = null;
  private historyFailedAt = 0;
  private resetGraphOnUpdate = true;
  private selectedChannel = "*";
  private focusedMember = "";
  private memberVendor = "";
  private showCustomHtml = false;
  private addDrawerOpen = false;
  private addDraft = { name: "", vendor: "", role: "worker", workspace: "inherit", model: "", effort: "", channel: "", brief: "" };
  private feedbackDraft = "";
  private feedbackDefault = false;
  private readonly memberActionsInFlight = new Set<string>();
  private readonly openMemberLogs = new Set<string>();
  private readonly memberDiffs = new Map<string, string>();
  private readonly expandedThreads = new Set<string>();
  private summaryOpen = false;
  private retiredOpen = false;
  private lastDigest = "";
  private liveDigest = "";
  private channelDigest = "";
  private boardLimit = 80;
  private boardStickToBottom = true;
  private highlighted = 0;
  private readonly nav = [...document.querySelectorAll<HTMLButtonElement>("[data-swarm-tab], [data-dock-tab]")];
  private readonly subbar = document.getElementById("swarmSubbar")!;
  private readonly workspace = document.getElementById("swarmWorkspace")!;
  private readonly workspaceTitle = document.getElementById("swarmWorkspaceTitle")!;
  private readonly workspaceStatus = document.getElementById("swarmWorkspaceStatus")!;
  private readonly dockStatus = document.getElementById("shellDockStatus")!;
  private readonly wideToggle = document.getElementById("swarmWideToggle") as HTMLButtonElement;
  private readonly chanBar = document.getElementById("swarmChanPills")!;
  private readonly liveStrip = document.getElementById("swarmLiveStrip")!;
  private readonly liveStatus = document.getElementById("swarmLiveStatus")!;
  private readonly liveTitle = document.getElementById("swarmLiveTitle")!;
  private readonly liveMetrics = document.getElementById("swarmLiveMetrics")!;
  private readonly liveWorkers = document.getElementById("swarmLiveWorkers")!;
  private readonly pages = {
    overview: document.getElementById("swarmOverviewPane")!,
    board: document.getElementById("swarmBoardPane")!,
    roster: document.getElementById("swarmRosterPane")!,
    graph: document.getElementById("swarmGraphPane")!,
    git: document.getElementById("gitDiffPane")!,
  };
  private readonly overviewBody = el("div", "sw-page-stack sw-overview-body");
  private readonly feedback = el("div", "sw-feedback-box");
  private readonly boardSearch = this.search("搜索留言");
  private readonly memberSearch = this.search("搜索成员");
  private readonly boardList = el("div", "sw-board-list");
  private readonly memberList = el("div", "sw-roster-list");
  private readonly boardChannel = el("select", "sw-filter-select");
  private readonly boardAuthor = el("select", "sw-filter-select");
  private readonly boardDone = el("input");
  private readonly boardLoad = el("div", "sw-board-load");
  private readonly graphLoad = el("div", "sw-board-load hidden");
  private readonly drawerSlot = el("div", "sw-drawer-slot hidden");
  private readonly drawerToggle = button("+ 添加", "sw-control sw-roster-add");
  private readonly clearVendor = button("清除端筛选", "sw-control hidden");
  private readonly graph: SwarmGraph;

  constructor(private readonly host: SwarmUiHost) {
    this.pages.graph.append(this.graphLoad);
    this.graph = new SwarmGraph(this.pages.graph, name => this.openMember(name));
    this.setupBoard();
    this.setupMembers();
    this.setupFeedback();
    this.pages.overview.append(this.overviewBody, this.feedback);
    for (const b of this.nav) {
      const tab = (b.dataset.swarmTab || b.dataset.dockTab) as SwarmTab;
      b.onclick = () => this.setTab(tab, b);
      if (b.getAttribute("role") === "tab") b.onkeydown = event => this.handleTabKey(event, b);
    }

    this.wideToggle.onclick = () => this.host.toggleWide(!this.wide);
    document.getElementById("swarmKickoffBtn")!.onclick = () => {
      const bp = this.state?.blueprint?.effective;
      const lbl = bp?.label || "默认蓝图";
      const pace = bp?.kickoffMode === "direct_spawn" ? "直接拆分开工" : "先开短会再派人";
      this.setTab("chat");
      this.host.insertComposerPrefix("请按当前默认蜂群蓝图（" + lbl + " · " + pace + "）开会并派群推进以下目标：\n");
      this.host.showHint("已载入「" + lbl + "」派群指令，补全目标后发送", 2800);
    };
    const quickAdd = document.getElementById("swarmQuickAddBtn") as HTMLButtonElement;
    quickAdd.onclick = () => {
      this.setTab("roster", quickAdd);
      this.toggleDrawer(true);
    };
    this.syncTabs();
  }

  private handleTabKey(event: KeyboardEvent, button: HTMLButtonElement): void {
    const group = [...(button.parentElement?.querySelectorAll<HTMLButtonElement>("[role=tab]") ?? [])].filter(b => !b.classList.contains("hidden"));
    let index = group.indexOf(button);
    if (event.key === "Home") index = 0;
    else if (event.key === "End") index = group.length - 1;
    else if (event.key === "ArrowRight") index = (index + 1) % group.length;
    else if (event.key === "ArrowLeft") index = (index + group.length - 1) % group.length;
    else return;
    if (!group[index]) return;
    event.preventDefault();
    group[index].click();
    group[index].focus({ preventScroll: true });
  }

  public getBlueprintBundle(): SwarmBlueprintBundle | null { return this.state?.blueprint || null; }
  public getTab(): SwarmTab { return this.activeTab; }
  public getSelectedChannel(): string { return this.selectedChannel; }

  public getLiveMemberNames(): string[] {
    return [...new Set([...this.members.values()].filter(m => m.state !== "killed")
      .flatMap(m => m.groupName ? [m.name, m.groupName] : [m.name]))];
  }

  public setVisible(visible: boolean): void {
    this.subbar.classList.toggle("hidden", !visible);
    for (const b of this.nav) {
      if (b.dataset.dockTab && b.dataset.dockTab !== "chat" && b.dataset.dockTab !== "git") {
        b.classList.toggle("hidden", !visible);
      }
    }
    if (!visible && this.activeTab !== "chat" && this.activeTab !== "git") this.setTab("chat");
  }

  public setDocked(docked: boolean): void {
    this.docked = docked;
    this.syncTabs();
  }

  public setWide(open: boolean): void {
    this.wide = open;
    this.syncTabs();
  }

  private syncTabs(): void {
    for (const b of this.nav) {
      const selected = (b.dataset.swarmTab || b.dataset.dockTab) === this.activeTab;
      b.classList.toggle("active", selected);
      if (b.getAttribute("role") !== "tab") continue;
      b.setAttribute("aria-selected", String(selected));
      b.tabIndex = selected || (this.activeTab === "chat" && b.closest(".sw-wide-tabs") && b.dataset.swarmTab === "overview") ? 0 : -1;
    }
    this.workspace.classList.toggle("hidden", this.activeTab === "chat");
    this.workspaceStatus.classList.toggle("hidden", this.activeTab === "graph" || this.activeTab === "git");
    if (this.activeTab === "git") {
      this.workspaceTitle.textContent = "变更与时光机";
    } else if (this.state?.swarmTitle) {
      this.workspaceTitle.textContent = this.state.swarmTitle;
    } else {
      this.workspaceTitle.textContent = "蜂群";
    }
    this.dockStatus.classList.toggle("hidden", this.activeTab !== "chat");
    for (const [name, page] of Object.entries(this.pages)) page.classList.toggle("hidden", name !== this.activeTab);
    this.wideToggle.classList.toggle("hidden", !this.docked);
    this.wideToggle.textContent = this.wide ? "↙ 收回" : "↗ 宽屏展开";
    this.wideToggle.setAttribute("aria-pressed", String(this.wide));
    this.graph.setVisible(this.activeTab === "graph");
    this.chanBar.classList.toggle("hidden", this.activeTab !== "chat" || (this.state?.channels.length ?? 0) <= 1 ||
      !this.liveStrip.classList.contains("hidden"));
  }

  public setTab(tab: SwarmTab, opener?: HTMLButtonElement): void {
    const changed = tab !== this.activeTab;
    this.activeTab = tab;
    if (changed && tab === "board" && !this.highlighted) this.boardStickToBottom = true;
    this.syncTabs();
    this.host.onTabChange(tab, opener);
    if (changed && tab !== "git") this.renderActive(true);
    if (tab !== "chat" && tab !== "git") void this.loadHistory();
  }

  public openMember(name: string, opener?: HTMLButtonElement): void {
    const m = this.members.get(name);
    if (!m) return;
    this.memberSearch.value = "";
    this.memberVendor = "";
    this.focusedMember = name;
    if (m.state === "killed") this.retiredOpen = true;
    this.setTab("roster", opener);
    this.renderMembers();
    this.scrollToMember(name);
  }

  public getSyncedBoardSeq(roomId: string): number {
    if (!this.state || this.state.roomId !== roomId) return 0;
    return this.boardHead();
  }

  public refreshWarnings(): void {
    if (!this.state) return;
    const all = [...this.members.values()];
    this.workspaceStatus.dataset.tone = all.some(m => hasMemberWarning(m)) ? "warning" : this.state.swarmDone ? "done" : "live";
    this.renderLiveStrip();
    this.renderActive(false);
  }

  public openVendor(vendor: string, opener: HTMLButtonElement): void {
    const matches = [...this.members.values()].filter(m => m.vendor === vendor && m.state !== "killed" &&
      (m.state === "working" || hasMemberWarning(m)));
    if (matches.length === 1) {
      this.openMember(matches[0].name, opener);
      return;
    }
    this.memberVendor = vendor;
    this.memberSearch.value = "";
    this.focusedMember = "";
    this.setTab("roster", opener);
    this.renderMembers();
    this.memberSearch.focus({ preventScroll: true });
  }

  private scrollToMember(name: string) {
    const row = this.memberList.querySelector<HTMLElement>('[data-member-name="' + CSS.escape(name) + '"] .sw-member-heading');
    row?.scrollIntoView({ block: "nearest" });
    row?.focus({ preventScroll: true });
  }

  public applyState(raw: unknown): void {
    if (!raw || typeof raw !== "object") return;
    const next = raw as SwarmStateBundle;
    if (next.roomId !== this.host.getRoomId()) return;
    const roomChanged = this.state?.roomId !== next.roomId;
    const rewound = !roomChanged && (this.state?.boardHead || 0) > next.boardHead;
    if (roomChanged || rewound) {
      this.postsBySeq.clear();
      this.posts = [];
      this.postsRevision++;
      this.contiguous = 0;
      this.historyEpoch++;
      this.historyFlight = null;
      this.historyFailedAt = 0;
      this.resetGraphOnUpdate = true;
      this.lastDigest = "";
      this.highlighted = 0;
      if (roomChanged) this.resetRoomControls();
    }
    this.state = next;
    if (roomChanged || rewound) this.renderHistoryStatus();
    this.members = new Map((next.members || []).map(m => [m.name, m]));
    this.mergePosts(next.posts || []);
    this.threads = threadsFrom(record(next.overview?.view), next.members || [], this.posts);
    this.workspaceTitle.textContent = next.title || "蜂群";
    this.workspaceTitle.title = this.workspaceTitle.textContent;
    this.workspaceStatus.textContent = next.swarmDone ? "已结项" : "运行中";
    this.workspaceStatus.dataset.tone = (next.members || []).some(hasMemberWarning) ? "warning" : next.swarmDone ? "done" : "live";
    for (const badge of document.querySelectorAll<HTMLElement>("[data-swarm-count]")) {
      badge.textContent = String(badge.dataset.swarmCount === "board" ? this.boardHead() : this.activeMembers().length);
    }
    this.renderLiveStrip();
    this.renderChannels();
    this.renderActive(roomChanged || rewound);
    if (this.activeTab !== "chat") void this.loadHistory();
  }

  private resetRoomControls() {
    this.selectedChannel = "*";
    this.focusedMember = "";
    this.memberVendor = "";
    this.showCustomHtml = false;
    this.expandedThreads.clear();
    this.openMemberLogs.clear();
    this.memberDiffs.clear();
    this.summaryOpen = false;
    this.retiredOpen = false;
    this.boardLimit = 80;
    this.boardStickToBottom = true;
    this.channelDigest = "";
    this.boardSearch.value = "";
    this.memberSearch.value = "";
    this.boardDone.checked = false;
    this.addDrawerOpen = false;
    this.addDraft = { name: "", vendor: "", role: "worker", workspace: "inherit", model: "", effort: "", channel: "", brief: "" };
    this.drawerToggle.setAttribute("aria-expanded", "false");
    this.drawerToggle.textContent = "+ 添加";
    this.drawerSlot.classList.add("hidden");
    this.drawerSlot.replaceChildren();
    this.feedbackDraft = "";
    const feedbackInput = this.feedback.querySelector("input[type=text]");
    if (feedbackInput instanceof HTMLInputElement) feedbackInput.value = "";
  }

  private boardHead(): number {
    return Math.max(this.state?.boardHead || 0, this.posts[this.posts.length - 1]?.seq || 0);
  }

  private activeMembers() {
    return [...this.members.values()].filter(m => m.state !== "killed");
  }

  private mergePosts(posts: SwarmBoardPost[]): void {
    let changed = false;
    for (const p of posts) {
      if (p.roomId !== this.state?.roomId || !Number.isSafeInteger(p.seq) || p.seq < 1) continue;
      const previous = this.postsBySeq.get(p.seq);
      if (!previous || JSON.stringify(previous) !== JSON.stringify(p)) {
        this.postsBySeq.set(p.seq, { ...p, mentions: p.mentions || [] });
        changed = true;
      }
    }
    if (!changed) return;
    this.postsRevision++;
    while (this.postsBySeq.has(this.contiguous + 1)) this.contiguous++;
    this.posts = [...this.postsBySeq.values()].sort((a, b) => a.seq - b.seq);
  }

  private loadHistory(retry = false): Promise<void> {
    if (this.historyFlight) return this.historyFlight;
    const roomId = this.state?.roomId;
    const epoch = this.historyEpoch;
    if (!roomId || this.contiguous >= this.boardHead() ||
        (!retry && this.historyFailedAt === this.boardHead())) return Promise.resolve();
    this.historyFlight = Promise.resolve().then(() => this.fillHistory(roomId, epoch));
    this.renderHistoryStatus();
    return this.historyFlight;
  }

  private async fillHistory(roomId: string, epoch: number): Promise<void> {
    if (epoch !== this.historyEpoch) return;
    try {
      while (epoch === this.historyEpoch && this.contiguous < this.boardHead()) {
        const since = this.contiguous;
        // A synthetic reader avoids changing any roster member's lastReadSeq.
        const page = await this.host.callTool("hub_read_board", { roomId, channel: "*", since, limit: 250, asMember: "@ui-reader" });
        if (epoch !== this.historyEpoch || roomId !== this.host.getRoomId()) return;
        if (page.ok === false || (page.roomId && page.roomId !== roomId)) throw new Error("留言板响应不属于当前频道");
        this.mergePosts(Array.isArray(page.posts) ? page.posts as SwarmBoardPost[] : []);
        if (this.contiguous === since) throw new Error("留言板历史未返回下一页");
      }
      this.historyFailedAt = 0;
      this.threads = threadsFrom(record(this.state?.overview?.view), [...this.members.values()], this.posts);
      this.renderActive(true);
      this.renderLiveStrip();
    } catch {
      if (epoch === this.historyEpoch) this.historyFailedAt = this.boardHead();
    } finally {
      if (epoch === this.historyEpoch) {
        this.historyFlight = null;
        this.renderHistoryStatus();
      }
    }
  }

  private renderActive(force = false) {
    if (!this.state || this.activeTab === "chat") return;
    const selected = this.activeTab;
    const view = this.state.overview;
    const digest = JSON.stringify([
      selected, this.postsRevision, this.boardHead(), this.state.swarmDone,
      [...this.members.values()].map(m => [m.name,m.role,m.vendor,m.state,m.model,m.brief,m.lastPostSeq,m.activeStartedMs,
        m.groupName,m.quotaError,m.lastError,hasMemberWarning(m),m.worktreeStatus?.dirtyCount,m.worktreeStatus?.unmergedCount]),
      selected === "roster" ? this.state.liveItems : null,
      selected === "overview" || selected === "graph" ? view : null,
    ]);
    if (!force && digest === this.lastDigest) return;
    if (selected === "roster" && !force && document.activeElement?.matches(".sw-model-select")) return;
    this.lastDigest = digest;
    if (selected === "overview") this.renderOverview();
    else if (selected === "board") this.renderBoard();
    else if (selected === "roster") this.renderMembers();
    else {
      this.graph.setData({ members: [...this.members.values()], posts: this.posts, threads: this.threads,
        head: this.boardHead() }, this.resetGraphOnUpdate);
      this.resetGraphOnUpdate = false;
    }
  }

  private renderChannels() {
    const channels = this.state?.channels || [];
    const digest = JSON.stringify([channels.map(c => [c.channel, c.archived]), this.selectedChannel]);
    if (digest !== this.channelDigest) {
      this.channelDigest = digest;
      if (this.selectedChannel !== "*" && !channels.some(c => c.channel === this.selectedChannel)) this.selectedChannel = "*";
      this.chanBar.replaceChildren();
      for (const c of [{ channel: "*", archived: false }, ...channels]) {
        const b = button(c.channel === "*" ? "全部频道" : "#" + c.channel, "swarm-chan-pill");
        b.classList.toggle("active", c.channel === this.selectedChannel);
        b.setAttribute("aria-pressed", String(c.channel === this.selectedChannel));
        b.disabled = c.archived;
        b.onclick = () => {
          this.selectedChannel = c.channel;
          this.renderChannels();
        };
        this.chanBar.appendChild(b);
      }
    }
    this.chanBar.classList.toggle("hidden", this.activeTab !== "chat" || channels.length <= 1 ||
      !this.liveStrip.classList.contains("hidden"));
  }

  private renderLiveStrip() {
    const all = [...this.members.values()];
    const working = swarmWorking(all).sort((a, b) => (a.activeStartedMs || Infinity) - (b.activeStartedMs || Infinity));
    const warnings = all.filter(hasMemberWarning);
    const enabled = Boolean(this.state?.swarmEnabled || this.boardHead() || working.length);
    const progress = workTotals(this.threads.flatMap(t => t.work));
    this.liveStrip.classList.toggle("hidden", !enabled);
    this.liveWorkers.classList.toggle("hidden", !enabled || !working.length);
    this.subbar.classList.toggle("has-swarm-live", enabled);
    this.liveStatus.textContent = this.state?.swarmDone ? "已结项" : "运行中";
    this.liveStatus.dataset.tone = warnings.length ? "warning" : this.state?.swarmDone ? "done" : "live";
    this.liveStatus.title = warnings.map(m => m.name + " · " + (m.quotaError || m.lastError)).join("\n");
    this.liveTitle.textContent = this.state?.title || "蜂群";
    this.liveTitle.title = this.liveTitle.textContent;
    const metrics = [
      working.length + " 运行中", progress.total ? progress.done + "/" + progress.total : "",
      "#" + this.boardHead(), warnings.length ? warnings.length + " 告警" : "",
    ];
    const metricsTitle = metrics.map((value, i) => value && i === 1 ? value + " 任务" : value).filter(Boolean).join(" · ");
    if ((this.liveMetrics.title || this.liveMetrics.dataset.tip) !== metricsTitle) {
      this.liveMetrics.title = metricsTitle;
      this.liveMetrics.replaceChildren(...metrics.flatMap((value, i) => {
        if (!value) return [];
        const item = el("span", "sw-live-metric" + (i === 3 ? " is-warning" : ""), value);
        if (i === 1) item.append(el("span", "sw-live-metric-label", " 任务"));
        return [item];
      }));
    }
    const signature = JSON.stringify([this.state?.roomId, working.map(m => [m.name,m.vendor,m.activeStartedMs])]);
    if (signature === this.liveDigest) return;
    this.liveDigest = signature;
    const focused = this.liveWorkers.contains(document.activeElement) ? (document.activeElement as HTMLElement).dataset.member : "";
    const children = working.slice(0, 2).map((m, i) => {
      const b = button("", "sw-live-member" + (i ? " is-second" : ""));
      b.dataset.member = m.name;
      b.dataset.persona = personaFor(m.name, m.vendor);
      b.title = "查看 @" + m.name;
      const name = el("span", "sw-live-name", "@" + m.name);
      b.append(avatar(m.name,m.vendor),name);
      if (m.activeStartedMs > 0) {
        const timer = el("span", "wx-live-dur sw-mem-time", elapsed(Date.now() - m.activeStartedMs));
        timer.dataset.liveStartMs = String(m.activeStartedMs);
        b.append(timer);
      }
      b.onclick = () => this.openMember(m.name, b);
      return b;
    });
    const overflow = (shown: number, cls: string) => {
      const b = button("+" + (working.length - shown), "sw-control sw-live-more " + cls);
      b.title = "查看其余运行成员";
      b.onclick = () => this.setTab("graph", b);
      return b;
    };
    this.liveWorkers.replaceChildren(...children);
    if (working.length > 2) this.liveWorkers.append(overflow(2, "is-wide"));
    if (working.length > 1) this.liveWorkers.append(overflow(1, "is-narrow"));
    if (focused) children.find(b => b.dataset.member === focused)?.focus({ preventScroll: true });
  }

  private search(label: string) {
    const input = el("input", "input-sm sw-search");
    input.type = "search";
    input.placeholder = label;
    input.setAttribute("aria-label", label);
    return input;
  }

  private searchField(input: HTMLInputElement) {
    const field = el("div", "sw-search-wrap");
    const icon = svg("svg", { viewBox:"0 0 20 20", width:14, height:14, fill:"none", stroke:"currentColor", "stroke-width":1.5, "aria-hidden":"true" });
    icon.append(svg("circle", { cx:8.5, cy:8.5, r:4.7 }), svg("path", { d:"m12 12 4 4", "stroke-linecap":"round" }));
    field.append(icon,input);
    return field;
  }

  private setupBoard() {
    const head = el("div", "sw-page-toolbar");
    const toggle = button("", "sw-control sw-filter-toggle");
    toggle.title = "筛选留言";
    toggle.setAttribute("aria-label", toggle.title);
    toggle.setAttribute("aria-expanded", "false");
    const icon = svg("svg", { viewBox:"0 0 20 20", width:14, height:14, stroke:"currentColor", "stroke-width":1.5, fill:"none", "aria-hidden":"true" });
    icon.append(svg("path", { d:"M2.5 4.5h15m-12.5 5h10m-7.5 5h5", "stroke-linecap":"round" }));
    toggle.append(icon);
    const filters = el("div", "sw-board-filters hidden");
    this.boardChannel.setAttribute("aria-label", "筛选频道");
    this.boardAuthor.setAttribute("aria-label", "筛选成员");
    this.boardDone.type = "checkbox";
    const done = el("label", "sw-tickbox");
    done.append(this.boardDone, el("span","","仅完成"));
    filters.append(this.boardChannel,this.boardAuthor,done);
    head.append(this.searchField(this.boardSearch), toggle);
    toggle.onclick = () => toggle.setAttribute("aria-expanded", String(!filters.classList.toggle("hidden")));
    const filter = () => { this.boardLimit = 80; this.highlighted = 0; this.renderBoard(); };
    this.boardSearch.oninput = filter;
    this.boardChannel.onchange = () => {
      this.selectedChannel = this.boardChannel.value;
      this.renderChannels();
      filter();
    };
    this.boardAuthor.onchange = this.boardDone.onchange = filter;
    const reply = button("在主输入框回复", "sw-control sw-board-reply");
    reply.onclick = () => this.mention(this.boardAuthor.value === "*" ? "" : this.boardAuthor.value);
    this.pages.board.append(head, filters, this.boardLoad, this.boardList, reply);
  }

  private setOptions(select: HTMLSelectElement, options: [string, string][], selected: string) {
    const previous = [...select.options].map(opt => [opt.value,opt.textContent]);
    if (JSON.stringify(previous) !== JSON.stringify(options)) {
      select.replaceChildren(...options.map(([value,text]) => {
        const opt = el("option", "", text);
        opt.value = value;
        return opt;
      }));
    }
    select.value = options.some(([value]) => value === selected) ? selected : "*";
  }

  private renderHistoryStatus() {
    for (const status of [this.boardLoad, this.graphLoad]) {
      status.replaceChildren();
      if (this.historyFlight) status.textContent = "正在读取历史留言…";
      else if (this.historyFailedAt) {
        const retry = button("重试读取历史", "sw-control");
        retry.onclick = () => void this.loadHistory(true);
        status.append(retry);
      }
      status.classList.toggle("hidden", !status.childNodes.length);
    }
    this.pages.graph.setAttribute("aria-busy", String(Boolean(this.historyFlight)));
  }

  private renderBoard(preserveScroll = false) {
    const channelNames = new Set([...(this.state?.channels || []).map(c => c.channel), ...this.posts.map(p => p.channel)]);
    const authorNames = new Set([...this.members.keys(), ...this.posts.map(p => p.author)]);
    this.setOptions(this.boardChannel, [["*","全部频道"], ...[...channelNames].filter(Boolean).map((name): [string,string] => [name,"#" + name])], this.selectedChannel);
    this.setOptions(this.boardAuthor, [["*","全部成员"], ...[...authorNames].sort().map((name): [string,string] => [name,"@" + name])], this.boardAuthor.value);
    this.renderHistoryStatus();
    const scroller = this.pages.board;
    const wasNearBottom = scroller.scrollHeight <= scroller.clientHeight + 48 ||
      (scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight) <= 48;
    const shouldScrollBottom = !preserveScroll && !this.highlighted && (this.boardStickToBottom || wasNearBottom);
    const query = this.boardSearch.value.trim().toLowerCase();
    const matching = this.posts.filter(p =>
      (this.boardChannel.value === "*" || p.channel === this.boardChannel.value) &&
      (this.boardAuthor.value === "*" || p.author === this.boardAuthor.value) && (!this.boardDone.checked || p.isDone) &&
      (!query || ["#" + p.seq, "@" + p.author, "#" + p.channel, p.text, ...p.mentions.map(n => "@" + n)]
        .some(part => part.toLowerCase().includes(query))));
    const oldFocus = this.boardList.contains(document.activeElement) ? document.activeElement?.closest<HTMLElement>("[data-post-seq]")?.dataset.postSeq : undefined;
    const shown = matching.slice(-this.boardLimit);
    const items: HTMLElement[] = [];
    if (matching.length > shown.length) {
      const more = button("显示更早的留言", "sw-control sw-board-more");
      more.onclick = () => {
        const prevHeight = scroller.scrollHeight;
        this.boardStickToBottom = false;
        this.boardLimit += 80;
        this.renderBoard(true);
        scroller.scrollTop += Math.max(0, scroller.scrollHeight - prevHeight);
      };
      items.push(more);
    }
    for (const p of shown) items.push(this.buildPost(p));
    if (!matching.length) items.push(el("p","sw-empty",this.posts.length ? "没有符合条件的留言。" : "留言板还没有帖子。"));
    this.boardList.replaceChildren(...items);
    if (shouldScrollBottom) {
      this.boardStickToBottom = false;
      scroller.scrollTop = scroller.scrollHeight;
      requestAnimationFrame(() => {
        if (!this.highlighted && this.activeTab === "board") scroller.scrollTop = scroller.scrollHeight;
      });
    }
    if (oldFocus && !this.highlighted) this.boardList.querySelector<HTMLElement>('[data-post-seq="' + oldFocus + '"]')?.focus({ preventScroll:true });
  }

  private buildPost(p: SwarmBoardPost): HTMLElement {
    const row = el("article", "sw-board-post");
    row.tabIndex = -1;
    row.dataset.postSeq = String(p.seq);
    row.classList.toggle("is-highlighted", p.seq === this.highlighted);
    const m = this.members.get(p.author);
    const content = el("div", "sw-board-content");
    const title = el("header", "sw-board-heading");
    const route = el("span", "sw-board-route");
    const mention = button("@" + p.author, "sw-board-author");
    mention.title = "回复 @" + p.author;
    mention.onclick = () => this.mention(p.author);
    route.append(mention);
    if (p.mentions.length) {
      const recipients = el("span", "sw-board-mentions", "→ " + p.mentions.map(name => "@" + name).join(", "));
      recipients.title = recipients.textContent || "";
      route.append(recipients);
    }
    title.append(route, el("time", "sw-board-time", "#" + p.seq + (postTime(p) ? " · " + postTime(p) : "")));
    const md = this.host.renderBoardMarkdown(p.text, "sw-board:" + p.roomId + ":" + p.seq, seq => void this.jumpToPost(seq));
    md.classList.add("sw-board-md");
    if (p.isDone && !/\[done\]/i.test(p.text)) content.append(title, el("span","sw-post-done","[done]"), md);
    else content.append(title,md);
    row.append(avatar(p.author,m?.vendor || p.authorVendor),content);
    return row;
  }

  private async jumpToPost(seq: number) {
    this.highlighted = seq;
    this.boardStickToBottom = false;
    if (!this.postsBySeq.has(seq) && seq <= this.boardHead()) await this.loadHistory(true);
    if (seq !== this.highlighted || this.activeTab !== "board") return;
    if (!this.postsBySeq.has(seq)) {
      this.host.showHint("未找到留言 #" + seq, 3000);
      return;
    }
    this.boardLimit = Math.max(this.boardLimit, this.posts.length - this.posts.findIndex(p => p.seq === seq));
    this.renderBoard();
    let target = this.boardList.querySelector<HTMLElement>('[data-post-seq="' + seq + '"]');
    if (!target) {
      this.boardSearch.value = "";
      this.selectedChannel = "*";
      this.boardAuthor.value = "*";
      this.boardDone.checked = false;
      this.renderChannels();
      this.renderBoard();
      target = this.boardList.querySelector<HTMLElement>('[data-post-seq="' + seq + '"]');
    }
    target?.scrollIntoView({ block:"start" });
    target?.focus({ preventScroll:true });
  }

  private mention(name: string) {
    this.setTab("chat");
    this.host.insertComposerPrefix(name ? "@" + name + " " : "");
  }

  private progress(done: number, total: number, state: WorkState) {
    const track = el("span", "sw-progress");
    const fill = el("span", "sw-progress-fill");
    fill.dataset.state = state;
    fill.style.width = (total ? Math.min(100, done * 100 / total) : 0) + "%";
    track.append(fill);
    return track;
  }

  private renderOverview() {
    const view = record(this.state?.overview?.view);
    const goal = record(view.goal);
    const previousFocus = this.overviewBody.contains(document.activeElement)
      ? (document.activeElement as HTMLElement).dataset.focusKey : "";
    this.overviewBody.replaceChildren();
    const custom = this.state?.overview;
    if (custom?.hasCustomHtml && custom.customHtml) {
      const toggle = button(this.showCustomHtml ? "返回标准总览" : "打开叙事员视图", "sw-control sw-custom-toggle");
      toggle.dataset.focusKey = "custom";
      toggle.onclick = () => {
        this.showCustomHtml = !this.showCustomHtml;
        this.renderOverview();
      };
      this.overviewBody.append(toggle);
      if (this.showCustomHtml) {
        const frame = el("iframe", "sw-custom-frame");
        frame.title = "叙事员定制视图";
        frame.setAttribute("sandbox", "allow-scripts");
        frame.srcdoc = custom.customHtml;
        this.overviewBody.append(frame);
        this.feedback.classList.add("hidden");
        toggle.focus({ preventScroll: true });
        return;
      }
    }
    this.feedback.classList.remove("hidden");
    const goalCard = el("section","sw-goal");
    const title = el("h3","",String(goal.title || this.state?.title || "当前蜂群目标"));
    const line = el("p","",String(goal.line || view.headline || view.running_summary || "暂无目标说明。"));
    line.title = line.textContent || "";
    goalCard.append(el("div","sw-kicker","当前目标"),title,line);
    this.overviewBody.append(goalCard);

    const allWork = this.threads.flatMap(thread => thread.work);
    const progress = workTotals(allWork);
    const overall = el("details","sw-summary-progress");
    overall.open = this.summaryOpen;
    overall.ontoggle = () => { if (overall.isConnected) this.summaryOpen = overall.open; };
    const overallHeader = el("summary","sw-progress-heading");
    overallHeader.dataset.focusKey = "overall";
    const phase = el("span","sw-progress-glyph",progress.state === "done" ? "✓" : "◔");
    phase.dataset.state = progress.state;
    overallHeader.append(phase, el("strong","","已完成 " + progress.done + " / " + progress.total + " 项任务"),
      this.progress(progress.done,progress.total,progress.state),el("span","sw-chevron","⌄"));
    overall.append(overallHeader);
    if (allWork.length) {
      const rows = el("div","sw-progress-detail");
      for (const item of allWork) rows.append(this.workstreamRow(item));
      overall.append(rows);
    } else overall.append(el("p","sw-empty","暂无任务明细。"));
    this.overviewBody.append(overall);

    const overviewColumns = el("div","sw-overview-columns");
    const core = el("div","sw-page-stack");
    const side = el("div","sw-page-stack");
    if (this.threads.length) {
      const section = el("section", "sw-page-stack sw-threads");
      section.append(el("h3","sw-section-title","任务线程"));
      for (const thread of this.threads) {
        const info = workTotals(thread.work);
        const card = el("details", "sw-thread");
        card.open = this.expandedThreads.has(thread.id);
        card.ontoggle = () => {
          if (!card.isConnected) return;
          if (card.open) this.expandedThreads.add(thread.id);
          else this.expandedThreads.delete(thread.id);
        };
        const summary = el("summary","sw-thread-heading");
        summary.dataset.focusKey = "thread:" + thread.id;
        const top = el("span","sw-thread-top");
        const dot = el("i","sw-work-dot");
        dot.dataset.state = info.state;
        const name = el("strong","sw-thread-name",thread.title);
        name.title = thread.title;
        top.append(dot,name,el("span","sw-thread-state",stateLabels[info.state]),
          this.progress(info.done,info.total,info.state),el("span","sw-progress-count",info.done + "/" + info.total),el("span","sw-chevron","›"));
        summary.append(top);
        if (thread.subtitle) summary.append(el("span","sw-thread-subtitle",thread.subtitle));
        card.append(summary);
        const items = el("div","sw-progress-detail");
        if (thread.work.length) for (const item of thread.work) items.append(this.workstreamRow(item));
        else items.append(el("p","sw-empty","暂无工作流。"));
        card.append(items);
        section.append(card);
      }
      core.append(section);
    }

    const attention = records(view.attention);
    if (attention.length) {
      const section = el("section","sw-page-stack");
      section.append(el("h3","sw-section-title","需要关注"));
      for (const item of attention) {
        const short = record(item.short);
        const notice = el("div","sw-attention");
        const heading = el("strong","",String(short.title || item.title || "待跟进"));
        notice.append(heading);
        const reason = String(short.line || item.why || "");
        if (reason) notice.append(el("span","sw-attention-note",reason));
        for (const action of records(item.actions)) {
          if (action.type !== "open_conv" && action.type !== "board_post") continue;
          const b = button(String(action.label || "查看"),"sw-control");
          b.onclick = () => {
            if (action.type === "open_conv") this.openMember(String(action.target || ""));
            else {
              this.setTab("board");
              void this.jumpToPost(Number(action.target));
            }
          };
          notice.append(b);
        }
        section.append(notice);
      }
      side.append(section);
    }

    const frames = records(record(view.reel).frames);
    const reel = el("section","sw-page-stack");
    const strip = el("div","sw-reel-strip");
    for (const item of frames) {
      const path = String(item.path || "");
      if (!path) continue;
      const caption = String(item.caption || "#" + (item.seq || ""));
      const card = button("", "sw-reel-card");
      card.disabled = true;
      card.title = caption;
      const body = el("span","sw-reel-img-slot","读取预览…");
      card.append(body,el("span","sw-reel-cap",caption));
      strip.append(card);
      void this.host.fetchImagePreview(path,640).then(info => {
        if (!card.isConnected) return;
        const img = el("img");
        img.src = info.dataUrl;
        img.alt = "";
        body.replaceChildren(img);
        card.disabled = false;
        card.onclick = () => this.host.openLightbox(caption,path,info,card);
      }).catch(() => { body.textContent = "预览不可用"; });
    }
    if (strip.childElementCount) {
      reel.append(el("h3","sw-section-title","视觉进展"),strip);
      side.append(reel);
    }

    const team = el("section","sw-page-stack sw-team");
    const members = [...this.members.values()];
    const coord = members.find(m => m.role === "coordinator");
    const teamMembers = [coord, ...swarmWorking(members).slice(0,4)].filter((m): m is SwarmMember => m !== undefined);
    if (teamMembers.length) {
      team.append(el("h3","sw-section-title","协作团队"));
      const now = record(view.now);
      for (const m of teamMembers) {
        const item = button("", "sw-team-person");
        item.dataset.focusKey = "team:" + m.name;
        const text = el("span","sw-team-person-text");
        const name = m.role === "coordinator" ? roleLabels.coordinator : "@" + m.name;
        const line = String(now[m.name] || m.brief || (m.state === "working" ? "运行中" : "待命"));
        text.append(el("strong","",name), el("span","",line));
        item.append(avatar(m.name,m.vendor), text);
        item.onclick = () => this.openMember(m.name,item);
        team.append(item);
      }
      side.append(team);
    }
    if (core.childElementCount) overviewColumns.append(core);
    if (side.childElementCount) overviewColumns.append(side);
    if (core.childElementCount && side.childElementCount) overviewColumns.classList.add("has-side");
    if (overviewColumns.childElementCount) this.overviewBody.append(overviewColumns);
    if (previousFocus) this.overviewBody.querySelector<HTMLElement>('[data-focus-key="' + CSS.escape(previousFocus) + '"]')?.focus({preventScroll:true});
  }

  private workstreamRow(work: Workstream) {
    const row = el("div","sw-work-row");
    const top = el("div","sw-work-top");
    top.append(el("strong","",work.title),el("span","sw-thread-state",stateLabels[work.state]),
      this.progress(work.done,work.total,work.state),el("span","sw-progress-count",work.done + "/" + work.total));
    row.append(top);
    if (work.note) row.append(el("p","sw-work-note",work.note));
    if (work.owners.length) {
      const owners = el("div","sw-work-owners");
      for (const name of work.owners) {
        const owner = button("", "sw-work-owner");
        const label = el("span","","@" + name);
        owner.title = "负责人 @" + name;
        owner.append(avatar(name,this.members.get(name)?.vendor),label);
        owner.disabled = !this.members.has(name);
        owner.onclick = () => this.openMember(name,owner);
        owners.append(owner);
      }
      row.append(owners);
    }
    return row;
  }

  private setupFeedback() {
    const line = el("div","sw-feedback-row");
    const input = el("input","input-sm");
    input.type = "text";
    input.placeholder = "向叙事员提建议…";
    input.setAttribute("aria-label",input.placeholder);
    input.oninput = () => { this.feedbackDraft = input.value; };
    const send = button("发送", "sw-control sw-primary");
    const defaultChoice = el("label","sw-tickbox sw-fb-chk");
    const check = el("input");
    check.type = "checkbox";
    check.onchange = () => { this.feedbackDefault = check.checked; };
    defaultChoice.append(check,el("span","","全局默认"));
    line.append(input,send);
    this.feedback.append(line,defaultChoice);
    send.onclick = async () => {
      const draft = this.feedbackDraft.trim();
      if (!draft || send.disabled) return;
      const roomId = this.host.getRoomId();
      const prefix = this.feedbackDefault ? "@narrator user feedback (default): " : "@narrator user feedback: ";
      send.disabled = true;
      try {
        const response = await this.host.callTool("hub_post_message", {
          roomId, asMember:"coordinator", channel:"main", text:prefix + draft,
        });
        if (response.ok === false) throw new Error(String(response.error || "发送失败"));
        if (this.host.getRoomId() === roomId && this.feedbackDraft.trim() === draft) input.value = this.feedbackDraft = "";
        this.host.showHint("总览反馈已发送给叙事员", 2600);
        if (this.host.getRoomId() === roomId) await this.host.refreshRoom();
      } catch (err) {
        this.host.showHint("发送反馈失败 · " + String(err), 4000);
      } finally {
        send.disabled = false;
      }
    };
    input.onkeydown = e => {
      if (e.key === "Enter" && !e.isComposing) {
        e.preventDefault();
        send.click();
      }
    };
  }

  private setupMembers() {
    const toolbar = el("div","sw-page-toolbar");
    toolbar.append(this.searchField(this.memberSearch),this.drawerToggle);
    this.memberSearch.oninput = () => this.renderMembers();
    this.drawerToggle.setAttribute("aria-expanded","false");
    this.drawerToggle.onclick = () => this.toggleDrawer(!this.addDrawerOpen);
    this.clearVendor.onclick = () => {
      this.memberVendor = "";
      this.renderMembers();
      this.memberSearch.focus();
    };
    this.pages.roster.append(toolbar,this.clearVendor,this.drawerSlot,this.memberList);
  }

  private toggleDrawer(open: boolean) {
    this.addDrawerOpen = open;
    this.drawerToggle.textContent = open ? "收起" : "+ 添加";
    this.drawerToggle.setAttribute("aria-expanded", String(open));
    if (open && !this.drawerSlot.childElementCount) this.drawerSlot.append(this.buildAddWorkerDrawer());
    this.drawerSlot.classList.toggle("hidden", !open);
    if (open) this.drawerSlot.querySelector("input")?.focus({ preventScroll: true });
  }

  private renderMembers() {
    const all = [...this.members.values()];
    const query = this.memberSearch.value.trim().toLowerCase();
    const matches = (m: SwarmMember) => (!this.memberVendor || this.memberVendor === m.vendor) &&
      (!query || [m.name,m.brief,m.role,m.model,m.vendor].some(value => value?.toLowerCase().includes(query)));
    const latest = new Map<string, SwarmBoardPost>();
    for (const post of this.posts) latest.set(post.author,post);
    const coordinator = all.find(m => m.role === "coordinator" && matches(m));
    const live = all.filter(m => m.role !== "coordinator" && m.state !== "killed");
    const retired = all.filter(m => m.state === "killed");
    const active = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const activeName = this.memberList.contains(active) ? active?.closest<HTMLElement>("[data-member-name]")?.dataset.memberName : "";
    const activeControl = activeName ? active?.dataset.rosterControl : "";
    const activeSection = this.memberList.contains(active) && active?.classList.contains("sw-retired-toggle");
    this.memberList.replaceChildren();
    this.clearVendor.classList.toggle("hidden",!this.memberVendor);
    if (this.memberVendor) this.clearVendor.textContent = this.memberVendor + " · 查看全部端";
    if (coordinator) this.memberList.append(this.buildMember(coordinator,latest.get(coordinator.name)));
    const visibleLive = live.filter(matches);
    if (visibleLive.length) {
      const section = el("section","sw-roster-section");
      section.append(el("h3","sw-kicker","活跃成员 " + live.length));
      for (const m of visibleLive) section.append(this.buildMember(m,latest.get(m.name)));
      this.memberList.append(section);
    }
    const visibleRetired = retired.filter(matches);
    if (visibleRetired.length) {
      const section = el("details","sw-roster-section sw-retired");
      section.open = this.retiredOpen || Boolean(query);
      section.ontoggle = () => { if (section.isConnected && !query) this.retiredOpen = section.open; };
      const summary = el("summary","sw-kicker sw-retired-toggle");
      summary.append(el("span","","已退场 " + retired.length),el("span","sw-chevron","⌄"));
      section.append(summary);
      for (const m of visibleRetired) section.append(this.buildMember(m,latest.get(m.name)));
      this.memberList.append(section);
    }
    if (!this.memberList.childElementCount) this.memberList.append(el("p","sw-empty",query ? "没有符合条件的成员。" : "当前频道还没有成员。"));
    if (activeName && activeControl) {
      const card = this.memberList.querySelector<HTMLElement>('[data-member-name="' + CSS.escape(activeName) + '"]');
      const control = card?.querySelector<HTMLElement>('[data-roster-control="' + CSS.escape(activeControl) + '"]');
      control?.focus({ preventScroll:true });
    } else if (activeSection) this.memberList.querySelector<HTMLElement>(".sw-retired-toggle")?.focus({ preventScroll:true });
  }

  private buildMember(member: SwarmMember, post?: SwarmBoardPost) {
    const expanded = this.focusedMember === member.name;
    const isCoordinator = member.role === "coordinator";
    const row = el("article","sw-member-row");
    row.dataset.memberName = member.name;
    row.dataset.state = member.state;
    row.classList.toggle("is-coordinator",isCoordinator);
    const heading = button("", "sw-member-heading");
    heading.dataset.rosterControl = "header";
    heading.setAttribute("aria-expanded",String(expanded));
    const photo = avatar(member.name,member.vendor);
    if (member.state === "working" || hasMemberWarning(member)) {
      const dot = el("i","sw-member-dot");
      dot.dataset.tone = hasMemberWarning(member) ? "warning" : "live";
      photo.append(dot);
    }
    const body = el("span","sw-member-body");
    const top = el("span","sw-member-top");
    const identity = el("span","sw-member-identity");
    const name = el("strong","","@" + member.name);
    name.title = member.name;
    const role = isCoordinator ? roleLabels.coordinator : member.brief || roleLabels[member.role] || member.role;
    const brief = el("span","sw-member-brief",role);
    brief.title = role;
    identity.append(name,brief);
    const meta = el("span","sw-member-meta");
    const model = member.model || "默认模型";
    const chip = el("span","sw-member-model",model.replace(/^claude-/,"").replace(/^gemini-/,"").replace(/^gpt-/,"GPT-"));
    chip.title = model;
    meta.append(chip);
    if (member.lastPostSeq || post) meta.append(el("span","sw-member-seq","· #" + (member.lastPostSeq || post?.seq)));
    if (member.state === "working" && member.activeStartedMs > 0) {
      const timer = el("span","sw-mem-time wx-live-dur",elapsed(Date.now() - member.activeStartedMs));
      timer.dataset.liveStartMs = String(member.activeStartedMs);
      meta.append(timer);
    }
    top.append(identity,meta);
    const summary = el("span","sw-member-summary",
      summaryText(post?.text || member.lastError || member.quotaError || member.brief || "") ||
        (member.state === "killed" ? "已退场" : member.state === "working" ? "正在执行" : "待命中"));
    summary.title = summary.textContent || "";
    body.append(top,summary);
    heading.append(photo,body);
    heading.onclick = () => {
      this.focusedMember = expanded ? "" : member.name;
      this.renderMembers();
    };
    row.append(heading);
    if (expanded) row.append(this.buildMemberDetail(member,isCoordinator));
    return row;
  }

  private async runMemberAction(
    m: SwarmMember, control: HTMLButtonElement | HTMLSelectElement, args: Record<string, unknown>,
    success: (result: Record<string, unknown>) => string, failure: string,
  ): Promise<boolean> {
    const key = m.roomId + "/" + m.name;
    if (control.disabled || this.memberActionsInFlight.has(key) || m.roomId !== this.host.getRoomId()) return false;
    this.memberActionsInFlight.add(key);
    control.disabled = true;
    try {
      const result = await this.host.callTool("hub_swarm", { ...args, roomId:m.roomId, name:m.name });
      if (result.ok === false) throw new Error(String(result.error || failure));
      if (m.roomId === this.host.getRoomId() && (args.action === "merge" || args.action === "kill")) this.memberDiffs.delete(m.name);
      this.host.showHint(result.queued ? "已交由蜂群主节点处理" : success(result), 2800);
      if (m.roomId === this.host.getRoomId()) await this.host.refreshRoom();
      return true;
    } catch (err) {
      this.host.showHint(failure + " · " + String(err),5000);
      return false;
    } finally {
      this.memberActionsInFlight.delete(key);
      control.disabled = false;
    }
  }

  private buildMemberDetail(m: SwarmMember, isCoordinator: boolean): HTMLElement {
    const detail = el("div","sw-mem-detail");
    const actions = el("div","sw-mem-management-actions");
    if (m.state !== "killed") {
      const mention = button("@" + m.name + " 点名", "sw-control");
      mention.dataset.rosterControl = "mention";
      mention.onclick = () => this.mention(m.name);
      actions.append(mention);
      if (!isCoordinator && m.state !== "working") {
        const models = [...new Set([m.model, ...(VENDOR_MODELS[m.vendor] || [])].filter(Boolean))];
        if (models.length) {
          const field = el("label", "sw-model-field");
          const select = el("select", "sw-model-select");
          select.dataset.rosterControl = "model";
          const optgroup = el("optgroup");
          optgroup.label = "可用模型";
          for (const modelId of models) {
            const option = el("option","",modelId);
            option.value = modelId;
            option.selected = modelId === m.model;
            optgroup.append(option);
          }
          select.append(optgroup);
          select.onchange = async () => {
            if (select.value === m.model) return;
            const chosen = select.value;
            const changed = await this.runMemberAction(m,select,{action:"model",model:chosen,reason:"用户在成员面板切换"},
              () => "已将 " + m.name + " 切换为 " + chosen, "换模失败");
            if (!changed) select.value = m.model;
          };
          field.append(el("span","","模型"),select);
          detail.append(field);
        }
      }
      if (m.workspaceMode === "share" && m.workspaceBranch) {
        const diff = button("差异");
        const output = el("pre","sw-diff-output hidden");
        const previous = this.memberDiffs.get(m.name);
        if (previous) {
          output.textContent = previous;
          output.classList.remove("hidden");
        }
        diff.dataset.rosterControl = "diff";
        diff.onclick = async () => {
          diff.disabled = true;
          try {
            const result = await this.host.callTool("hub_swarm", { action:"merge", roomId:m.roomId, name:m.name, mergeMode:"diff" });
            if (result.ok === false) throw new Error(String(result.error || "读取差异失败"));
            if (this.host.getRoomId() !== m.roomId) return;
            this.memberDiffs.set(m.name, String(result.diffStat || "暂无工作区差异。"));
            this.renderMembers();
          } catch (err) {
            this.host.showHint("读取差异失败 · " + String(err),4200);
          } finally {
            diff.disabled = false;
          }
        };
        const merge = button("合入");
        merge.dataset.rosterControl = "merge";
        merge.onclick = () => void this.runMemberAction(m,merge,{action:"merge",mergeMode:"merge"},
          r => "合入完成（" + String(r.mergedCommits ?? 0) + " 个提交）","合入拦截");
        actions.append(diff,merge);
        detail.append(output);
      }
      if (!isCoordinator && m.state === "working") {
        const stop = button("中断");
        stop.dataset.rosterControl = "stop";
        stop.onclick = () => void this.runMemberAction(m,stop,{action:"interrupt"},
          r => r.interrupted ? "已中断 " + m.name : "当前没有运行中的任务","中断失败");
        actions.append(stop);
      }
      if (hasMemberWarning(m) && m.state !== "working") {
        const clearWarn = button("清除告警");
        clearWarn.dataset.rosterControl = "clear-warning";
        clearWarn.onclick = () => {
          m.quotaError = "";
          m.lastError = "";
          void this.runMemberAction(m, clearWarn, { action: "clear_warning" }, () => "已清除 " + m.name + " 的历史告警", "清除告警失败");
        };
        actions.append(clearWarn);
      }
      if (!isCoordinator) {
        const kill = button("退场","sw-control sw-danger");
        kill.dataset.rosterControl = "kill";
        kill.onclick = () => void this.runMemberAction(m,kill,{action:"kill",force:false},() => "已回收 " + m.name,"退场拦截");
        actions.append(kill);
      }
    }
    if (actions.childElementCount) detail.prepend(actions);
    if (hasMemberWarning(m)) detail.append(el("p","sw-member-warning",m.quotaError || m.lastError || ""));
    const log = el("details","sw-member-log");
    log.open = this.openMemberLogs.has(m.name);
    log.ontoggle = () => {
      if (!log.isConnected) return;
      if (log.open) this.openMemberLogs.add(m.name);
      else this.openMemberLogs.delete(m.name);
    };
    const head = el("summary","sw-kicker","详情流");
    head.dataset.rosterControl = "log";
    log.append(head);
    const items = (this.state?.liveItems || []).filter(item => item.memberName === m.name);
    const posts = this.posts.filter(p => p.author === m.name || p.mentions.includes(m.name)).slice(-8);
    for (const item of items) log.append(el("p","sw-live-line",String(item.title || "实时") + " · " + String(item.text || "").slice(-300)));
    for (const post of posts) log.append(el("p","", "#" + post.seq + " @" + post.author + " · " + summaryText(post.text).slice(0,220)));
    if (!items.length && !posts.length) log.append(el("p","sw-empty","暂无交互记录。"));
    detail.append(log);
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
              <option value="worker">执行成员</option>
              <option value="verifier">独立验收（只读）</option>
              <option value="narrator">总览叙事员</option>
              <option value="monitor">巡检员</option>
            </select>
            <svg class="select-caret" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"></polyline></svg>
          </div>
        </label>
        <label class="sw-field">
          <span class="sw-field-lbl">工作区隔离</span>
          <div class="select-wrap">
            <select id="swAddWs" class="thread-select">
              <option value="inherit">共享主目录</option>
              <option value="share">独立 Git 工作树</option>
            </select>
            <svg class="select-caret" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"></polyline></svg>
          </div>
        </label>
        <label class="sw-field">
          <span class="sw-field-lbl">模型选择</span>
          <div class="select-wrap">
            <select id="swAddModel" class="thread-select"></select>
            <svg class="select-caret" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"></polyline></svg>
          </div>
        </label>
        <label class="sw-field">
          <span class="sw-field-lbl">思考深度</span>
          <div class="select-wrap">
            <select id="swAddEffort" class="thread-select"></select>
            <svg class="select-caret" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"></polyline></svg>
          </div>
        </label>
        <label class="sw-field">
          <span class="sw-field-lbl">子频道（可选）</span>
          <input id="swAddChannel" class="input-sm" type="text" placeholder="留空为 main" />
        </label>
      </div>
      <label class="sw-field">
        <span class="sw-field-lbl">公开任务简报</span>
        <textarea id="swAddBrief" class="sw-add-brief" rows="3" placeholder="写明负责文件、禁改边界与验收标准..."></textarea>
      </label>
      <div class="sw-add-foot">
        <span class="settings-desc">首次添加成员时，按设置自动挂载叙事员和巡检员</span>
        <button id="swAddSubmitBtn" class="icon-btn compact-btn primary" type="button">加入并启动</button>
      </div>
    `;
    const nameInput = box.querySelector("#swAddName") as HTMLInputElement;
    const vendorSel = box.querySelector("#swAddVendor") as HTMLSelectElement;
    const roleSel = box.querySelector("#swAddRole") as HTMLSelectElement;
    const wsSel = box.querySelector("#swAddWs") as HTMLSelectElement;
    const modelSel = box.querySelector("#swAddModel") as HTMLSelectElement;
    const effortSel = box.querySelector("#swAddEffort") as HTMLSelectElement;
    const chInput = box.querySelector("#swAddChannel") as HTMLInputElement;
    const briefInput = box.querySelector("#swAddBrief") as HTMLTextAreaElement;

    const populateAddModels = (v: string, desired: string) => {
      const list = VENDOR_MODELS[v] || VENDOR_MODELS.codex;
      modelSel.innerHTML = "";
      const defOpt = document.createElement("option");
      defOpt.value = "";
      defOpt.textContent = v === "antigravity" ? "默认 (gemini-4-neon-high)" : `跟随默认 (${list[0] || ""})`;
      modelSel.appendChild(defOpt);
      for (const mid of list) {
        const opt = document.createElement("option");
        opt.value = mid;
        opt.textContent = mid;
        modelSel.appendChild(opt);
      }
      if (desired && !list.includes(desired)) {
        const ex = document.createElement("option");
        ex.value = desired;
        ex.textContent = desired;
        modelSel.appendChild(ex);
      }
      modelSel.value = desired;
    };
    const populateAddEfforts = (v: string, desired: string) => {
      const effs: Array<[string, string]> =
        v === "codex"
          ? [
              ["", "思考：跟随默认"],
              ["low", "low · 轻量"],
              ["medium", "medium · 均衡"],
              ["high", "high · 深度"],
              ["xhigh", "xhigh · 超高"],
              ["max", "max · 极限"],
              ["ultra", "ultra · Ultra"],
              ["persistent", "persistent · 持久"],
            ]
          : [
              ["", "思考：跟随默认"],
              ["low", "low · 轻量"],
              ["medium", "medium · 均衡"],
              ["high", "high · 深度"],
              ["xhigh", "xhigh · 超高"],
              ["max", "max · 极限"],
            ];
      effortSel.innerHTML = "";
      for (const [val, lbl] of effs) {
        const opt = document.createElement("option");
        opt.value = val;
        opt.textContent = lbl;
        effortSel.appendChild(opt);
      }
      effortSel.value = effs.some(([x]) => x === desired) ? desired : "";
    };

    const bpImpl = this.state?.blueprint?.effective?.implementer;
    const defVendor = bpImpl?.vendor || this.host.getDefaultVendor?.();
    const initialVendor =
      this.addDraft.vendor ||
      (defVendor && ["codex", "claude", "antigravity"].includes(defVendor) ? defVendor : "codex");
    nameInput.value = this.addDraft.name;
    vendorSel.value = initialVendor;
    roleSel.value = this.addDraft.role || "worker";
    wsSel.value = this.addDraft.workspace || bpImpl?.workspace || "share";
    populateAddModels(initialVendor, this.addDraft.model || (bpImpl?.model && initialVendor === bpImpl.vendor ? bpImpl.model : ""));
    populateAddEfforts(initialVendor, this.addDraft.effort || (bpImpl?.effort && initialVendor === bpImpl.vendor ? bpImpl.effort : ""));
    chInput.value = this.addDraft.channel;
    briefInput.value = this.addDraft.brief;

    const syncDraft = () => {
      this.addDraft = {
        name: nameInput.value,
        vendor: vendorSel.value,
        role: roleSel.value,
        workspace: wsSel.value,
        model: modelSel.value,
        effort: effortSel.value,
        channel: chInput.value,
        brief: briefInput.value,
      };
    };
    nameInput.oninput = syncDraft;
    vendorSel.onchange = () => {
      populateAddModels(vendorSel.value, vendorSel.value === "antigravity" ? "gemini-4-neon-high" : "");
      populateAddEfforts(vendorSel.value, "");
      syncDraft();
    };
    roleSel.onchange = syncDraft;
    wsSel.onchange = syncDraft;
    modelSel.onchange = syncDraft;
    effortSel.onchange = syncDraft;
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
        populateAddModels(vendorSel.value, vendorSel.value === "antigravity" ? "gemini-4-neon-high" : "");
        populateAddEfforts(vendorSel.value, "");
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
      const model = (box.querySelector("#swAddModel") as HTMLSelectElement).value.trim();
      const effort = (box.querySelector("#swAddEffort") as HTMLSelectElement).value.trim();
      const chRaw = (box.querySelector("#swAddChannel") as HTMLInputElement).value.trim();
      const brief = (box.querySelector("#swAddBrief") as HTMLTextAreaElement).value.trim();
      if (!name) {
        this.host.showHint("请输入小写英文成员名（如 codex-map）", 3000);
        return;
      }
      if (!brief && role !== "narrator" && role !== "monitor") {
        this.host.showHint("请输入该成员的任务简报", 3000);
        return;
      }
      submitBtn.disabled = true;
      const roomId = this.host.getRoomId();
      try {
        const res = await this.host.callTool("hub_swarm", {
          action: "add",
          roomId,
          name,
          vendor,
          role,
          workspace,
          ...(vendor === "antigravity" ? { model: model || "gemini-4-neon-high" } : model ? { model } : {}),
          ...(effort ? { effort } : {}),
          ...(chRaw ? { channels: [chRaw] } : {}),
          brief,
        });
        if (res.ok === false) throw new Error(String(res.error || "添加成员失败"));
        if (roomId !== this.host.getRoomId()) return;
        const helpers = Array.isArray(res.autoAttachedHelpers) && res.autoAttachedHelpers.length
          ? `（已自动挂载 ${res.autoAttachedHelpers.join(" + ")}）`
          : "";
        this.toggleDrawer(false);
        this.drawerSlot.replaceChildren();
        this.drawerToggle.focus({ preventScroll: true });
        this.addDraft = { name: "", vendor: "", role: "worker", workspace: "inherit", model: "", effort: "", channel: "", brief: "" };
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
}
