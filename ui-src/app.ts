import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";
import { version as pluginVersion } from "../plugin.json";
import { PERSONA_ASSETS, TRIO_BG_IMAGE, TRIO_BG_LANDSCAPE_IMAGE, type PersonaKey } from "./personas";
import { SwarmUiController, type SwarmBlueprint, type SwarmBlueprintBundle, type SwarmMember, type SwarmTab } from "./swarm-ui";
import { GitDiffPanelController } from "./git-panel";
import { setupModels, profileOptions } from "./model-center";
import { setupRoomHistory } from "./room-history";
import { setupTerminal } from "./terminal";
import { countOptions, DEFAULT_SWARM_SEATS, MAX_SWARM_SEATS, seatLimit } from "./swarm-capacity";
import { earliestStart, elapsed as swarmElapsed, hasMemberWarning, swarmWorking } from "./swarm-view-data";

type Mode = "collab" | "bridge" | "claude" | "rollout";
type LayoutMode = "auto" | "portrait" | "landscape";
type ShellLayout = "portrait" | "landscape" | "short";
type ShellTier = "m" | "l" | "xl";
type SenderKind = "panel" | "antigravity" | "claude" | "codex" | "dot" | "gemini" | "desktop" | "cli" | "exec";
type BadgeTone = "ready" | "running" | "warn" | "offline";

interface TurnUsage {
  provider?: string;
  totalTokens: number;
  inputTokens?: number;
  uncachedInputTokens?: number;
  cachedInputTokens?: number;
  outputTokens?: number;
  cacheHitPct?: number;
  tokPerSec: number;
  model?: string;
  effort?: string;
  estimated?: boolean;
  running?: boolean;
  turnId?: string;
  startedAtMs?: number;
  durationMs?: number;
}

interface ModelStatItem {
  model: string;
  displayName: string;
  provider: "codex" | "claude" | string;
  totalTokens: number;
  uncachedInputTokens: number;
  cachedInputTokens: number;
  outputTokens: number;
  cacheHitPct: number;
  avgTokPerSec: number;
  sharePct: number;
}

interface AgQuotaBucket {
  label?: string;
  fiveHourRemainingPct?: number;
  fiveHourResetsAt?: number;
  weeklyRemainingPct?: number;
  weeklyResetsAt?: number;
}

interface TelemetrySummary {
  roomId?: string;
  threadId?: string;
  asOfMs?: number;
  currentTokPerSecLive?: boolean;
  incomplete?: boolean;
  warnings?: string[];
  session: {
    totalTokens: number;
    unclassifiedTokens?: number;
    inputTokens: number;
    uncachedInputTokens: number;
    cachedInputTokens: number;
    outputTokens: number;
    cacheHitPct: number;
    contextTokens: number;
    contextWindow: number;
    contextUsedPct: number;
    contextProvider?: string;
  };
  currentTokPerSec: number;
  todayTokens: number;
  monthTokens: number;
  quota?: {
    usedPct: number;
    remainingPct: number;
    windowMinutes: number;
    resetsAt: number;
    secondaryUsedPct?: number | null;
    secondaryRemainingPct?: number | null;
    secondaryWindowMinutes?: number;
    secondaryResetsAt?: number;
    planType?: string;
    creditsBalance?: number | null;
    planExpiresAt?: number | null;
  } | null;
  agQuota?: {
    gemini?: AgQuotaBucket | null;
    thirdParty?: AgQuotaBucket | null;
    updatedAtMs?: number;
  } | null;
  claudeQuota?: {
    source?: string;
    planType?: string;
    status?: string;
    rateLimitType?: string;
    usedPct?: number;
    remainingPct?: number;
    resetsAt?: number;
    fiveHourUsedPct?: number;
    fiveHourRemainingPct?: number;
    fiveHourResetsAt?: number;
    sevenDayUsedPct?: number;
    sevenDayRemainingPct?: number;
    sevenDayResetsAt?: number;
    updatedAtMs?: number;
  } | null;
  byModelSession: ModelStatItem[];
  byModelMonth: ModelStatItem[];
  liveTurn?: TurnUsage | null;
  agLiveTurn?: TurnUsage | null;
  contextBreakdown?: {
    activeProvider?: string;
    byProvider?: Record<
      string,
      {
        provider: string;
        model: string;
        sessionId: string;
        contextTokens: number;
        contextWindow: number;
        usedPct: number;
        freeTokens: number;
        freePct: number;
        compacted?: boolean;
        cache?: {
          hitPct: number;
          cacheRead: number;
          cacheWrite: number;
          uncachedInput: number;
          lastOutput: number;
        };
        categories: Array<{
          key: string;
          label: string;
          tokens: number;
          pctOfWindow: number;
          pctOfUsed: number;
          count: number;
        }>;
        topItems?: Array<{
          category: string;
          label: string;
          tokens: number;
          pctOfWindow: number;
        }>;
      }
    >;
  } | null;
  sessionStats?: {
    activeProvider?: string;
    byProvider?: Record<
      string,
      {
        provider: string;
        turns: number;
        steps: number;
        samples: number;
        modelTimeSec: number;
        toolTimeSec: number;
        avgTtftSec: number;
        sessionTps: number;
        latestTps: number;
        textOutputTokens: number;
        thinkingOutputTokens: number;
      }
    >;
  } | null;
}

interface FeedItem {
  key: string;
  seq?: number;
  kind: "user" | "assistant" | "reasoning" | "tool" | "approval_gate" | "relay_notice" | "error";
  sender: SenderKind;
  senderName: string;
  title: string;
  meta: string;
  taskId?: string;
  turnId?: string;
  tsMs: number;
  text: string;
  running?: boolean;
  fromHub?: boolean;
  turnUsage?: TurnUsage;
  optimistic?: boolean;
  optimisticRaw?: string;
  radarCwd?: string;
  radar?: Array<{
    path: string;
    ageSec: number;
    sizeBytes: number;
    isLog?: boolean;
  }>;
  dotSteps?: Array<{
    seq: number;
    tsMs: number;
    text: string;
  }>;
  localImages?: Array<{
    name: string;
    dataUrl: string;
    width?: number;
    height?: number;
    sizeBytes?: number;
  }>;
}

interface ThreadSummary {
  id: string;
  name?: string;
  preview?: string;
  cwd?: string;
  model?: string;
  originator?: string | null;
  source?: unknown;
  status?: { type?: string };
  createdAt?: number;
  updatedAt?: number;
}

interface RoomSummary {
  id: string;
  rewindAtMs?: number;
  swarmMaxWorkers?: number;
  name: string;
  commander?: "antigravity" | "claude" | "codex" | "";
  defaultTarget?: string;
  pipelineMode?: string;
  cwd?: string;
  codexThreadId?: string;
  tabOpen?: boolean;
  swarmEnabled?: boolean;
  agEngine?: "ide_chat" | "agy_cli" | string;
  agExecutor?: "codex" | "claude" | "auto" | string;
  agIdeConversationId?: string;
  agModel?: string;
  agEffort?: string;
  codexModel?: string;
  codexEffort?: string;
  codexServiceTier?: string;
  codexEngine?: "app_server" | "cli" | string;
  codexCliSessionId?: string;
  claudeEngine?: "desktop" | "cli" | string;
  claudePermMode?: "readonly_plan" | "full_access" | string;
  claudeCliSessionId?: string;
  claudeModel?: string;
  claudeEffort?: string;
  viewMode?: Mode | string;
  updatedAtMs?: number;
}

interface RoomLiveStatus {
  latestSeq: number;
  running: boolean;
  pending: boolean;
  pendingApproval: boolean;
  pendingIdeWake?: boolean;
  runningAgents: string[];
  activeStartedAtMs?: number | null;
}

interface RoomPaneCache {
  roomId: string;
  roomMeta: Record<string, unknown>;
  codexThreadId: string;
  bindingGeneration: number;
  historyLoadedThreadId: string;
  collabItems: FeedItem[];
  collabItemIndex: Map<string, number>;
  collabLastSeq: number;
  ideItems: FeedItem[];
  bridgeItems: FeedItem[];
  bridgeItemIndex: Map<string, number>;
  liveCodexItems: FeedItem[];
  liveCodexIndex: Map<string, number>;
  liveAgItems: FeedItem[];
  liveClaudeItems: FeedItem[];
  liveDotItems: FeedItem[];
  liveGeminiItems: FeedItem[];
  taskTokenMap: Record<string, TurnUsage>;
  turnUsageByTurnId: Map<string, TurnUsage>;
  codexTurnModels: Record<string, { model?: string; effort?: string }>;
  threadMeta: Record<string, unknown>;
  lastDigest: string;
  autoScroll: boolean;
}

interface PendingApproval {
  requestId: number | string;
  connGen?: number;
  method: string;
  roomId?: string;
  threadId?: string | null;
  turnId?: string | null;
  params?: Record<string, unknown>;
}

interface ModelInfo {
  id: string;
  displayName: string;
  description?: string;
  isDefault?: boolean;
  defaultEffort?: string;
  efforts?: string[];
}

interface AgHealth {
  ready: boolean;
  connected: boolean;
  running: boolean;
  activeTaskId?: string | null;
  activeStartedAtMs?: number | null;
  engine?: "ide_chat" | "agy_cli" | string;
  ideConversationId?: string;
  ideTitle?: string;
  model: string;
  effort?: string;
  conversationId?: string;
  permMode?: "readonly_commander" | "full_access" | string;
  orchestrateMode?: "auto_orchestrate" | "confirm_before_dispatch" | string;
  canCreateIdeConversation?: boolean;
}

interface IdeConversationSummary {
  conversationId: string;
  title: string;
  runState?: string;
  running?: boolean;
  updatedAtMs?: number;
  source?: string;
}

interface PendingIdeWake {
  id: string;
  roomId: string;
  roomName: string;
  targetIdeConversationId: string;
  sourceAgent: string;
  targetAgent: string;
  reason: string;
  taskId?: string;
  prompt: string;
  createdAtMs: number;
}

interface AgSessionSummary {
  conversationId: string;
  roomId?: string;
  title?: string;
  model?: string;
  cwd?: string;
  updatedAtMs?: number;
}

interface ClaudeGuardStatus {
  mode?: string;
  isolated?: boolean;
  ready?: boolean;
  proxy?: string;
  exitIp?: string;
  wfpLocked?: boolean;
  reason?: string;
}

interface ClaudeHealth {
  online: boolean;
  windowState: "visible" | "tray" | "offline" | string;
  title: string;
  standingBy: boolean;
  pid: number;
  activeModel?: string;
  activeEffort?: string;
  engine?: "desktop" | "cli" | string;
  permMode?: "readonly_plan" | "full_access" | string;
  running?: boolean;
  activeTaskId?: string | null;
  activeStartedAtMs?: number | null;
  binaryInstalled?: boolean;
  sessionId?: string;
  guard?: ClaudeGuardStatus | null;
}

interface CodexHealth {
  ready: boolean;
  connected: boolean;
  activeTurns: number;
}

interface DotHealth {
  enabled: boolean;
  configured: boolean;
  online: boolean;
  localOnline: boolean;
  publicOnline: boolean;
  publicChecked: boolean;
  publicError: string;
  tunnelStatus: string;
  subscribed: boolean;
  ready: boolean;
  running: boolean;
  activeTaskId: string | null;
  activeStartedAtMs: number | null;
  bridgeUrl: string;
  publicUrl: string;
  channel: string;
  subscriptionsCount: number;
  expiresAt: string;
  expiresInSec: number;
  expiringSoon: boolean;
  autoRenewEnabled: boolean;
  autoWakeCommander: boolean;
  autostartEnabled: boolean;
  lastError: string;
  subscriptionPrompt: string;
  gatewayScriptExists: boolean;
}

interface GeminiModelOption {
  id: string;
  label: string;
  desc?: string;
  selected?: boolean;
}

interface GeminiWebHealth {
  enabled: boolean;
  configured: boolean;
  browserRunning: boolean;
  headlessMode?: boolean;
  runningHeadless?: boolean;
  tabOpen: boolean;
  loggedIn: boolean;
  ready: boolean;
  running: boolean;
  activeTaskId: string | null;
  activeStartedAtMs: number | null;
  cdpPort: number;
  profileDir: string;
  browserAvailable: boolean;
  tabUrl: string;
  tabTitle: string;
  lastError: string;
  model?: string;
  thinkingLevel?: string;
  activeModel?: string;
  activeThinkingLevel?: string;
  availableModels?: GeminiModelOption[];
  availableThinkingLevels?: GeminiModelOption[];
  workspacePermission?: "chat_only" | "read_only" | "read_write";
}

interface RemoteMcpClientInfo {
  clientId: string;
  clientName: string;
  createdAtMs: number;
  lastUsedAtMs: number;
  activeTokens: number;
}

interface RemoteApprovalItem {
  approvalId: string;
  roomId: string;
  clientId: string;
  clientName: string;
  toolName: string;
  summary: string;
  status: string;
  createdAtMs: number;
}

interface RemoteMcpHealth {
  enabled: boolean;
  ready: boolean;
  localOnline: boolean;
  localError: string;
  publicOnline: boolean;
  publicError: string;
  publicUrl: string;
  mcpEndpoint: string;
  port: number;
  permissionLevel: "collab_only" | "collab_readonly" | "collab_workspace" | "full_computer_use";
  strictApprovals: boolean;
  emergencyStop: boolean;
  deskuseExePath: string;
  deskuseAvailable: boolean;
  pairing: {
    code: string;
    expiresInSec: number;
    failedAttempts: number;
    lockedSec: number;
  };
  clients: RemoteMcpClientInfo[];
  clientsCount: number;
}

const DEFAULT_AG_MODEL = "gemini-4-neon-high";

const FALLBACK_AG_MODELS: ModelInfo[] = [
  { id: "gemini-4-neon-high", displayName: "Gemini 4 Neon (High)", isDefault: true, efforts: ["low", "medium", "high", "xhigh", "max"] },
  { id: "gemini-4-neon-xhigh", displayName: "Gemini 4 Neon (XHigh)", efforts: ["low", "medium", "high", "xhigh", "max"] },
  { id: "gemini-4-neon-medium", displayName: "Gemini 4 Neon (Medium)", efforts: ["low", "medium", "high", "xhigh", "max"] },
  { id: "gemini-4-neon-low", displayName: "Gemini 4 Neon (Low)", efforts: ["low", "medium", "high", "xhigh", "max"] },
  { id: "gemini-4-carbon-high", displayName: "Gemini 4 Carbon (High)", efforts: ["low", "medium", "high", "xhigh", "max"] },
  { id: "gemini-4-carbon-medium", displayName: "Gemini 4 Carbon (Medium)", efforts: ["low", "medium", "high", "xhigh", "max"] },
  { id: "gemini-4-carbon-low", displayName: "Gemini 4 Carbon (Low)", efforts: ["low", "medium", "high", "xhigh", "max"] },
  { id: "gemini-4-hydrogen-xhigh", displayName: "Gemini 4 Hydrogen (XHigh)", efforts: ["low", "medium", "high", "xhigh", "max"] },
  { id: "gemini-4-hydrogen-high", displayName: "Gemini 4 Hydrogen (High)", efforts: ["low", "medium", "high", "xhigh", "max"] },
  { id: "gemini-4-hydrogen-medium", displayName: "Gemini 4 Hydrogen (Medium)", efforts: ["low", "medium", "high", "xhigh", "max"] },
  { id: "gemini-4-hydrogen-low", displayName: "Gemini 4 Hydrogen (Low)", efforts: ["low", "medium", "high", "xhigh", "max"] },
  { id: "gemini-pro-orchestrator-neon", displayName: "Orchestrator (Neon)", efforts: ["low", "medium", "high", "xhigh", "max"] },
  { id: "gemini-pro-orchestrator", displayName: "Orchestrator (Carbon)", efforts: ["low", "medium", "high", "xhigh", "max"] },
  { id: "gemini-pro-orchestrator-argon", displayName: "Orchestrator (Argon)", efforts: ["low", "medium", "high", "xhigh", "max"] },
  { id: "claude-opus-5-5-high", displayName: "Claude Opus 5.5 (High)", efforts: ["low", "medium", "high", "xhigh", "max"] },
  { id: "claude-opus-5-5-medium", displayName: "Claude Opus 5.5 (Medium)", efforts: ["low", "medium", "high", "xhigh", "max"] },
  { id: "claude-opus-5-5-low", displayName: "Claude Opus 5.5 (Low)", efforts: ["low", "medium", "high", "xhigh", "max"] },
  { id: "claude-sonnet-5-5-high", displayName: "Claude Sonnet 5.5 (High)", efforts: ["low", "medium", "high", "xhigh", "max"] },
  { id: "claude-sonnet-5-5-medium", displayName: "Claude Sonnet 5.5 (Medium)", efforts: ["low", "medium", "high", "xhigh", "max"] },
  { id: "claude-sonnet-5-5-low", displayName: "Claude Sonnet 5.5 (Low)", efforts: ["low", "medium", "high", "xhigh", "max"] },
];

function claudeStandbyPrompt(roomId: string): string {
  const roomArg = JSON.stringify(roomId || "default");
  return (
    `请进入协同待命模式：循环调用 collab-hub 的 claude_wait_for_task(roomId=${roomArg}) 等待新任务；` +
    "收到任务后按任务权限使用协同工具，调用 claude_report_progress 汇报关键进度，" +
    "完成后调用 claude_submit_plan 提交方案或实施结果，随后使用同一 roomId 继续待命。"
  );
}

const FALLBACK_MODELS: ModelInfo[] = [
  { id: "gpt-6.3-astra", displayName: "GPT-6.3-Astra", isDefault: true, efforts: ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"] },
  { id: "gpt-6.2-astra", displayName: "GPT-6.2-Astra", efforts: ["low", "medium", "high", "xhigh", "max", "ultra"] },
  { id: "gpt-6.2-sol", displayName: "GPT-6.2-Sol", efforts: ["low", "medium", "high", "xhigh", "max", "ultra"] },
  { id: "gpt-6-luna", displayName: "GPT-6-Luna", efforts: ["low", "medium", "high", "xhigh", "max"] },
];

const EFFORT_LABELS: Record<string, string> = {
  low: "low · 轻量",
  medium: "medium · 均衡",
  high: "high · 深度",
  xhigh: "xhigh · 超高",
  max: "max · 极限",
  ultra: "ultra · Ultra",
  persistent: "persistent · 持久",
  minimal: "minimal · 极简",
  none: "none · 关闭",
};

const app = new App({ name: "多端协同台", version: pluginVersion }, {});

const els = {
  appShell: document.querySelector(".app-shell") as HTMLElement,
  bootSplash: document.getElementById("bootSplash") as HTMLElement,
  bootSplashStatus: document.getElementById("bootSplashStatus") as HTMLElement,
  shellRailToggle: document.getElementById("shellRailToggle") as HTMLButtonElement,
  shellDock: document.getElementById("shellDock") as HTMLElement,
  shellDockCompact: document.getElementById("shellDockCompact") as HTMLElement,
  shellDockContent: document.getElementById("shellDockContent") as HTMLElement,
  shellDockToggle: document.getElementById("shellDockToggle") as HTMLButtonElement,
  shellDockExpandBtn: document.getElementById("shellDockExpandBtn") as HTMLButtonElement,
  shellDockClose: document.getElementById("shellDockClose") as HTMLButtonElement,
  shellDockMiniAgents: document.getElementById("shellDockMiniAgents") as HTMLElement,
  shellDockPortraits: document.getElementById("shellDockPortraits") as HTMLElement,
  shellDockMetrics: document.getElementById("shellDockMetrics") as HTMLElement,
  feedStage: document.getElementById("feedStage") as HTMLElement,
  swarmWorkspace: document.getElementById("swarmWorkspace") as HTMLElement,
  swarmWideToggle: document.getElementById("swarmWideToggle") as HTMLButtonElement,
  layoutModeStatus: document.getElementById("layoutModeStatus") as HTMLElement,
  quickViewSelect: document.getElementById("quickViewSelect") as HTMLSelectElement,
  tabStrip: document.getElementById("tabStrip") as HTMLElement,
  tabList: document.getElementById("tabList") as HTMLElement,
  tabScrollLeftBtn: document.getElementById("tabScrollLeftBtn") as HTMLButtonElement,
  tabScrollRightBtn: document.getElementById("tabScrollRightBtn") as HTMLButtonElement,
  tabAddBtn: document.getElementById("tabAddBtn") as HTMLButtonElement,
  tabAddPopover: document.getElementById("tabAddPopover") as HTMLElement,
  splitToggleBtn: document.getElementById("splitToggleBtn") as HTMLButtonElement,
  splitToggleLabel: document.getElementById("splitToggleLabel") as HTMLElement,
  agTopBadge: document.getElementById("agTopBadge") as HTMLButtonElement,
  agTopAvatar: document.getElementById("agTopAvatar") as HTMLImageElement,
  agTopText: document.getElementById("agTopText") as HTMLElement,
  agTimerLabel: document.getElementById("agTimerLabel") as HTMLElement,
  claudeTopBadge: document.getElementById("claudeTopBadge") as HTMLButtonElement,
  claudeTopAvatar: document.getElementById("claudeTopAvatar") as HTMLImageElement,
  claudeTopText: document.getElementById("claudeTopText") as HTMLElement,
  claudeTimerLabel: document.getElementById("claudeTimerLabel") as HTMLElement,
  codexTopBadge: document.getElementById("codexTopBadge") as HTMLButtonElement,
  codexTopAvatar: document.getElementById("codexTopAvatar") as HTMLImageElement,
  codexTopText: document.getElementById("codexTopText") as HTMLElement,
  timerLabel: document.getElementById("timerLabel") as HTMLElement,
  dotTopBadge: document.getElementById("dotTopBadge") as HTMLButtonElement,
  dotTopText: document.getElementById("dotTopText") as HTMLElement,
  dotTimerLabel: document.getElementById("dotTimerLabel") as HTMLElement,
  geminiTopBadge: document.getElementById("geminiTopBadge") as HTMLButtonElement,
  geminiTopText: document.getElementById("geminiTopText") as HTMLElement,
  geminiTimerLabel: document.getElementById("geminiTimerLabel") as HTMLElement,
  shellDockDotRow: document.getElementById("shellDockDotRow") as HTMLButtonElement,
  shellDockDotSub: document.getElementById("shellDockDotSub") as HTMLElement,
  shellDockDotPill: document.getElementById("shellDockDotPill") as HTMLElement,
  shellDockGeminiRow: document.getElementById("shellDockGeminiRow") as HTMLButtonElement,
  shellDockGeminiSub: document.getElementById("shellDockGeminiSub") as HTMLElement,
  shellDockGeminiPill: document.getElementById("shellDockGeminiPill") as HTMLElement,
  liveBar: document.getElementById("liveBar") as HTMLElement,
  headerRefreshBtn: document.getElementById("headerRefreshBtn") as HTMLButtonElement,
  shareSummaryBtn: document.getElementById("shareSummaryBtn") as HTMLButtonElement,
  openSettingsBtn: document.getElementById("openSettingsBtn") as HTMLButtonElement,
  approvalsArea: document.getElementById("approvalsArea") as HTMLElement,
  personaWatermark: document.getElementById("personaWatermark") as HTMLElement,
  personaWatermarkImg: document.getElementById("personaWatermarkImg") as HTMLImageElement,
  feed: document.getElementById("feed") as HTMLElement,
  splitGrid: document.getElementById("splitGrid") as HTMLElement,
  scrollBottomBtn: document.getElementById("scrollBottomBtn") as HTMLButtonElement,
  // Telemetry popover (Image 3) & bottom bar (Image 2)
  telemetryPopover: document.getElementById("telemetryPopover") as HTMLElement,
  quotaPopover: document.getElementById("quotaPopover") as HTMLElement,
  contextPopover: document.getElementById("contextPopover") as HTMLElement,
  routeTargetPopover: document.getElementById("routeTargetPopover") as HTMLElement,
  routeTargetList: document.getElementById("routeTargetList") as HTMLElement,
  routeOpenCollabSettingsBtn: document.getElementById("routeOpenCollabSettingsBtn") as HTMLButtonElement,
  ctxPopRing: document.getElementById("ctxPopRing") as HTMLElement,
  ctxProviderTabs: document.getElementById("ctxProviderTabs") as HTMLElement,
  ctxHeroUsed: document.getElementById("ctxHeroUsed") as HTMLElement,
  ctxHeroModel: document.getElementById("ctxHeroModel") as HTMLElement,
  ctxStackedBar: document.getElementById("ctxStackedBar") as HTMLElement,
  ctxHeroPct: document.getElementById("ctxHeroPct") as HTMLElement,
  ctxHeroFree: document.getElementById("ctxHeroFree") as HTMLElement,
  ctxCatList: document.getElementById("ctxCatList") as HTMLElement,
  ctxCacheStrip: document.getElementById("ctxCacheStrip") as HTMLElement,
  ctxTopWrap: document.getElementById("ctxTopWrap") as HTMLElement,
  ctxTopList: document.getElementById("ctxTopList") as HTMLElement,
  speedPopover: document.getElementById("speedPopover") as HTMLElement,
  speedPopSummary: document.getElementById("speedPopSummary") as HTMLElement,
  speedProviderTabs: document.getElementById("speedProviderTabs") as HTMLElement,
  speedModelTime: document.getElementById("speedModelTime") as HTMLElement,
  speedToolTime: document.getElementById("speedToolTime") as HTMLElement,
  speedTtft: document.getElementById("speedTtft") as HTMLElement,
  speedSessionTps: document.getElementById("speedSessionTps") as HTMLElement,
  speedLatestTps: document.getElementById("speedLatestTps") as HTMLElement,
  speedTextThink: document.getElementById("speedTextThink") as HTMLElement,
  editPlanExpiryBtn: document.getElementById("editPlanExpiryBtn") as HTMLButtonElement,
  quotaExpiryEditor: document.getElementById("quotaExpiryEditor") as HTMLElement,
  savePlanExpiryBtn: document.getElementById("savePlanExpiryBtn") as HTMLButtonElement,
  expAgInput: document.getElementById("expAgInput") as HTMLInputElement,
  expClaudeInput: document.getElementById("expClaudeInput") as HTMLInputElement,
  expCodexInput: document.getElementById("expCodexInput") as HTMLInputElement,
  refreshQuotaBtn: document.getElementById("refreshQuotaBtn") as HTMLButtonElement,
  refreshUsageBtn: document.getElementById("refreshUsageBtn") as HTMLButtonElement,
  popQuotaCards: document.getElementById("popQuotaCards") as HTMLElement,
  popTotalExact: document.getElementById("popTotalExact") as HTMLElement,
  popUsageStatus: document.getElementById("popUsageStatus") as HTMLElement,
  popUsageScope: document.getElementById("popUsageScope") as HTMLElement,
  popCacheHit: document.getElementById("popCacheHit") as HTMLElement,
  popUncachedIn: document.getElementById("popUncachedIn") as HTMLElement,
  popCachedIn: document.getElementById("popCachedIn") as HTMLElement,
  popOutput: document.getElementById("popOutput") as HTMLElement,
  popUnclassifiedRow: document.getElementById("popUnclassifiedRow") as HTMLElement,
  popUnclassified: document.getElementById("popUnclassified") as HTMLElement,
  popTodayBig: document.getElementById("popTodayBig") as HTMLElement,
  popMonthBig: document.getElementById("popMonthBig") as HTMLElement,
  modelScopeSessionBtn: document.getElementById("modelScopeSessionBtn") as HTMLButtonElement,
  modelScopeMonthBtn: document.getElementById("modelScopeMonthBtn") as HTMLButtonElement,
  popModelList: document.getElementById("popModelList") as HTMLElement,
  telemetryBar: document.getElementById("telemetryBar") as HTMLElement,
  teleSpeedWrap: document.getElementById("teleSpeedWrap") as HTMLButtonElement,
  teleSpeedVal: document.getElementById("teleSpeedVal") as HTMLElement,
  teleToggleBtn: document.getElementById("teleToggleBtn") as HTMLButtonElement,
  teleTotalVal: document.getElementById("teleTotalVal") as HTMLElement,
  teleCacheVal: document.getElementById("teleCacheVal") as HTMLElement,
  teleCtxWrap: document.getElementById("teleCtxWrap") as HTMLButtonElement,
  teleCtxRing: document.getElementById("teleCtxRing") as HTMLElement,
  teleCtxVal: document.getElementById("teleCtxVal") as HTMLElement,
  teleQuotaWrap: document.getElementById("teleQuotaWrap") as HTMLButtonElement,
  teleQuotaChips: document.getElementById("teleQuotaChips") as HTMLElement,
  composerCard: document.getElementById("composerCard") as HTMLElement,
  composerAttachBar: document.getElementById("composerAttachBar") as HTMLElement,
  imageFileInput: document.getElementById("imageFileInput") as HTMLInputElement,
  attachImageBtn: document.getElementById("attachImageBtn") as HTMLButtonElement,
  promptInput: document.getElementById("promptInput") as HTMLTextAreaElement,
  routeSummaryBtn: document.getElementById("routeSummaryBtn") as HTMLButtonElement,
  footerInfo: document.getElementById("footerInfo") as HTMLElement,
  uiToast: document.getElementById("uiToast") as HTMLElement,
  interruptBtn: document.getElementById("interruptBtn") as HTMLButtonElement,
  sendBtn: document.getElementById("sendBtn") as HTMLButtonElement,
  sendBtnLabel: document.getElementById("sendBtnLabel") as HTMLSpanElement,
  // Settings modal elements
  settingsModal: document.getElementById("settingsModal") as HTMLElement,
  settingsBackdrop: document.getElementById("settingsBackdrop") as HTMLElement,
  closeSettingsBtn: document.getElementById("closeSettingsBtn") as HTMLButtonElement,
  collabChannelField: document.getElementById("collabChannelField") as HTMLElement,
  collabChannelLabel: document.getElementById("collabChannelLabel") as HTMLElement,
  roomSelect: document.getElementById("roomSelect") as HTMLSelectElement,
  toggleNewRoomBtn: document.getElementById("toggleNewRoomBtn") as HTMLButtonElement,
  toggleRenameRoomBtn: document.getElementById("toggleRenameRoomBtn") as HTMLButtonElement,
  clearRoomMsgsBtn: document.getElementById("clearRoomMsgsBtn") as HTMLButtonElement,
  deleteRoomBtn: document.getElementById("deleteRoomBtn") as HTMLButtonElement,
  renameRoomDrawer: document.getElementById("renameRoomDrawer") as HTMLElement,
  renameRoomInput: document.getElementById("renameRoomInput") as HTMLInputElement,
  saveRenameRoomBtn: document.getElementById("saveRenameRoomBtn") as HTMLButtonElement,
  newRoomDrawer: document.getElementById("newRoomDrawer") as HTMLElement,
  newRoomNameInput: document.getElementById("newRoomNameInput") as HTMLInputElement,
  chkNewAgSession: document.getElementById("chkNewAgSession") as HTMLInputElement,
  chkNewCodexThread: document.getElementById("chkNewCodexThread") as HTMLInputElement,
  chkNewClaudeChat: document.getElementById("chkNewClaudeChat") as HTMLInputElement,
  createRoomBtn: document.getElementById("createRoomBtn") as HTMLButtonElement,
  agSessionField: document.getElementById("agSessionField") as HTMLElement,
  agEngineIdeBtn: document.getElementById("agEngineIdeBtn") as HTMLButtonElement,
  agEngineCliBtn: document.getElementById("agEngineCliBtn") as HTMLButtonElement,
  agSessionLabel: document.getElementById("agSessionLabel") as HTMLLabelElement,
  agSessionSelect: document.getElementById("agSessionSelect") as HTMLSelectElement,
  newAgSessionBtn: document.getElementById("newAgSessionBtn") as HTMLButtonElement,
  agIdeHint: document.getElementById("agIdeHint") as HTMLElement,
  claudeSessionField: document.getElementById("claudeSessionField") as HTMLElement,
  claudeEngineDesktopBtn: document.getElementById("claudeEngineDesktopBtn") as HTMLButtonElement,
  claudeEngineCliBtn: document.getElementById("claudeEngineCliBtn") as HTMLButtonElement,
  claudeSessionDot: document.getElementById("claudeSessionDot") as HTMLElement,
  claudeSessionInfo: document.getElementById("claudeSessionInfo") as HTMLElement,
  focusClaudeBtn: document.getElementById("focusClaudeBtn") as HTMLButtonElement,
  newClaudeChatBtn: document.getElementById("newClaudeChatBtn") as HTMLButtonElement,
  claudePermReadonlyBtn: document.getElementById("claudePermReadonlyBtn") as HTMLButtonElement,
  claudePermFullBtn: document.getElementById("claudePermFullBtn") as HTMLButtonElement,
  claudePermHint: document.getElementById("claudePermHint") as HTMLElement,
  codexSessionField: document.getElementById("codexSessionField") as HTMLElement,
  codexEngineAppBtn: document.getElementById("codexEngineAppBtn") as HTMLButtonElement,
  codexEngineCliBtn: document.getElementById("codexEngineCliBtn") as HTMLButtonElement,
  codexAppSessionWrap: document.getElementById("codexAppSessionWrap") as HTMLElement,
  codexCliSessionWrap: document.getElementById("codexCliSessionWrap") as HTMLElement,
  codexCliDot: document.getElementById("codexCliDot") as HTMLElement,
  codexCliInfo: document.getElementById("codexCliInfo") as HTMLElement,
  resetCodexCliBtn: document.getElementById("resetCodexCliBtn") as HTMLButtonElement,
  codexEngineHint: document.getElementById("codexEngineHint") as HTMLElement,
  threadSelect: document.getElementById("threadSelect") as HTMLSelectElement,
  toggleNewBtn: document.getElementById("toggleNewBtn") as HTMLButtonElement,
  newThreadDrawer: document.getElementById("newThreadDrawer") as HTMLElement,
  newApprovalSelect: document.getElementById("newApprovalSelect") as HTMLSelectElement,
  newSandboxSelect: document.getElementById("newSandboxSelect") as HTMLSelectElement,
  createThreadBtn: document.getElementById("createThreadBtn") as HTMLButtonElement,
  codexPermField: document.getElementById("codexPermField") as HTMLElement,
  liveApprovalSelect: document.getElementById("liveApprovalSelect") as HTMLSelectElement,
  liveSandboxSelect: document.getElementById("liveSandboxSelect") as HTMLSelectElement,
  cwdInput: document.getElementById("cwdInput") as HTMLInputElement,
  saveCwdBtn: document.getElementById("saveCwdBtn") as HTMLButtonElement,
  cwdSavedHint: document.getElementById("cwdSavedHint") as HTMLElement,
  autoFollowRow: document.getElementById("autoFollowRow") as HTMLElement,
  autoFollowBtn: document.getElementById("autoFollowBtn") as HTMLButtonElement,
  pluginVersionLine: document.getElementById("pluginVersionLine") as HTMLElement,
  pluginServiceDesc: document.getElementById("pluginServiceDesc") as HTMLElement,
  pluginUpdateBadge: document.getElementById("pluginUpdateBadge") as HTMLElement,
  reloadUiBtn: document.getElementById("reloadUiBtn") as HTMLButtonElement,
  restartPluginBtn: document.getElementById("restartPluginBtn") as HTMLButtonElement,
  pluginRestartGuard: document.getElementById("pluginRestartGuard") as HTMLElement,
  pluginRestartGuardText: document.getElementById("pluginRestartGuardText") as HTMLElement,
  forceRestartPluginBtn: document.getElementById("forceRestartPluginBtn") as HTMLButtonElement,
  cancelRestartPluginBtn: document.getElementById("cancelRestartPluginBtn") as HTMLButtonElement,
  pluginServiceFeedback: document.getElementById("pluginServiceFeedback") as HTMLElement,
  modeCollabBtn: document.getElementById("modeCollabBtn") as HTMLButtonElement,
  modeBridgeBtn: document.getElementById("modeBridgeBtn") as HTMLButtonElement,
  modeClaudeBtn: document.getElementById("modeClaudeBtn") as HTMLButtonElement,
  modeRolloutBtn: document.getElementById("modeRolloutBtn") as HTMLButtonElement,
  commanderField: document.getElementById("commanderField") as HTMLElement,
  cmdAgBtn: document.getElementById("cmdAgBtn") as HTMLButtonElement,
  cmdClaudeBtn: document.getElementById("cmdClaudeBtn") as HTMLButtonElement,
  cmdCodexBtn: document.getElementById("cmdCodexBtn") as HTMLButtonElement,
  commanderHint: document.getElementById("commanderHint") as HTMLElement,
  defaultTargetField: document.getElementById("defaultTargetField") as HTMLElement,
  targetAgBtn: document.getElementById("targetAgBtn") as HTMLButtonElement,
  targetClaudeBtn: document.getElementById("targetClaudeBtn") as HTMLButtonElement,
  targetCodexBtn: document.getElementById("targetCodexBtn") as HTMLButtonElement,
  targetDotBtn: document.getElementById("targetDotBtn") as HTMLButtonElement,
  targetGeminiBtn: document.getElementById("targetGeminiBtn") as HTMLButtonElement,
  dotBridgeField: document.getElementById("dotBridgeField") as HTMLElement,
  dotBridgeDot: document.getElementById("dotBridgeDot") as HTMLElement,
  dotBridgeStatusInfo: document.getElementById("dotBridgeStatusInfo") as HTMLElement,
  dotStartGatewayBtn: document.getElementById("dotStartGatewayBtn") as HTMLButtonElement,
  dotRenewSubBtn: document.getElementById("dotRenewSubBtn") as HTMLButtonElement,
  dotTestPingBtn: document.getElementById("dotTestPingBtn") as HTMLButtonElement,
  dotCopySubPromptBtn: document.getElementById("dotCopySubPromptBtn") as HTMLButtonElement,
  dotAutoWakeToggleBtn: document.getElementById("dotAutoWakeToggleBtn") as HTMLButtonElement,
  dotAutostartToggleBtn: document.getElementById("dotAutostartToggleBtn") as HTMLButtonElement,
  dotBridgeUrlInput: document.getElementById("dotBridgeUrlInput") as HTMLInputElement,
  dotChannelInput: document.getElementById("dotChannelInput") as HTMLInputElement,
  dotPublicUrlInput: document.getElementById("dotPublicUrlInput") as HTMLInputElement,
  dotSaveConfigBtn: document.getElementById("dotSaveConfigBtn") as HTMLButtonElement,
  dotBridgeHint: document.getElementById("dotBridgeHint") as HTMLElement,
  geminiWebField: document.getElementById("geminiWebField") as HTMLElement,
  geminiWebDot: document.getElementById("geminiWebDot") as HTMLElement,
  geminiWebStatusInfo: document.getElementById("geminiWebStatusInfo") as HTMLElement,
  geminiLaunchBtn: document.getElementById("geminiLaunchBtn") as HTMLButtonElement,
  geminiNewChatBtn: document.getElementById("geminiNewChatBtn") as HTMLButtonElement,
  geminiRefreshBtn: document.getElementById("geminiRefreshBtn") as HTMLButtonElement,
  geminiCloseBtn: document.getElementById("geminiCloseBtn") as HTMLButtonElement,
  geminiHeadlessToggleBtn: document.getElementById("geminiHeadlessToggleBtn") as HTMLButtonElement,
  geminiModelSelect: document.getElementById("geminiModelSelect") as HTMLSelectElement,
  geminiRefreshModelsBtn: document.getElementById("geminiRefreshModelsBtn") as HTMLButtonElement,
  geminiThinkingWrap: document.getElementById("geminiThinkingWrap") as HTMLElement,
  geminiThinkingSeg: document.getElementById("geminiThinkingSeg") as HTMLElement,
  geminiPermSeg: document.getElementById("geminiPermSeg") as HTMLElement,
  geminiCdpPortInput: document.getElementById("geminiCdpPortInput") as HTMLInputElement,
  geminiSaveConfigBtn: document.getElementById("geminiSaveConfigBtn") as HTMLButtonElement,
  geminiWebHint: document.getElementById("geminiWebHint") as HTMLElement,
  remoteMcpField: document.getElementById("remoteMcpField") as HTMLElement,
  remoteMcpDot: document.getElementById("remoteMcpDot") as HTMLElement,
  remoteMcpStatusInfo: document.getElementById("remoteMcpStatusInfo") as HTMLElement,
  remoteMcpEmergencyStopBtn: document.getElementById("remoteMcpEmergencyStopBtn") as HTMLButtonElement,
  remoteMcpRefreshBtn: document.getElementById("remoteMcpRefreshBtn") as HTMLButtonElement,
  remoteMcpPairCode: document.getElementById("remoteMcpPairCode") as HTMLElement,
  remoteMcpPairTtl: document.getElementById("remoteMcpPairTtl") as HTMLElement,
  remoteMcpCopyUrlBtn: document.getElementById("remoteMcpCopyUrlBtn") as HTMLButtonElement,
  remoteMcpCopyCodeBtn: document.getElementById("remoteMcpCopyCodeBtn") as HTMLButtonElement,
  remoteMcpRotateCodeBtn: document.getElementById("remoteMcpRotateCodeBtn") as HTMLButtonElement,
  remoteMcpPermSeg: document.getElementById("remoteMcpPermSeg") as HTMLElement,
  remoteMcpStrictApprovalBtn: document.getElementById("remoteMcpStrictApprovalBtn") as HTMLButtonElement,
  remoteMcpPublicUrlInput: document.getElementById("remoteMcpPublicUrlInput") as HTMLInputElement,
  remoteMcpDeskusePathInput: document.getElementById("remoteMcpDeskusePathInput") as HTMLInputElement,
  remoteMcpClientsSummary: document.getElementById("remoteMcpClientsSummary") as HTMLElement,
  remoteMcpSaveBtn: document.getElementById("remoteMcpSaveBtn") as HTMLButtonElement,
  remoteMcpClientsList: document.getElementById("remoteMcpClientsList") as HTMLElement,
  remoteMcpHint: document.getElementById("remoteMcpHint") as HTMLElement,
  agExecutorField: document.getElementById("agExecutorField") as HTMLElement,
  agExecutorLabel: document.getElementById("agExecutorLabel") as HTMLElement,
  agExecAgBtn: document.getElementById("agExecAgBtn") as HTMLButtonElement,
  agExecCodexBtn: document.getElementById("agExecCodexBtn") as HTMLButtonElement,
  agExecClaudeBtn: document.getElementById("agExecClaudeBtn") as HTMLButtonElement,
  agExecAutoBtn: document.getElementById("agExecAutoBtn") as HTMLButtonElement,
  agExecHint: document.getElementById("agExecHint") as HTMLElement,
  autoMentionAgLabel: document.getElementById("autoMentionAgLabel") as HTMLElement,
  autoMentionAgDesc: document.getElementById("autoMentionAgDesc") as HTMLElement,
  agOrchestrateField: document.getElementById("agOrchestrateField") as HTMLElement,
  agOrchAutoBtn: document.getElementById("agOrchAutoBtn") as HTMLButtonElement,
  agOrchConfirmBtn: document.getElementById("agOrchConfirmBtn") as HTMLButtonElement,
  agOrchStepBtn: document.getElementById("agOrchStepBtn") as HTMLButtonElement,
  dispatchPolicyHint: document.getElementById("dispatchPolicyHint") as HTMLElement,
  workerCommitField: document.getElementById("workerCommitField") as HTMLElement,
  agCliPermWrap: document.getElementById("agCliPermWrap") as HTMLElement,
  agPermReadonlyBtn: document.getElementById("agPermReadonlyBtn") as HTMLButtonElement,
  agPermFullBtn: document.getElementById("agPermFullBtn") as HTMLButtonElement,
  pipelineField: document.getElementById("pipelineField") as HTMLElement,
  pipelineSelect: document.getElementById("pipelineSelect") as HTMLSelectElement,
  swarmRelayField: document.getElementById("swarmRelayField") as HTMLElement,
  relayHopsWrap: document.getElementById("relayHopsWrap") as HTMLElement,
  autoMentionAgToggleBtn: document.getElementById("autoMentionAgToggleBtn") as HTMLButtonElement,
  maxRelayHopsSelect: document.getElementById("maxRelayHopsSelect") as HTMLSelectElement,
  relayHopStatus: document.getElementById("relayHopStatus") as HTMLElement,
  swarmMaxWorkersSelect: document.getElementById("swarmMaxWorkersSelect") as HTMLSelectElement,
  swarmSeatHint: document.getElementById("swarmSeatHint") as HTMLElement,
  bpCapacityHint: document.getElementById("bpCapacityHint") as HTMLElement,
  swarmAutoNarratorBtn: document.getElementById("swarmAutoNarratorBtn") as HTMLButtonElement,
  swarmAutoMonitorBtn: document.getElementById("swarmAutoMonitorBtn") as HTMLButtonElement,
  bpScopeBadge: document.getElementById("bpScopeBadge") as HTMLElement,
  bpSaveGlobalBtn: document.getElementById("bpSaveGlobalBtn") as HTMLButtonElement,
  bpResetGlobalBtn: document.getElementById("bpResetGlobalBtn") as HTMLButtonElement,
  bpPresetDesc: document.getElementById("bpPresetDesc") as HTMLElement,
  bpKickoffMeetingBtn: document.getElementById("bpKickoffMeetingBtn") as HTMLButtonElement,
  bpKickoffDirectBtn: document.getElementById("bpKickoffDirectBtn") as HTMLButtonElement,
  bpPlannerEnabledBtn: document.getElementById("bpPlannerEnabledBtn") as HTMLButtonElement,
  bpPlannerFields: document.getElementById("bpPlannerFields") as HTMLElement,
  bpPlannerVendor: document.getElementById("bpPlannerVendor") as HTMLSelectElement,
  bpPlannerModel: document.getElementById("bpPlannerModel") as HTMLSelectElement,
  bpPlannerEffort: document.getElementById("bpPlannerEffort") as HTMLSelectElement,
  bpImplVendor: document.getElementById("bpImplVendor") as HTMLSelectElement,
  bpImplModel: document.getElementById("bpImplModel") as HTMLSelectElement,
  bpImplEffort: document.getElementById("bpImplEffort") as HTMLSelectElement,
  bpImplCount: document.getElementById("bpImplCount") as HTMLSelectElement,
  bpImplWs: document.getElementById("bpImplWs") as HTMLSelectElement,
  bpVerifierEnabledBtn: document.getElementById("bpVerifierEnabledBtn") as HTMLButtonElement,
  bpVerifierFields: document.getElementById("bpVerifierFields") as HTMLElement,
  bpVerifierVendor: document.getElementById("bpVerifierVendor") as HTMLSelectElement,
  bpVerifierModel: document.getElementById("bpVerifierModel") as HTMLSelectElement,
  bpVerifierEffort: document.getElementById("bpVerifierEffort") as HTMLSelectElement,
  bpHelperVendor: document.getElementById("bpHelperVendor") as HTMLSelectElement,
  bpHelperModel: document.getElementById("bpHelperModel") as HTMLSelectElement,
  bpHelperEffort: document.getElementById("bpHelperEffort") as HTMLSelectElement,
  tzUtc8Btn: document.getElementById("tzUtc8Btn") as HTMLButtonElement,
  tzLocalBtn: document.getElementById("tzLocalBtn") as HTMLButtonElement,
  agModelField: document.getElementById("agModelField") as HTMLElement,
  agModelSelect: document.getElementById("agModelSelect") as HTMLSelectElement,
  agEffortField: document.getElementById("agEffortField") as HTMLElement,
  agEffortSelect: document.getElementById("agEffortSelect") as HTMLSelectElement,
  agModelDivider: document.getElementById("agModelDivider") as HTMLElement,
  claudeFoldedHint: document.getElementById("claudeFoldedHint") as HTMLElement,
  claudeModelField: document.getElementById("claudeModelField") as HTMLElement,
  claudeModelSelect: document.getElementById("claudeModelSelect") as HTMLSelectElement,
  claudeEffortField: document.getElementById("claudeEffortField") as HTMLElement,
  claudeEffortSelect: document.getElementById("claudeEffortSelect") as HTMLSelectElement,
  claudeModelHint: document.getElementById("claudeModelHint") as HTMLElement,
  claudeModelDivider: document.getElementById("claudeModelDivider") as HTMLElement,
  codexModelField: document.getElementById("codexModelField") as HTMLElement,
  codexModelSelect: document.getElementById("codexModelSelect") as HTMLSelectElement,
  codexEffortField: document.getElementById("codexEffortField") as HTMLElement,
  codexEffortSelect: document.getElementById("codexEffortSelect") as HTMLSelectElement,
  codexServiceTierField: document.getElementById("codexServiceTierField") as HTMLElement,
  codexServiceTierSeg: document.getElementById("codexServiceTierSeg") as HTMLElement,
  codexServiceTierHint: document.getElementById("codexServiceTierHint") as HTMLElement,
  claudeWakeField: document.getElementById("claudeWakeField") as HTMLElement,
  wakeModeToggleBtn: document.getElementById("wakeModeToggleBtn") as HTMLButtonElement,
  copyStandbyBtn: document.getElementById("copyStandbyBtn") as HTMLButtonElement,
  settingsVersionLabel: document.getElementById("settingsVersionLabel") as HTMLElement,
  forceReloadBtn: document.getElementById("forceReloadBtn") as HTMLButtonElement,
  imgLightboxModal: document.getElementById("imgLightboxModal") as HTMLElement,
  imgLightboxBackdrop: document.getElementById("imgLightboxBackdrop") as HTMLElement,
  imgLightboxTitle: document.getElementById("imgLightboxTitle") as HTMLElement,
  imgLightboxMeta: document.getElementById("imgLightboxMeta") as HTMLElement,
  imgLightboxOpenFileBtn: document.getElementById("imgLightboxOpenFileBtn") as HTMLButtonElement,
  imgLightboxOpenOsBtn: document.getElementById("imgLightboxOpenOsBtn") as HTMLButtonElement,
  imgLightboxCloseBtn: document.getElementById("imgLightboxCloseBtn") as HTMLButtonElement,
  imgLightboxImg: document.getElementById("imgLightboxImg") as HTMLImageElement,
  fileViewerModal: document.getElementById("fileViewerModal") as HTMLElement,
  fileViewerBackdrop: document.getElementById("fileViewerBackdrop") as HTMLElement,
  fileViewerTitle: document.getElementById("fileViewerTitle") as HTMLElement,
  fileViewerMeta: document.getElementById("fileViewerMeta") as HTMLElement,
  fileViewerCopyPathBtn: document.getElementById("fileViewerCopyPathBtn") as HTMLButtonElement,
  fileViewerOpenIdeBtn: document.getElementById("fileViewerOpenIdeBtn") as HTMLButtonElement,
  fileViewerOpenOsBtn: document.getElementById("fileViewerOpenOsBtn") as HTMLButtonElement,
  fileViewerCloseBtn: document.getElementById("fileViewerCloseBtn") as HTMLButtonElement,
  fileViewerBody: document.getElementById("fileViewerBody") as HTMLElement,
  personaStyleAnimeBtn: document.getElementById("personaStyleAnimeBtn") as HTMLButtonElement,
  personaStyleMinimalBtn: document.getElementById("personaStyleMinimalBtn") as HTMLButtonElement,
  personaWatermarkRow: document.getElementById("personaWatermarkRow") as HTMLElement,
  personaWatermarkLabel: document.getElementById("personaWatermarkLabel") as HTMLElement,
  personaWatermarkToggleBtn: document.getElementById("personaWatermarkToggleBtn") as HTMLButtonElement,
  personaGalleryStrip: document.getElementById("personaGalleryStrip") as HTMLElement,
  personaModal: document.getElementById("personaModal") as HTMLElement,
  personaModalBackdrop: document.getElementById("personaModalBackdrop") as HTMLElement,
  personaCardDialog: document.getElementById("personaCardDialog") as HTMLElement,
  closePersonaModalBtn: document.getElementById("closePersonaModalBtn") as HTMLButtonElement,
  personaCardStandImg: document.getElementById("personaCardStandImg") as HTMLImageElement,
  personaCardEyebrow: document.getElementById("personaCardEyebrow") as HTMLElement,
  personaCardName: document.getElementById("personaCardName") as HTMLElement,
  personaCardTagline: document.getElementById("personaCardTagline") as HTMLElement,
  personaCardRole: document.getElementById("personaCardRole") as HTMLElement,
  personaCardModel: document.getElementById("personaCardModel") as HTMLElement,
  personaCardStatus: document.getElementById("personaCardStatus") as HTMLElement,
  personaSetCommanderBtn: document.getElementById("personaSetCommanderBtn") as HTMLButtonElement,
  personaViewSheetBtn: document.getElementById("personaViewSheetBtn") as HTMLButtonElement,
};

let mode: Mode = "collab";
let roomCommander: "" | "antigravity" | "claude" | "codex" = "";
let collabTarget: "antigravity" | "claude" | "codex" | "dot" | "gemini" = "antigravity";
let agEngine: "ide_chat" | "agy_cli" = "ide_chat";
let agExecutor: "codex" | "claude" | "antigravity" | "auto" = "codex";
let claudeEngine: "desktop" | "cli" = "desktop";
let claudePermMode: "readonly_plan" | "full_access" = "readonly_plan";
let claudeCliSessionId = "";
let codexEngine: "app_server" | "cli" = "app_server";
let codexCliSessionId = "";
let codexCliRunning = false;
let codexCliStartedAtMs = 0;
let swarmMaxWorkers = DEFAULT_SWARM_SEATS;
let swarmAutoMonitor = true;
let swarmAutoNarrator = true;
let swarmBlueprintBundle: SwarmBlueprintBundle | null = null;
let swarmUi: SwarmUiController | null = null;
let agIdeConversationId = "";
let agModel = DEFAULT_AG_MODEL;
let agEffort = "";
let agConversationId = "";
let agOrchestrateMode: "auto_orchestrate" | "confirm_before_dispatch" = "auto_orchestrate";
let agPermMode: "readonly_commander" | "full_access" = "readonly_commander";
let ideConversations: IdeConversationSummary[] = [];
let hostIdeConvId = "";
let hostContextIdeConvId: string | undefined;
let hostContextGeneration = 0;
let verifiedOwnerIdeConvId = "";
let verifiedOwnerIdeTitle = "";
let ideItems: FeedItem[] = [];
let pendingIdeWakes: PendingIdeWake[] = [];
const claimingIdeWakeIds = new Set<string>();
const DELIVERED_WAKES_STORE_KEY = "codex_hub_delivered_wakes_v1";
let deliveredIdeWakeIds = new Set<string>(
  (() => {
    try {
      const raw = sessionStorage.getItem(DELIVERED_WAKES_STORE_KEY);
      const arr = raw ? JSON.parse(raw) : [];
      return Array.isArray(arr) ? arr.filter((x): x is string => typeof x === "string") : [];
    } catch {
      return [];
    }
  })()
);

function rememberDeliveredWakeId(wid: string): void {
  if (!wid) return;
  deliveredIdeWakeIds.add(wid);
  try {
    const trimmed = Array.from(deliveredIdeWakeIds).slice(-80);
    sessionStorage.setItem(DELIVERED_WAKES_STORE_KEY, JSON.stringify(trimmed));
  } catch {
    // ignore storage errors in sandboxed iframes
  }
}
let hostCanSendMessage = false;
let wakeMode: "auto" | "manual" = "auto";
let autoMentionAgOnCodexDone = false;
let maxRelayHops = 8;
let relayHopCount = 0;
let resumedWakeIds = new Set<string>();
let timeZoneMode: "utc8" | "local" = "utc8";
let personaStyle: "anime" | "minimal" = "anime";
let personaWatermark = true;
let activePersonaModalKey: PersonaKey | null = null;
const dialogOpeners = new WeakMap<HTMLElement, HTMLElement>();
let personaGalleryBuilt = false;
let threadPermissions: { approvalPolicy: string; sandbox: string } = {
  approvalPolicy: "on-request",
  sandbox: "workspace-write",
};
let claudeModel = "";
let claudeEffort = "";
let codexModel = "";
let codexEffort = "";
let codexServiceTier = "";
let roomCwd = "";
let autoFollow = true;
let settingsHydrated = false;
let explicitThreadArg = false;
let explicitRoomArg = "";
let explicitIdeConvArg = "";
let hydratedFromToolResult = false;
let userSwitchedRoom = false;
const roomConfirmations = new Map<HTMLButtonElement, { room: string; generation: number; until: number }>();
const rewoundRooms = new Map<string, number>();
let cwdSavedTimer: number | undefined;

let taskTokenMap: Record<string, TurnUsage> = {};
const tokenRevisions = new WeakMap<Record<string, TurnUsage>, string>();
let turnUsageByTurnId = new Map<string, TurnUsage>();
let codexTurnModels: Record<string, { model?: string; effort?: string }> = {};
let telemetryData: TelemetrySummary | null = null;
let quotaRefreshGeneration = 0;
let modelScope: "session" | "month" = "session";

let agModels: ModelInfo[] = [...FALLBACK_AG_MODELS];
let agSessions: AgSessionSummary[] = [];
let codexModels: ModelInfo[] = [...FALLBACK_MODELS];
let configDefaults: { model: string; effort: string; serviceTier?: string } = { model: "", effort: "" };

let rooms: RoomSummary[] = [];
let roomStatuses: Record<string, RoomLiveStatus> = {};
const swarmRoomSignals = new Map<string, { working: SwarmMember[]; warnings: SwarmMember[]; start: number }>();
const swarmRoomPolls = new Map<string, number>();
let swarmRoomPollInFlight = false;
let seenRoomSeqs: Record<string, number> = {};
let seenSeqsInitialized = false;
let desiredSplitCount: 1 | 2 | 3 = 1;
let splitRoomIds: string[] = [];
let paneWidthPx = typeof window !== "undefined" ? window.innerWidth || 640 : 640;
let paneHeightPx = window.innerHeight;
let shellLayout: ShellLayout = "portrait";
let automaticShellLayout: ShellLayout = "portrait";
let shellTier: ShellTier = "m";
const shellWidths = { m: { rail: 216, dock: 310 }, l: { rail: 216, dock: 350 }, xl: { rail: 248, dock: 410 } };
const railCollapsedWidth = 74;
const dockCollapsedWidth = 58;
const storedLayoutMode = readShellPreference("hub.layoutMode");
let layoutMode: LayoutMode = isLayoutMode(storedLayoutMode) ? storedLayoutMode : "auto";
let layoutPrefPending = false;
let layoutWriteId = 0;
let layoutWrite = Promise.resolve();
let railPreference = readShellPreference("hub.railCollapsed");
let dockCollapsedByUser = readShellPreference("hub.dockCollapsed") === "true";
let dockOverlayOpener: HTMLElement | null = null;
const layoutButtons = Array.from(document.querySelectorAll<HTMLButtonElement>("[data-layout-mode]"));
const dockAgents = new Map<PersonaKey, {
  portrait: HTMLButtonElement;
  cmdBtn: HTMLButtonElement;
  mini: HTMLButtonElement;
  stand: HTMLImageElement;
  role: HTMLElement;
  timer: HTMLElement;
  quota: HTMLElement;
  context: HTMLElement;
}>();
let paneCaches = new Map<string, RoomPaneCache>();
let paneHistoryLoading = new Map<string, number>();
let paneHistoryRequestGeneration = 0;
let splitLayoutGeneration = 0;
let splitPollGeneration = 0;
let viewGeneration = 0;
let collabPollGeneration = 0;
let bridgePollGeneration = 0;
let rolloutPollGeneration = 0;
let historyRequestGeneration = 0;
let threadSelectionGeneration = 0;
let snapshotGeneration = 0;
let toolInputViewGeneration = -1;
let threadListGeneration = 0;
let externalThreadGeneration = 0;
let roomSettingsGeneration = 0;
const roomSettingsWrites = new Map<string, Promise<Record<string, unknown>>>();
let confirmedSettings: Record<string, unknown> | null = null;
let multiCodexCursor = 0;
let renamingTabRoomId = "";
let renderedTabBarKey = "";
let renderedSplitKey = "";
let threads: ThreadSummary[] = [];
let currentThreadMeta: Record<string, unknown> = {};
let selectedThreadId = "";
let activeTurnId: string | null = null;
let turnStartedAtMs: number | null = null;
let eventCursor = 0;
let pendingApprovals: PendingApproval[] = [];

// Live health state
let agHealth: AgHealth = {
  ready: true,
  connected: false,
  running: false,
  model: DEFAULT_AG_MODEL,
  permMode: "readonly_commander",
  orchestrateMode: "auto_orchestrate",
};
let claudeHealth: ClaudeHealth = {
  online: false,
  windowState: "offline",
  title: "",
  standingBy: false,
  pid: 0,
};
let codexHealth: CodexHealth = {
  ready: true,
  connected: false,
  activeTurns: 0,
};
let hasActiveClaudeTask = false;
let hasPendingClaudeTask = false;
let activeClaudeTaskKind = "";
let claudeTaskStartedAtMs: number | null = null;
let codexBridgeError = false;
let dotHealth: DotHealth = {
  enabled: true,
  configured: false,
  online: false,
  localOnline: false,
  publicOnline: false,
  publicChecked: false,
  publicError: "",
  tunnelStatus: "local_down",
  subscribed: false,
  ready: false,
  running: false,
  activeTaskId: null,
  activeStartedAtMs: null,
  bridgeUrl: "http://127.0.0.1:8765",
  publicUrl: "",
  channel: "default",
  subscriptionsCount: 0,
  expiresAt: "",
  expiresInSec: 0,
  expiringSoon: false,
  autoRenewEnabled: true,
  autoWakeCommander: true,
  autostartEnabled: false,
  lastError: "",
  subscriptionPrompt: "",
  gatewayScriptExists: false,
};
let dotConfigInputsHydrated = false;
let collabLiveDotItems: FeedItem[] = [];
let dotLiveRunning = false;
let dotLiveStartedAtMs = 0;

let geminiHealth: GeminiWebHealth = {
  enabled: true,
  configured: false,
  browserRunning: false,
  headlessMode: false,
  runningHeadless: false,
  tabOpen: false,
  loggedIn: false,
  ready: false,
  running: false,
  activeTaskId: null,
  activeStartedAtMs: null,
  cdpPort: 9225,
  profileDir: "",
  browserAvailable: false,
  tabUrl: "",
  tabTitle: "",
  lastError: "",
  model: "",
  thinkingLevel: "",
  activeModel: "",
  activeThinkingLevel: "",
  availableModels: [],
  availableThinkingLevels: [],
  workspacePermission: "read_write",
};
let geminiModelOptionsSig = "";
let geminiInputsHydrated = false;
let collabLiveGeminiItems: FeedItem[] = [];
let geminiLiveRunning = false;
let geminiLiveStartedAtMs = 0;

let remoteMcpHealth: RemoteMcpHealth = {
  enabled: true,
  ready: false,
  localOnline: false,
  localError: "",
  publicOnline: false,
  publicError: "",
  publicUrl: "",
  mcpEndpoint: "",
  port: 8766,
  permissionLevel: "collab_only",
  strictApprovals: true,
  emergencyStop: false,
  deskuseExePath: "",
  deskuseAvailable: false,
  pairing: { code: "------", expiresInSec: 0, failedAttempts: 0, lockedSec: 0 },
  clients: [],
  clientsCount: 0,
};
let remoteMcpInputsHydrated = false;
let pendingRemoteApprovals: RemoteApprovalItem[] = [];

// Collab room state
let collabRoomId = "default";
let roomSelectionGeneration = 0;
let collabCodexThreadId = "";
let collabPipelineMode = "plan_then_exec";
let collabLastSeq = 0;
let collabCodexCursor = 0;
let collabItems: FeedItem[] = [];
let collabItemIndex = new Map<string, number>();
let collabLiveCodexItems: FeedItem[] = [];
let collabLiveCodexIndex = new Map<string, number>();
let collabLiveAgItems: FeedItem[] = [];
let collabLiveClaudeItems: FeedItem[] = [];
let claudeLiveRunning = false;
let claudeLiveTaskId = "";
let claudeLiveStartedAtMs = 0;
let claudeLiveTurnUsage: TurnUsage | null = null;
let agLiveTaskId = "";
let agLiveTurnUsage: TurnUsage | null = null;
let approvedTaskIds = new Set<string>();
let dispatchedTaskIds = new Set<string>();

// Single-client Codex & Rollout states
let bridgeItems: FeedItem[] = [];
let bridgeItemIndex = new Map<string, number>();
let pendingLocalUsers: string[] = [];
let rolloutItems: FeedItem[] = [];
let rolloutFileId = "";
let rolloutNextLine: number | undefined;
let rolloutMeta: Record<string, unknown> = {};

let expandedKeys = new Set<string>();
let expandedImages = new Set<string>();
let collapsedImages = new Set<string>();
interface PendingImageAttachment {
  id: string;
  name: string;
  dataUrl: string;
  sizeBytes: number;
  width?: number;
  height?: number;
}
let pendingImages: PendingImageAttachment[] = [];
interface ComposerDraft {
  text: string;
  images: PendingImageAttachment[];
}
const roomDrafts = new Map<string, ComposerDraft>();
const sendingRooms = new Set<string>();
const optimisticUsersByRoom = new Map<string, FeedItem[]>();
interface CachedImageInfo {
  dataUrl: string;
  width?: number;
  height?: number;
  sizeBytes?: number;
  name?: string;
}
let imagePreviewCache = new Map<string, CachedImageInfo>();
let lightboxCurrentPath = "";
let fileViewerCurrentPath = "";
let lastRenderDigest = "";
let lastRenderedCount = 0;
let pollingBusy = false;
let activeRoomRead = 0;
let missedPush = false;
let pollTimer: number | undefined;
let footerHintTimer: number | undefined;
let autoScroll = true;
let hasUnreadBelow = false;
let idlePollTicks = 0;
let lastKnownThreadUpdatedAt = 0;

function parseToolPayload(result: unknown): Record<string, unknown> | null {
  if (!result || typeof result !== "object") return null;
  const r = result as {
    structuredContent?: Record<string, unknown>;
    content?: Array<{ type?: string; text?: string }>;
    isError?: boolean;
  };
  if (r.structuredContent && typeof r.structuredContent === "object") {
    return r.structuredContent;
  }
  const textBlock = r.content?.find((c) => c.type === "text" && typeof c.text === "string");
  if (!textBlock?.text) return null;
  try {
    return JSON.parse(textBlock.text) as Record<string, unknown>;
  } catch {
    return { rawText: textBlock.text, isError: Boolean(r.isError) };
  }
}

interface StandaloneBootstrap {
  independent?: boolean;
  mode: string;
  version: string;
  token: string;
  rpcUrl: string;
  wsPath: string;
  port: number;
}

const STANDALONE_CFG: StandaloneBootstrap | null =
  typeof window !== "undefined" && (window as unknown as { __HUB_STANDALONE__?: StandaloneBootstrap }).__HUB_STANDALONE__
    ? (window as unknown as { __HUB_STANDALONE__: StandaloneBootstrap }).__HUB_STANDALONE__
    : null;

let standaloneWs: WebSocket | null = null;
let standaloneWsConnected = false;
let standaloneWsDirtyTimer: number | null = null;
let gitPanelUi: GitDiffPanelController | null = null;

function connectStandaloneWebSocket(): void {
  if (!STANDALONE_CFG) return;
  try {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const wsUrl = `${proto}//${window.location.host}${STANDALONE_CFG.wsPath || "/ws"}?token=${encodeURIComponent(STANDALONE_CFG.token)}`;
    const ws = new WebSocket(wsUrl);
    standaloneWs = ws;
    ws.onopen = () => {
      standaloneWsConnected = true;
    };
    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(String(ev.data || "{}")) as { type?: string };
        if (msg.type === "hub_dirty") {
          // Coalesce push bursts without continually postponing the next refresh.
          if (document.hidden || standaloneWsDirtyTimer !== null) return;
          standaloneWsDirtyTimer = window.setTimeout(() => {
            standaloneWsDirtyTimer = null;
            if (document.hidden) return;
            void pollOnce(true);
            if (swarmUi?.getTab() === "git") void gitPanelUi?.refresh(true);
          }, 120);
        } else if (msg.type === "ping") {
          try { ws.send('{"type":"pong"}'); } catch {}
        }
      } catch {
        // ignore malformed frame
      }
    };
    ws.onclose = () => {
      standaloneWsConnected = false;
      standaloneWs = null;
      window.setTimeout(connectStandaloneWebSocket, 2200);
    };
    ws.onerror = () => {
      try { ws.close(); } catch {}
    };
  } catch {
    standaloneWsConnected = false;
  }
}

async function callTool(name: string, args: Record<string, unknown>): Promise<Record<string, unknown>> {
  if ((name === "collab_set_pipeline" && ("dispatchPolicy" in args || "commitPolicy" in args)) ||
      (name === "hub_swarm" && (["approve", "reject", "native_swarm", "private", "private_history", "reassign", "commit_preview", "commit_worker"].includes(String(args.action)) ||
        (args.action === "merge" && ["merge", "cherry-pick"].includes(String(args.mergeMode))))) ||
      ["git_publish", "git_forge", "selective_restore", "workspace_editor", "terminal", "model_center","desktop_policy"].includes(String(args.action))) {
    args = { ...args, uiIntent: (window as Window & { __HUB_UI_INTENT__?: string }).__HUB_UI_INTENT__ };
  }
  if (STANDALONE_CFG) {
    const resp = await fetch(STANDALONE_CFG.rpcUrl || "/api/rpc", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${STANDALONE_CFG.token}`,
      },
      body: JSON.stringify({ name, arguments: args }),
    });
    if (!resp.ok) {
      throw new Error(`HTTP ${resp.status} ${resp.statusText}`);
    }
    const data = (await resp.json()) as { ok?: boolean; isError?: boolean; error?: string; result?: Record<string, unknown> };
    if (data.isError || data.ok === false) {
      throw new Error(String(data.error || "RPC 调用失败"));
    }
    return (data.result && typeof data.result === "object" ? data.result : {}) as Record<string, unknown>;
  }
  const res = await app.callServerTool({ name, arguments: args });
  const parsed = parseToolPayload(res) ?? {};
  if ((res as { isError?: boolean })?.isError) {
    const msg = typeof parsed.rawText === "string" ? parsed.rawText : JSON.stringify(parsed);
    throw new Error(msg);
  }
  return parsed;
}

function showTransientHint(text: string, ttlMs = 3000): void {
  els.footerInfo.textContent = text;
  const isWarning = /失败|拦截|异常|报错|无权|请先|未继承|正忙|正在执行|⚠️|🔒/.test(text);
  const anyModalOpen =
    !els.settingsModal.classList.contains("hidden") ||
    !els.personaModal.classList.contains("hidden") ||
    !els.fileViewerModal.classList.contains("hidden");
  if (text && (anyModalOpen || isWarning)) {
    els.uiToast.textContent = text;
    els.uiToast.classList.toggle("warn", isWarning);
    els.uiToast.classList.remove("hidden");
  } else {
    els.uiToast.classList.add("hidden");
    els.uiToast.textContent = "";
  }
  if (footerHintTimer) window.clearTimeout(footerHintTimer);
  if (text && ttlMs > 0) {
    footerHintTimer = window.setTimeout(() => {
      els.footerInfo.textContent = "";
      els.uiToast.classList.add("hidden");
      els.uiToast.textContent = "";
    }, ttlMs);
  }
}

function syncLabel(el: HTMLElement, text: string): void {
  if (el.textContent !== text) el.textContent = text;
}

function syncTooltip(el: HTMLElement, title: string): void {
  // The tooltip observer transfers the native title to data-tip.
  if ((el.getAttribute("title") ?? el.dataset.tip ?? "") !== title) el.title = title;
}

function setBadge(
  el: HTMLElement,
  textEl: HTMLElement,
  tone: BadgeTone,
  text: string,
  title: string,
  extraClass = ""
): void {
  const classes = `status-pill ${tone}${extraClass ? ` ${extraClass}` : ""}`;
  if (el.className !== classes) el.className = classes;
  if (el.getAttribute("aria-label") !== text) el.setAttribute("aria-label", text);
  syncLabel(textEl, text);
  syncTooltip(el, title);
}

function getEffectiveTarget(): "antigravity" | "claude" | "codex" | "dot" | "gemini" {
  if (mode === "claude") {
    if (collabTarget === "dot") return "dot";
    if (collabTarget === "gemini") return "gemini";
    return collabTarget === "antigravity" ? "antigravity" : "claude";
  }
  if (mode === "bridge") {
    if (collabTarget === "dot") return "dot";
    if (collabTarget === "gemini") return "gemini";
    return collabTarget === "antigravity" ? "antigravity" : "codex";
  }
  return collabTarget;
}

// Mirror hub_store.room_roles for the active room and secondary split panes.
function getEffectiveCommander(room?: RoomSummary): "antigravity" | "claude" | "codex" {
  const commander = room ? room.commander : roomCommander;
  if (commander === "antigravity" || commander === "claude" || commander === "codex") return commander;
  const target = room ? room.defaultTarget : collabTarget;
  const pipeline = room ? room.pipelineMode : collabPipelineMode;
  if ((target === "claude" || target === "codex") && (pipeline === "plan_then_ag" || pipeline === "auto_relay_ag")) {
    return target;
  }
  if (target === "claude" && (pipeline === "plan_then_exec" || pipeline === "auto_relay")) return target;
  return "antigravity";
}

// Only describe a handoff when the server can create the corresponding card.
function handoffHint(source: "claude" | "codex"): string {
  if (getEffectiveCommander() !== source) return "";
  let executor: string = agExecutor;
  if (!roomCommander) {
    executor = collabPipelineMode.endsWith("_ag") ? "antigravity" : "codex";
  } else if (executor === "auto" || executor === source) {
    executor = mode === "collab" ? (source === "claude" ? "codex" : "claude") : "antigravity";
  }
  if (executor === "antigravity") {
    if (collabPipelineMode === "plan_then_ag") return " → 确认交 AG";
    if (collabPipelineMode === "auto_relay_ag") return " → 自动交 AG";
  }
  if (source === "claude" && executor === "codex") {
    if (collabPipelineMode === "plan_then_exec") return " → 确认交 Codex";
    if (collabPipelineMode === "auto_relay") return " → 自动交 Codex";
  }
  return "";
}

function getCommanderDisplayName(cmd: "antigravity" | "claude" | "codex" = getEffectiveCommander()): string {
  return cmd === "claude" ? "Claude" : cmd === "codex" ? "Codex" : "Antigravity";
}

function getCommanderShortTag(cmd: "antigravity" | "claude" | "codex" = getEffectiveCommander()): string {
  return cmd === "claude" ? "Claude" : cmd === "codex" ? "Codex" : "AG";
}

function getAgentRoleShort(vendor: "antigravity" | "claude" | "codex"): string {
  const cmd = getEffectiveCommander();
  if (vendor === cmd) return "指挥";
  if (vendor === "antigravity") {
    return agExecutor === "antigravity" || agPermMode === "full_access" ? "实施" : "协同";
  }
  if (vendor === "claude") {
    return claudePermMode === "full_access" || agExecutor === "claude" || activeClaudeTaskKind === "implement"
      ? "执行"
      : "规划";
  }
  return "实施";
}

function formatDotRemaining(sec: number): string {
  if (!sec || sec <= 0) return "";
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  if (h >= 1) return `${h}h${m > 0 ? `${m}m` : ""}`;
  return `${Math.max(1, m)}m`;
}

function updateRemoteOverviewStatus(): void {
  const navDot = document.getElementById("settingsNavRemoteDot");
  const dotDot = document.getElementById("remoteOvDotDot");
  const dotSt = document.getElementById("remoteOvDotState");
  const gemDot = document.getElementById("remoteOvGemDot");
  const gemSt = document.getElementById("remoteOvGemState");
  const mcpDot = document.getElementById("remoteOvMcpDot");
  const mcpSt = document.getElementById("remoteOvMcpState");

  const dotTunnelDown = Boolean(dotHealth.online && dotHealth.publicUrl && dotHealth.publicOnline === false);
  const dotCls = (dotHealth.ready || dotHealth.running || dotLiveRunning) && !dotTunnelDown
    ? "online"
    : (dotHealth.online || dotTunnelDown) ? "standby" : "offline";
  const dotTxt = (dotHealth.running || dotLiveRunning)
    ? "处理中"
    : dotTunnelDown ? "隧道断开"
    : dotHealth.ready ? "在线"
    : dotHealth.online ? "待订阅" : "未连接";
  if (dotDot) dotDot.className = `peer-dot ${dotCls}`;
  if (dotSt) dotSt.textContent = dotTxt;

  const gemCls = (geminiHealth.ready || geminiHealth.running || geminiLiveRunning)
    ? "online"
    : geminiHealth.browserRunning ? "standby" : "offline";
  const gemTxt = (geminiHealth.running || geminiLiveRunning)
    ? "生成中"
    : geminiHealth.ready ? (geminiHealth.runningHeadless ? "静默在线" : "在线")
    : geminiHealth.browserRunning ? "待登录"
    : geminiHealth.headlessMode ? "静默待命" : "未启动";
  if (gemDot) gemDot.className = `peer-dot ${gemCls}`;
  if (gemSt) gemSt.textContent = gemTxt;

  const rm = remoteMcpHealth;
  const mcpCls = rm.emergencyStop
    ? "offline"
    : (rm.localOnline && rm.publicOnline) ? "online"
    : rm.localOnline ? "standby" : "offline";
  const mcpTxt = rm.emergencyStop
    ? "已急停"
    : (rm.localOnline && rm.publicOnline) ? "公网在线"
    : rm.localOnline ? "仅本地" : "离线";
  if (mcpDot) mcpDot.className = `peer-dot ${mcpCls}`;
  if (mcpSt) mcpSt.textContent = mcpTxt;

  if (navDot) {
    const anyWarn = rm.emergencyStop || dotTunnelDown || dotCls === "standby" || gemCls === "standby" || mcpCls === "standby";
    const anyOn = dotCls === "online" || gemCls === "online" || mcpCls === "online";
    navDot.className = `settings-nav-dot ${rm.emergencyStop || dotTunnelDown ? "warn" : anyOn ? "online" : anyWarn ? "warn" : "offline"}`;
  }
}

function syncAdvancedDisclosure(detailsId: string, shouldAutoOpen: boolean): void {
  const det = document.getElementById(detailsId) as HTMLDetailsElement | null;
  if (!det || det.dataset.userToggled === "1") return;
  det.open = shouldAutoOpen;
}

function syncDotBridgeControls(): void {
  const isRunning = Boolean(dotHealth.running || dotLiveRunning);
  const tunnelDown = dotHealth.online && dotHealth.tunnelStatus === "tunnel_down";
  const tone: BadgeTone = isRunning
    ? "running"
    : tunnelDown
      ? "warn"
      : dotHealth.ready
        ? (dotHealth.expiringSoon ? "warn" : "ready")
        : dotHealth.online
          ? "warn"
          : "offline";
  const remText = formatDotRemaining(dotHealth.expiresInSec);
  const shortLabel = isRunning
    ? "Dot 处理中"
    : tunnelDown
      ? "Dot 隧道断"
      : dotHealth.ready
        ? (dotHealth.expiringSoon ? "Dot 将过期" : "Dot")
        : dotHealth.online
          ? "Dot 待订阅"
          : "Dot 离线";
  const tipParts = [
    `OpenAI Dot（MCP Events 云端常驻）`,
    `网关：${dotHealth.bridgeUrl || "http://127.0.0.1:8765"} · 频道：${dotHealth.channel || "default"}`,
    dotHealth.publicUrl ? `公网入口：${dotHealth.publicUrl}${dotHealth.publicChecked ? (dotHealth.publicOnline ? "（已打通）" : "（隧道断开）") : ""}` : "",
    tunnelDown
      ? `状态：本地网关在线，但公网隧道不通（${dotHealth.publicError || "502/超时"}），请点「▶ 启动网关」恢复`
      : dotHealth.ready
        ? `状态：公网+本地已订阅在线${remText ? `（剩余 ${remText}，不足 2h 自动续订）` : ""}`
        : dotHealth.online
          ? "状态：网关在线，但未检测到活跃订阅（请复制订阅词发给 Dot）"
          : `状态：未连接${dotHealth.lastError ? ` · ${dotHealth.lastError}` : ""}`,
    dotHealth.ready ? "点击切换默认发送对象为 Dot（也可随时输入 @dot）" : "点击打开「设置 → 引擎」启动或配置 Dot 网关",
  ].filter(Boolean);
  const dotIsCmd = mode !== "rollout" && getEffectiveTarget() === "dot";
  const showDotTop = mode !== "rollout";
  els.dotTopBadge.classList.toggle("hidden", !showDotTop);
  if (showDotTop) {
    const extra = `clickable${dotIsCmd ? " is-commander" : ""}`;
    setBadge(els.dotTopBadge, els.dotTopText, tone, shortLabel, tipParts.join("\n"), extra);
    els.dotTopBadge.disabled = false;
  }

  // Right dock compact Dot status card
  els.shellDockDotRow.className = `dock-dot-row ${tone}${dotIsCmd ? " is-commander" : ""}`;
  els.shellDockDotRow.title = tipParts.join("\n");
  els.shellDockDotPill.textContent = isRunning
    ? "处理中"
    : tunnelDown
      ? "隧道断"
      : dotHealth.ready
        ? (dotHealth.expiringSoon ? `余${remText}` : "在线")
        : dotHealth.online
          ? "待订阅"
          : "离线";
  els.shellDockDotSub.textContent = isRunning
    ? "回复中…"
    : tunnelDown
      ? "公网不通"
      : dotHealth.ready
        ? (remText ? `余 ${remText}` : "已订阅")
        : dotHealth.online
          ? "待订阅"
          : "未启动";

  // Settings -> Engine -> Dot bridge panel
  els.dotBridgeDot.className = `peer-dot ${tone === "ready" || tone === "running" ? "online" : tone === "warn" ? "standby" : "offline"}`;
  els.dotBridgeStatusInfo.textContent = isRunning
    ? `处理中 · ${dotHealth.channel || "default"}`
    : tunnelDown
      ? `本地在线但公网隧道断开（${dotHealth.publicError || "502"}）`
      : dotHealth.ready
        ? `公网已通 · 订阅 ${dotHealth.channel || "default"}${remText ? `（余 ${remText}）` : ""}`
        : dotHealth.online
          ? `本地网关在线，未发现活跃订阅`
          : `未连接${dotHealth.lastError ? ` · ${dotHealth.lastError}` : ""}`;
  els.dotAutoWakeToggleBtn.classList.toggle("active", dotHealth.autoWakeCommander);
  els.dotAutoWakeToggleBtn.textContent = dotHealth.autoWakeCommander ? "已开启" : "关闭";
  els.dotAutostartToggleBtn.classList.toggle("active", dotHealth.autostartEnabled);
  els.dotAutostartToggleBtn.textContent = dotHealth.autostartEnabled ? "已开启" : "关闭";
  if (!dotConfigInputsHydrated || document.activeElement !== els.dotBridgeUrlInput) {
    if (dotHealth.bridgeUrl) els.dotBridgeUrlInput.value = dotHealth.bridgeUrl;
  }
  if (!dotConfigInputsHydrated || document.activeElement !== els.dotChannelInput) {
    if (dotHealth.channel) els.dotChannelInput.value = dotHealth.channel;
  }
  if (!dotConfigInputsHydrated || document.activeElement !== els.dotPublicUrlInput) {
    if (dotHealth.publicUrl) els.dotPublicUrlInput.value = dotHealth.publicUrl;
  }
  dotConfigInputsHydrated = true;
  syncAdvancedDisclosure("dotAdvancedDetails", Boolean(!dotHealth.ready && (!dotHealth.publicUrl || tunnelDown || dotHealth.lastError)));
  updateRemoteOverviewStatus();
}

function syncGeminiWebControls(): void {
  const isRunning = Boolean(geminiHealth.running || geminiLiveRunning);
  const tone: BadgeTone = isRunning
    ? "running"
    : geminiHealth.ready
      ? "ready"
      : geminiHealth.browserRunning
        ? "warn"
        : "offline";
  const shortLabel = isRunning
    ? "Gemini 处理中"
    : geminiHealth.ready
      ? "Gemini"
      : geminiHealth.browserRunning
        ? "Gemini 待登录"
        : "Gemini 离线";
  const headlessOn = Boolean(geminiHealth.headlessMode);
  const runningHeadless = Boolean(geminiHealth.browserRunning && geminiHealth.runningHeadless);
  const permCode = geminiHealth.workspacePermission || "read_write";
  const permLabel = permCode === "chat_only" ? "纯聊天" : permCode === "read_only" ? "只读工作区" : "读写工作区";
  const tipParts = [
    "Gemini 网页端直连（独立专用 Chrome/Edge Profile CDP）",
    `CDP 端口：127.0.0.1:${geminiHealth.cdpPort || 9225}${runningHeadless ? " · 后台静默无窗口" : ""}`,
    `本地文件权限：${permLabel}`,
    geminiHealth.ready
      ? `状态：${runningHeadless ? "后台静默就绪" : "已登录就绪"}${geminiHealth.tabTitle ? ` · ${geminiHealth.tabTitle}` : ""}`
      : geminiHealth.browserRunning
        ? `状态：${geminiHealth.lastError || "请在专用窗口完成 Google 登录"}`
        : headlessOn
          ? "状态：静默模式已就绪（发消息时自动无窗口唤醒）"
          : "状态：专用浏览器未启动（点击打开设置启动）",
    geminiHealth.ready ? "点击切换默认发送对象为 Gemini（也可随时输入 @gemini）" : "点击打开「设置 → 云端与远程」管理专用 Gemini 浏览器",
  ].filter(Boolean);

  const gemIsCmd = mode !== "rollout" && getEffectiveTarget() === "gemini";
  const showGemTop = mode !== "rollout";
  els.geminiTopBadge.classList.toggle("hidden", !showGemTop);
  if (showGemTop) {
    const extra = `clickable${gemIsCmd ? " is-commander" : ""}`;
    setBadge(els.geminiTopBadge, els.geminiTopText, tone, shortLabel, tipParts.join("\n"), extra);
    els.geminiTopBadge.disabled = false;
  }

  els.shellDockGeminiRow.className = `dock-dot-row dock-gemini-row ${tone}${gemIsCmd ? " is-commander" : ""}`;
  els.shellDockGeminiRow.title = tipParts.join("\n");
  els.shellDockGeminiPill.textContent = isRunning
    ? "处理中"
    : geminiHealth.ready
      ? "在线"
      : geminiHealth.browserRunning
        ? "待登录"
        : "离线";
  const curModelDisp = (geminiHealth.activeModel || geminiHealth.model || "").trim();
  const curThinkDisp = (geminiHealth.activeThinkingLevel || geminiHealth.thinkingLevel || "").trim();
  const modelMetaStr = curModelDisp ? `${curModelDisp}${curThinkDisp ? ` · 思考:${curThinkDisp}` : ""}` : "";
  els.shellDockGeminiSub.textContent = isRunning
    ? "生成中…"
    : geminiHealth.ready
      ? curModelDisp
        ? (runningHeadless ? `静默 · ${curModelDisp}` : curModelDisp)
        : runningHeadless
          ? "静默后台"
          : `CDP:${geminiHealth.cdpPort}`
      : geminiHealth.browserRunning
        ? "请登录"
        : headlessOn
          ? "静默待命"
          : "未启动";

  els.geminiWebDot.className = `peer-dot ${tone === "ready" || tone === "running" ? "online" : tone === "warn" ? "standby" : "offline"}`;
  els.geminiWebStatusInfo.textContent = isRunning
    ? `Gemini 网页端正在生成回复${curModelDisp ? ` · ${curModelDisp}` : ""}…`
    : geminiHealth.ready
      ? runningHeadless
        ? `后台静默就绪${modelMetaStr ? ` · ${modelMetaStr}` : ""} · CDP :${geminiHealth.cdpPort}`
        : `已登录就绪${modelMetaStr ? ` · ${modelMetaStr}` : ""} · CDP :${geminiHealth.cdpPort}`
      : geminiHealth.browserRunning
        ? geminiHealth.lastError || "专用窗口已开，等待登录 Gemini"
        : geminiHealth.lastError || "专用浏览器未启动";

  // Sync Gemini Web model dropdown & thinking level selector
  const availModels = Array.isArray(geminiHealth.availableModels) && geminiHealth.availableModels.length
    ? geminiHealth.availableModels
    : [
        { id: "自动", label: "自动", desc: "根据需求调整回答" },
        { id: "4 Hydrogen", label: "4 Hydrogen", desc: "日常帮助" },
        { id: "4 Neon", label: "4 Neon", desc: "更深入的分析" },
        { id: "4 Carbon", label: "4 Carbon", desc: "代码和复杂工作" },
      ];
  const nextModelsSig = availModels.map((m) => `${m.label}|${m.desc || ""}`).join(";;");
  if (nextModelsSig !== geminiModelOptionsSig && document.activeElement !== els.geminiModelSelect) {
    els.geminiModelSelect.innerHTML = "";
    for (const m of availModels) {
      const opt = document.createElement("option");
      opt.value = m.label;
      opt.textContent = m.desc ? `${m.label}（${m.desc}）` : m.label;
      els.geminiModelSelect.appendChild(opt);
    }
    geminiModelOptionsSig = nextModelsSig;
  }
  if (curModelDisp && document.activeElement !== els.geminiModelSelect) {
    const matchedOpt = Array.from(els.geminiModelSelect.options).find(
      (o) =>
        o.value.toLowerCase() === curModelDisp.toLowerCase() ||
        o.value.toLowerCase().includes(curModelDisp.toLowerCase()) ||
        curModelDisp.toLowerCase().includes(o.value.toLowerCase())
    );
    if (matchedOpt) {
      els.geminiModelSelect.value = matchedOpt.value;
    } else {
      const custom = document.createElement("option");
      custom.value = curModelDisp;
      custom.textContent = curModelDisp;
      els.geminiModelSelect.appendChild(custom);
      els.geminiModelSelect.value = curModelDisp;
      geminiModelOptionsSig = "";
    }
  }
  const availThink = Array.isArray(geminiHealth.availableThinkingLevels) ? geminiHealth.availableThinkingLevels : [];
  els.geminiThinkingWrap.classList.toggle("hidden", availThink.length === 0 && !curThinkDisp && geminiHealth.ready);
  els.geminiThinkingSeg.querySelectorAll<HTMLButtonElement>("[data-gemini-thinking]").forEach((btn) => {
    const val = btn.dataset.geminiThinking || "";
    const active = curThinkDisp
      ? val === curThinkDisp || (val === "低" && /^low$/i.test(curThinkDisp)) || (val === "中" && /^med/i.test(curThinkDisp)) || (val === "高" && /^high$/i.test(curThinkDisp))
      : false;
    btn.classList.toggle("active", active);
  });

  els.geminiHeadlessToggleBtn.textContent = headlessOn ? "已开启" : "关闭";
  els.geminiHeadlessToggleBtn.classList.toggle("active", headlessOn);
  if (els.geminiPermSeg) {
    els.geminiPermSeg.querySelectorAll<HTMLButtonElement>("[data-gemini-perm]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.geminiPerm === permCode);
    });
  }
  els.geminiCloseBtn.classList.toggle("hidden", !geminiHealth.browserRunning);
  if (runningHeadless) {
    els.geminiLaunchBtn.textContent = "显示窗口";
    els.geminiLaunchBtn.title = "从后台静默切回可见窗口（用于重新登录或查看页面）";
  } else if (!geminiHealth.browserRunning && headlessOn) {
    els.geminiLaunchBtn.textContent = "静默启动";
    els.geminiLaunchBtn.title = "无窗口在后台启动专用 Gemini 浏览器（不占任务栏）";
  } else {
    els.geminiLaunchBtn.textContent = "打开窗口";
    els.geminiLaunchBtn.title = "启动或聚焦独立专用 Gemini 浏览器窗口（不影响日常浏览器）";
  }

  if (!geminiInputsHydrated || document.activeElement !== els.geminiCdpPortInput) {
    els.geminiCdpPortInput.value = String(geminiHealth.cdpPort || 9225);
  }
  geminiInputsHydrated = true;
  syncAdvancedDisclosure("geminiAdvancedDetails", Boolean(geminiHealth.lastError && /端口|port|cdp/i.test(geminiHealth.lastError)));
  updateRemoteOverviewStatus();
}

function syncRemoteMcpControls(): void {
  const rm = remoteMcpHealth;
  const dotCls = rm.emergencyStop
    ? "offline"
    : rm.localOnline && rm.publicOnline
      ? "online"
      : rm.localOnline
        ? "standby"
        : "offline";
  els.remoteMcpDot.className = `peer-dot ${dotCls}`;
  els.remoteMcpStatusInfo.textContent = rm.emergencyStop
    ? "已开启一键急停（拦截所有外部调用）"
    : rm.localOnline && rm.publicOnline
      ? `公网在线 · ${rm.mcpEndpoint}`
      : rm.localOnline
        ? `本地 :${rm.port} 已通，等待公网隧道（可在上方 Dot 点击「启动网关」）`
        : `本地 :${rm.port} 未启动（可在上方 Dot 点击「启动网关」一键拉起）`;

  els.remoteMcpEmergencyStopBtn.classList.toggle("active", rm.emergencyStop);
  els.remoteMcpEmergencyStopBtn.textContent = rm.emergencyStop ? "解除急停" : "一键急停";

  els.remoteMcpPairCode.textContent = rm.pairing.code || "------";
  const ttlSec = Math.max(0, rm.pairing.expiresInSec || 0);
  const ttlMin = Math.floor(ttlSec / 60);
  const ttlRem = ttlSec % 60;
  els.remoteMcpPairTtl.textContent =
    rm.pairing.lockedSec > 0
      ? `冷却 ${rm.pairing.lockedSec}s`
      : ttlSec > 0
        ? `剩余 ${ttlMin}m${ttlRem < 10 ? "0" : ""}${ttlRem}s`
        : "自动刷新中";

  els.remoteMcpPermSeg.querySelectorAll<HTMLButtonElement>("[data-remote-perm]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.remotePerm === rm.permissionLevel);
  });

  els.remoteMcpStrictApprovalBtn.classList.toggle("active", rm.strictApprovals);
  els.remoteMcpStrictApprovalBtn.textContent = rm.strictApprovals ? "开启" : "关闭";

  if (!remoteMcpInputsHydrated || document.activeElement !== els.remoteMcpPublicUrlInput) {
    els.remoteMcpPublicUrlInput.value = rm.publicUrl || "";
  }
  if (!remoteMcpInputsHydrated || document.activeElement !== els.remoteMcpDeskusePathInput) {
    els.remoteMcpDeskusePathInput.value = rm.deskuseExePath || "";
  }
  remoteMcpInputsHydrated = true;
  syncAdvancedDisclosure("remoteMcpAdvancedDetails", Boolean(!rm.publicUrl || (rm.localOnline && !rm.publicOnline)));
  updateRemoteOverviewStatus();

  els.remoteMcpClientsSummary.textContent = `已授权外部客户端：${rm.clientsCount} 个${rm.deskuseAvailable ? " · deskuse.exe 已接管" : ""}`;
  if (rm.clients.length > 0) {
    els.remoteMcpClientsList.classList.remove("hidden");
    els.remoteMcpClientsList.innerHTML = "";
    for (const cli of rm.clients) {
      const row = document.createElement("div");
      row.className = "remote-client-item";
      const meta = document.createElement("span");
      meta.className = "remote-client-meta";
      meta.textContent = `${cli.clientName} (${cli.clientId.slice(0, 12)}…) · ${cli.activeTokens} 个令牌`;
      const revBtn = document.createElement("button");
      revBtn.type = "button";
      revBtn.className = "icon-btn compact-btn danger-outline";
      revBtn.textContent = "撤销";
      revBtn.onclick = async () => {
        revBtn.disabled = true;
        try {
          const res = await callTool("collab_set_pipeline", {
            action: "remote_mcp_revoke_client",
            roomId: collabRoomId,
            clientId: cli.clientId,
          });
          if (res.remoteMcp) applyHealthBundle({ remoteMcp: res.remoteMcp });
          showTransientHint(`已撤销客户端：${cli.clientName}`, 2200);
        } catch (err) {
          showTransientHint(`撤销失败：${String(err)}`, 3000);
        } finally {
          revBtn.disabled = false;
        }
      };
      row.append(meta, revBtn);
      els.remoteMcpClientsList.appendChild(row);
    }
  } else {
    els.remoteMcpClientsList.classList.add("hidden");
    els.remoteMcpClientsList.innerHTML = "";
  }
}

let badgeRenderKey = "";
function updateTopBadges(): void {
  const effTarget = getEffectiveTarget();
  const activeCmd = getEffectiveCommander();
  // A single response can touch health, approvals, swarm and routing. Repaint
  // the combined state only when a displayed value has actually changed.
  const settingsOpen = !els.settingsModal.classList.contains("hidden");
  const signal = swarmRoomSignals.get(collabRoomId);
  const badgeKey = JSON.stringify([
    mode, collabRoomId, effTarget, activeCmd, dockAgents.size, settingsOpen,
    agEngine, agExecutor, agPermMode, agIdeConversationId, agHealth, effectiveAgTooltip(),
    claudeEngine, claudePermMode, claudeCliSessionId, claudeHealth, claudeModel, claudeEffort,
    activeClaudeTaskKind, hasPendingClaudeTask, hasActiveClaudeTask,
    codexHealth.ready, codexBridgeError, effectiveCodexTooltip(), activeTurnId, codexCliRunning, pendingApprovals.length,
    dotLiveRunning, geminiLiveRunning, geminiHealth,
    { ...dotHealth, expiresInSec:formatDotRemaining(dotHealth.expiresInSec) },
    settingsOpen ? remoteMcpHealth : [remoteMcpHealth.emergencyStop, remoteMcpHealth.localOnline, remoteMcpHealth.publicOnline],
    signal?.working.map(m => [m.vendor,m.name,m.role,m.activeStartedMs]),
    signal?.warnings.map(m => [m.vendor,m.name,m.quotaError,m.lastError]),
  ]);
  if (badgeKey === badgeRenderKey) return;
  badgeRenderKey = badgeKey;
  const isAgCommander = mode !== "rollout" && activeCmd === "antigravity";
  const isClaudeCommander = mode !== "rollout" && activeCmd === "claude";
  const isCodexCommander = mode !== "rollout" && activeCmd === "codex";
  const isAgExecRole = !isAgCommander && (agExecutor === "antigravity" || agPermMode === "full_access");
  const isClaudeExecRole =
    !isClaudeCommander &&
    (claudePermMode === "full_access" ||
      activeClaudeTaskKind === "implement" ||
      agExecutor === "claude");
  const canClickSwap = mode !== "rollout";

  // Antigravity Commander/Executor badge (shown in collab, Claude solo, and Codex solo)
  const showAgTop = mode !== "rollout";
  els.agTopBadge.classList.toggle("hidden", !showAgTop);
  {
    let agTone: BadgeTone = "ready";
    const agRoleVerb = isAgCommander ? "指挥中" : isAgExecRole ? "执行中" : "协同中";
    const agIdleRole = getAgentRoleShort("antigravity");
    const agCrown = isAgCommander ? "👑 " : "";
    let agShort = `${agCrown}Antigravity · ${agIdleRole}`;
    let agTitle = effectiveAgTooltip();
    if (agEngine === "ide_chat") {
      if (agHealth.running) {
        agTone = "running";
        agShort = `${agCrown}AG (IDE) ${agRoleVerb}`;
        agTitle = `左侧 IDE 对话正在${agRoleVerb}\n${effectiveAgTooltip()}`;
      } else if (agIdeConversationId) {
        agTone = "ready";
        agShort = `${agCrown}AG (IDE) · ${agIdleRole}`;
        agTitle = `已联动左侧 IDE 对话（${agIdleRole}）\n${effectiveAgTooltip()}`;
      } else {
        agTone = "warn";
        agShort = `${agCrown}AG (IDE) 未绑定`;
        agTitle = "请在设置中选择要同步的左侧 IDE 对话";
      }
    } else if (agHealth.running) {
      agTone = "running";
      agShort = `${agCrown}Antigravity ${agRoleVerb}`;
      agTitle = `Antigravity 正在${agRoleVerb}\n${effectiveAgTooltip()}`;
    } else if (!agHealth.ready) {
      agTone = "offline";
      agShort = `${agCrown}Antigravity 未就绪`;
      agTitle = "未找到 agy.exe，请检查 Antigravity CLI 安装";
    }
    const agExtra = canClickSwap ? (isAgCommander ? "clickable is-commander" : "clickable") : "";
    if (canClickSwap) {
      agTitle += `\n角色：${isAgCommander ? "👑 当前总指挥" : agIdleRole}${effTarget === "antigravity" ? " · 默认发送端" : ""}\n左键：切换默认发送对象（在右侧立绘或设置中可切总指挥）`;
    }
    if (showAgTop) setBadge(els.agTopBadge, els.agTopText, agTone, agShort, agTitle, agExtra);
    setDockAgentStatus("antigravity", agTone, agIdleRole, isAgCommander, agShort);
  }

  // Claude badge (shown in collab and Claude single-client modes)
  const showClaudeTop = mode === "collab" || mode === "claude";
  els.claudeTopBadge.classList.toggle("hidden", !showClaudeTop);
  let claudeTone: BadgeTone = "offline";
  const clCrown = isClaudeCommander ? "👑 " : "";
  let claudeShort = `${clCrown}Claude 未就绪`;
  let claudeTitle = "Claude Desktop 未启动，请通过桌面『Claude 安全联网』打开";
  let claudeSessionLabel = "未启动（请通过『Claude 安全联网』打开）";
  const isClaudeCli = claudeEngine === "cli";
  const isClaudeRunning = Boolean(hasActiveClaudeTask || claudeHealth.running);
  const claudeRunVerb = isClaudeCommander ? "指挥中" : isClaudeExecRole ? "执行中" : "规划中";
  const claudeIdleRole = getAgentRoleShort("claude");

  if (isClaudeCli) {
    const g = claudeHealth.guard || null;
    const wfpTag = g?.wfpLocked ? " · WFP已锁" : "";
    const sessTag = claudeCliSessionId || claudeHealth.sessionId ? ` · ${(claudeCliSessionId || claudeHealth.sessionId || "").slice(0, 8)}` : "";
    const permTag = claudePermMode === "full_access" ? "全权限" : "只读";
    if (isClaudeRunning) {
      claudeTone = "running";
      claudeShort = `${clCrown}Claude (CLI) ${claudeRunVerb}`;
      claudeTitle = `Claude Code CLI 正在隔离后台${claudeRunVerb} (${permTag}${wfpTag})`;
      claudeSessionLabel = `隔离${claudeRunVerb} (${permTag})${sessTag}`;
    } else if (claudeHealth.binaryInstalled === false) {
      claudeTone = "offline";
      claudeShort = `${clCrown}Claude (CLI) 未安装`;
      claudeTitle = "未检测到 claude.exe，请先安装原生 Claude Code CLI";
      claudeSessionLabel = "未检测到 claude.exe";
    } else if (g && g.ready === false) {
      claudeTone = "warn";
      claudeShort = `${clCrown}Claude (CLI) 隔离拦截`;
      claudeTitle = `Fail-Closed 网络隔离拦截：${g.reason || "安全网关未就绪"}`;
      claudeSessionLabel = `网关拦截：${g.reason || "请先启动『Claude 安全联网』"}`;
    } else {
      claudeTone = "ready";
      claudeShort = `${clCrown}Claude (CLI) · ${claudeIdleRole}`;
      const gwInfo = g?.isolated ? `安全网关 ${g.proxy || "127.0.0.1:27894"}${wfpTag}` : "直连模式";
      claudeTitle = `Claude Code CLI 后台就绪（${claudeIdleRole}）· ${gwInfo} · ${permTag}${sessTag}`;
      claudeSessionLabel = `CLI 就绪 · ${g?.isolated ? "安全网关已锁定" : "直连"}${wfpTag}${sessTag}`;
    }
  } else if (isClaudeRunning) {
    claudeTone = "running";
    claudeShort = `${clCrown}Claude ${claudeRunVerb}`;
    claudeTitle = `Claude Desktop 正在${claudeRunVerb}`;
    claudeSessionLabel = `${claudeRunVerb} · ${claudeHealth.title || "Claude"}`;
  } else if (hasPendingClaudeTask) {
    claudeTone = "warn";
    claudeShort = `${clCrown}Claude 待接单`;
    claudeTitle = "任务已入队等待 Claude Desktop 领取（若已完成或卡住可点底部「中断」清理队列）";
    claudeSessionLabel = `待接单 · ${claudeHealth.title || "Claude"}`;
  } else if (!claudeHealth.online) {
    claudeTone = "offline";
    claudeShort = `${clCrown}Claude 未就绪`;
  } else if (claudeHealth.windowState === "tray" && !claudeHealth.standingBy) {
    claudeTone = "warn";
    claudeShort = `${clCrown}Claude 托盘中`;
    claudeTitle = "Claude 正在系统托盘后台运行，点『唤起窗口』或右下角托盘图标可恢复";
    claudeSessionLabel = "后台托盘中（窗口已隐藏）";
  } else {
    claudeTone = "ready";
    claudeShort = `${clCrown}Claude · ${claudeIdleRole}`;
    const modelMeta = [claudeHealth.activeModel || claudeModel, claudeHealth.activeEffort || claudeEffort]
      .filter(Boolean)
      .join(" · ");
    claudeTitle = claudeHealth.standingBy
      ? `Claude 待命循环在线（${claudeIdleRole}）${modelMeta ? ` · ${modelMeta}` : ""}`
      : `Claude 已连接（${claudeIdleRole}）· ${modelMeta || claudeHealth.title || "Claude"}`;
    claudeSessionLabel = claudeHealth.standingBy
      ? `在线 · 待命循环中${modelMeta ? ` (${modelMeta})` : ""}`
      : `在线 · ${modelMeta || claudeHealth.title || "Claude"}`;
  }

  if (showClaudeTop) {
    const clExtra = canClickSwap ? (isClaudeCommander ? "clickable is-commander" : "clickable") : "";
    const clTip = canClickSwap
      ? `${claudeTitle}\n角色：${isClaudeCommander ? "👑 当前总指挥" : claudeIdleRole}${effTarget === "claude" ? " · 默认发送端" : ""}\n左键：切换默认发送对象（在右侧立绘或设置中可切总指挥）`
      : claudeTitle;
    setBadge(els.claudeTopBadge, els.claudeTopText, claudeTone, claudeShort, clTip, clExtra);
  }
  els.claudeSessionDot.className = `peer-dot ${claudeTone}`;
  els.claudeSessionInfo.textContent = claudeSessionLabel;
  els.claudeSessionInfo.title = claudeTitle;
  setDockAgentStatus("claude", claudeTone, claudeIdleRole, isClaudeCommander, claudeShort);

  // Codex badge (hidden in Claude single-client mode)
  const showCodexTop = mode !== "claude";
  els.codexTopBadge.classList.toggle("hidden", !showCodexTop);
  {
    const codexIdleRole = getAgentRoleShort("codex");
    const codexRunVerb = isCodexCommander ? "指挥中" : "执行中";
    const cxCrown = isCodexCommander ? "👑 " : "";
    let codexTone: BadgeTone = "ready";
    let codexShort = `${cxCrown}Codex · ${codexIdleRole}`;
    let codexTitle = effectiveCodexTooltip();

    if (pendingApprovals.length > 0) {
      codexTone = "warn";
      codexShort = `${cxCrown}Codex 待确认 (${pendingApprovals.length})`;
      codexTitle = "Codex 有待审批操作";
    } else if (activeTurnId || codexCliRunning) {
      codexTone = "running";
      codexShort = `${cxCrown}Codex ${codexRunVerb}`;
      codexTitle = `Codex 正在${codexRunVerb}\n${effectiveCodexTooltip()}`;
    } else if (!codexHealth.ready || codexBridgeError) {
      codexTone = "offline";
      codexShort = `${cxCrown}Codex 未就绪`;
      codexTitle = "Codex 桥接未连接或发生异常";
    } else {
      codexTone = "ready";
      codexShort = `${cxCrown}Codex · ${codexIdleRole}`;
    }

    const cxExtra = canClickSwap ? (isCodexCommander ? "clickable is-commander" : "clickable") : "";
    if (canClickSwap) {
      codexTitle += `\n角色：${isCodexCommander ? "👑 当前总指挥" : codexIdleRole}${effTarget === "codex" ? " · 默认发送端" : ""}\n左键：切换默认发送对象（在右侧立绘或设置中可切总指挥）`;
    }
    if (showCodexTop) {
      setBadge(els.codexTopBadge, els.codexTopText, codexTone, codexShort, codexTitle, cxExtra);
      els.codexTopBadge.disabled = !canClickSwap;
    }
    const cxDockTone = activeTurnId || codexCliRunning ? "running" : codexTone;
    setDockAgentStatus("codex", cxDockTone, codexIdleRole, isCodexCommander, codexShort);
  }
  syncDotBridgeControls();
  syncGeminiWebControls();
  if (settingsOpen) syncRemoteMcpControls();
  updateSwarmTopBadges();
  els.liveBar.classList.toggle("active", Boolean(activeTurnId || isClaudeRunning || agHealth.running || dotHealth.running || dotLiveRunning || geminiHealth.running || geminiLiveRunning));
}

function swarmVendorSignal(key: PersonaKey) {
  const signal = mode === "rollout" ? undefined : swarmRoomSignals.get(collabRoomId);
  return {
    working: signal?.working.filter(m => m.vendor === key) ?? [],
    warnings: signal?.warnings.filter(m => m.vendor === key) ?? [],
  };
}

function updateSwarmTopBadges(): void {
  const badges = [
    ["antigravity", "AG", "AG", els.agTopBadge, els.agTopText, els.agTimerLabel],
    ["claude", "Claude", "CL", els.claudeTopBadge, els.claudeTopText, els.claudeTimerLabel],
    ["codex", "Codex", "CX", els.codexTopBadge, els.codexTopText, els.timerLabel],
  ] as const;
  const activeCmd = getEffectiveCommander();
  for (const [vendor, label, short, badge, text, timer] of badges) {
    const { working, warnings } = swarmVendorSignal(vendor);
    const isCmd = mode !== "rollout" && vendor === activeCmd;
    badge.classList.toggle("sw-service-running", working.length > 0);
    badge.classList.toggle("sw-service-warning", warnings.length > 0);
    const mini = badge.querySelector(".service-mini-label");
    if (mini) mini.textContent = (isCmd ? "👑" : "") + short + (working.length ? " ×" + working.length : "");
    if (working.length || warnings.length) {
      const baseTip = badge.title.split("\n左键：")[0];
      badge.classList.remove("ready","offline","warn","running");
      badge.classList.add(working.length ? "running" : "warn","clickable");
      if (isCmd) badge.classList.add("is-commander");
      badge.classList.remove("hidden");
      badge.disabled = false;
      const reviewOnly = working.length === 1 && working[0].role === "verifier";
      const crownPrefix = isCmd ? "👑 " : "";
      text.textContent = crownPrefix + label + (reviewOnly ? " 验收中" : working.length ? " 蜂群 ×" + working.length : " 蜂群告警");
      badge.setAttribute("aria-label", text.textContent + (warnings.length ? "，" + warnings.length + " 项告警" : "") + "，左键切换默认发送对象，右键查看蜂群成员");
      badge.title = [
        isCmd ? "👑 当前总指挥（蜂群 @coordinator）" : "",
        working.length ? "运行中 · " + working.map(m => "@" + m.name).join("、") : "",
        ...warnings.map(m => "@" + m.name + " · " + (m.quotaError || m.lastError)),
        "左键：切换默认发送对象 · 右键：查看蜂群成员", baseTip,
      ].filter(Boolean).join("\n");
      const dockAgent = dockAgents.get(vendor);
      if (dockAgent) {
        setDockAgentStatus(vendor, working.length ? "running" : "warn", getAgentRoleShort(vendor),
          isCmd, badge.title);
      }
    }
    if (working.length) {
      const start = earliestStart(working);
      timer.classList.toggle("wx-live-dur", start > 0);
      timer.classList.toggle("sw-mem-time", start > 0);
      if (start > 0) timer.dataset.liveStartMs = String(start);
      else delete timer.dataset.liveStartMs;
      timer.textContent = start > 0 ? swarmElapsed(Date.now() - start) : "";
    } else {
      if (timer.dataset.liveStartMs) timer.textContent = "";
      delete timer.dataset.liveStartMs;
      timer.classList.remove("wx-live-dur","sw-mem-time");
    }
  }
}

function cacheSwarmRoomSignal(roomId: string, raw: unknown): void {
  if (!Array.isArray(raw)) return;
  const members = raw as SwarmMember[];
  const working = swarmWorking(members);
  swarmRoomSignals.set(roomId, { working, warnings: members.filter(m => hasMemberWarning(m)), start: earliestStart(working) });
  swarmRoomPolls.set(roomId, Date.now());
}

function pruneExpiredSwarmWarnings(): void {
  const now = Date.now();
  let changed = false;
  for (const [, sig] of swarmRoomSignals) {
    if (!sig.warnings.length) continue;
    const stillActive = sig.warnings.filter(m => hasMemberWarning(m, now));
    if (stillActive.length !== sig.warnings.length) {
      sig.warnings = stillActive;
      changed = true;
    }
  }
  if (changed) {
    updateTopBadges();
    swarmUi?.refreshWarnings();
  }
}

async function pollInactiveSwarmRooms(): Promise<void> {
  if (swarmRoomPollInFlight || mode === "rollout") return;
  const now = Date.now();
  const due = getOpenRooms().filter(room => room.id !== collabRoomId &&
    (room.swarmEnabled || swarmRoomSignals.get(room.id)?.working.length) && now - (swarmRoomPolls.get(room.id) || 0) >= 4200);
  if (!due.length) return;
  due.sort((a,b) => (swarmRoomPolls.get(a.id) || 0) - (swarmRoomPolls.get(b.id) || 0));
  swarmRoomPollInFlight = true;
  // Active room data already rides on the normal poll. Keep background tab reads bounded.
  try {
    await Promise.allSettled(due.slice(0,2).map(async room => {
      swarmRoomPolls.set(room.id, now);
      const state = await callTool("hub_swarm", { action:"status", roomId:room.id });
      if (room.id !== collabRoomId && rooms.some(r => r.id === room.id) && state.roomId === room.id) {
        cacheSwarmRoomSignal(room.id, state.members);
      }
    }));
    renderTabBar();
  } finally {
    swarmRoomPollInFlight = false;
  }
}

function applyHealthBundle(health: unknown): void {
  if (!health || typeof health !== "object") return;
  const h = health as Record<string, unknown>;
  if (h.antigravity && typeof h.antigravity === "object") {
    const a = h.antigravity as Record<string, unknown>;
    agHealth = {
      ready: a.ready !== false,
      connected: Boolean(a.connected),
      running: Boolean(a.running),
      activeTaskId: typeof a.activeTaskId === "string" ? a.activeTaskId : null,
      activeStartedAtMs: typeof a.activeStartedAtMs === "number" ? a.activeStartedAtMs : null,
      engine: typeof a.engine === "string" ? a.engine : agEngine,
      ideConversationId: typeof a.ideConversationId === "string" ? a.ideConversationId : agIdeConversationId,
      ideTitle: typeof a.ideTitle === "string" ? a.ideTitle : "",
      model: typeof a.model === "string" && a.model ? a.model : agModel || DEFAULT_AG_MODEL,
      effort: typeof a.effort === "string" ? a.effort : agEffort,
      conversationId: typeof a.conversationId === "string" ? a.conversationId : agConversationId,
      permMode: typeof a.permMode === "string" ? a.permMode : agPermMode,
      orchestrateMode: typeof a.orchestrateMode === "string" ? a.orchestrateMode : agOrchestrateMode,
      canCreateIdeConversation:
        typeof a.canCreateIdeConversation === "boolean"
          ? a.canCreateIdeConversation
          : agHealth.canCreateIdeConversation,
    };
  }
  if (h.claude && typeof h.claude === "object") {
    const c = h.claude as Record<string, unknown>;
    claudeHealth = {
      online: Boolean(c.online),
      windowState: typeof c.windowState === "string" ? c.windowState : "offline",
      title: typeof c.title === "string" ? c.title : "",
      standingBy: Boolean(c.standingBy),
      pid: typeof c.pid === "number" ? c.pid : 0,
      activeModel: typeof c.activeModel === "string" ? c.activeModel : "",
      activeEffort: typeof c.activeEffort === "string" ? c.activeEffort : "",
      engine: typeof c.engine === "string" ? c.engine : claudeEngine,
      permMode: typeof c.permMode === "string" ? c.permMode : claudePermMode,
      running: Boolean(c.running),
      activeTaskId: typeof c.activeTaskId === "string" ? c.activeTaskId : null,
      activeStartedAtMs: typeof c.activeStartedAtMs === "number" ? c.activeStartedAtMs : null,
      binaryInstalled: typeof c.binaryInstalled === "boolean" ? c.binaryInstalled : undefined,
      sessionId: typeof c.sessionId === "string" ? c.sessionId : "",
      guard: c.guard && typeof c.guard === "object" ? (c.guard as ClaudeGuardStatus) : null,
    };
  }
  if (h.codex && typeof h.codex === "object") {
    const x = h.codex as Record<string, unknown>;
    codexHealth = {
      ready: Boolean(x.ready),
      connected: Boolean(x.connected),
      activeTurns: typeof x.activeTurns === "number" ? x.activeTurns : 0,
    };
  }
  if (h.dot && typeof h.dot === "object") {
    const d = h.dot as Record<string, unknown>;
    dotHealth = {
      enabled: d.enabled !== false,
      configured: Boolean(d.configured),
      online: Boolean(d.online),
      localOnline: d.localOnline !== undefined ? Boolean(d.localOnline) : Boolean(d.online),
      publicOnline: d.publicOnline !== undefined ? Boolean(d.publicOnline) : Boolean(d.online),
      publicChecked: Boolean(d.publicChecked),
      publicError: typeof d.publicError === "string" ? d.publicError : "",
      tunnelStatus: typeof d.tunnelStatus === "string" ? d.tunnelStatus : (d.online ? "ok" : "local_down"),
      subscribed: Boolean(d.subscribed),
      ready: Boolean(d.ready),
      running: Boolean(d.running),
      activeTaskId: typeof d.activeTaskId === "string" ? d.activeTaskId : null,
      activeStartedAtMs: typeof d.activeStartedAtMs === "number" ? d.activeStartedAtMs : null,
      bridgeUrl: typeof d.bridgeUrl === "string" && d.bridgeUrl ? d.bridgeUrl : dotHealth.bridgeUrl,
      publicUrl: typeof d.publicUrl === "string" ? d.publicUrl : dotHealth.publicUrl,
      channel: typeof d.channel === "string" && d.channel ? d.channel : dotHealth.channel,
      subscriptionsCount: typeof d.subscriptionsCount === "number" ? d.subscriptionsCount : 0,
      expiresAt: typeof d.expiresAt === "string" ? d.expiresAt : "",
      expiresInSec: typeof d.expiresInSec === "number" ? d.expiresInSec : 0,
      expiringSoon: Boolean(d.expiringSoon),
      autoRenewEnabled: d.autoRenewEnabled !== false,
      autoWakeCommander: d.autoWakeCommander !== false,
      autostartEnabled: Boolean(d.autostartEnabled),
      lastError: typeof d.lastError === "string" ? d.lastError : "",
      subscriptionPrompt: typeof d.subscriptionPrompt === "string" ? d.subscriptionPrompt : dotHealth.subscriptionPrompt,
      gatewayScriptExists: Boolean(d.gatewayScriptExists),
    };
  }
  if (h.gemini && typeof h.gemini === "object") {
    const g = h.gemini as Record<string, unknown>;
    const rawModels = Array.isArray(g.availableModels) ? (g.availableModels as GeminiModelOption[]) : geminiHealth.availableModels || [];
    const rawThinking = Array.isArray(g.availableThinkingLevels) ? (g.availableThinkingLevels as GeminiModelOption[]) : geminiHealth.availableThinkingLevels || [];
    geminiHealth = {
      enabled: g.enabled !== false,
      configured: Boolean(g.configured),
      browserRunning: Boolean(g.browserRunning),
      headlessMode: typeof g.headlessMode === "boolean" ? g.headlessMode : Boolean(geminiHealth.headlessMode),
      runningHeadless: typeof g.runningHeadless === "boolean" ? g.runningHeadless : Boolean(geminiHealth.runningHeadless),
      tabOpen: Boolean(g.tabOpen),
      loggedIn: Boolean(g.loggedIn),
      ready: Boolean(g.ready),
      running: Boolean(g.running),
      activeTaskId: typeof g.activeTaskId === "string" ? g.activeTaskId : null,
      activeStartedAtMs: typeof g.activeStartedAtMs === "number" ? g.activeStartedAtMs : null,
      cdpPort: typeof g.cdpPort === "number" && g.cdpPort > 0 ? g.cdpPort : geminiHealth.cdpPort,
      profileDir: typeof g.profileDir === "string" ? g.profileDir : geminiHealth.profileDir,
      browserAvailable: Boolean(g.browserAvailable),
      tabUrl: typeof g.tabUrl === "string" ? g.tabUrl : "",
      tabTitle: typeof g.tabTitle === "string" ? g.tabTitle : "",
      lastError: typeof g.lastError === "string" ? g.lastError : "",
      model: typeof g.model === "string" ? g.model : (geminiHealth.model || ""),
      thinkingLevel: typeof g.thinkingLevel === "string" ? g.thinkingLevel : (geminiHealth.thinkingLevel || ""),
      activeModel: typeof g.activeModel === "string" ? g.activeModel : (geminiHealth.activeModel || ""),
      activeThinkingLevel: typeof g.activeThinkingLevel === "string" ? g.activeThinkingLevel : (geminiHealth.activeThinkingLevel || ""),
      availableModels: rawModels,
      availableThinkingLevels: rawThinking,
      workspacePermission:
        g.workspacePermission === "chat_only" || g.workspacePermission === "read_only" || g.workspacePermission === "read_write"
          ? g.workspacePermission
          : (geminiHealth.workspacePermission || "read_write"),
    };
  }
  if (h.remoteMcp && typeof h.remoteMcp === "object") {
    const r = h.remoteMcp as Record<string, unknown>;
    const pr = (r.pairing && typeof r.pairing === "object" ? r.pairing : {}) as Record<string, unknown>;
    const pLvl = String(r.permissionLevel || remoteMcpHealth.permissionLevel);
    remoteMcpHealth = {
      enabled: r.enabled !== false,
      ready: Boolean(r.ready),
      localOnline: Boolean(r.localOnline),
      localError: typeof r.localError === "string" ? r.localError : "",
      publicOnline: Boolean(r.publicOnline),
      publicError: typeof r.publicError === "string" ? r.publicError : "",
      publicUrl: typeof r.publicUrl === "string" && r.publicUrl ? r.publicUrl : remoteMcpHealth.publicUrl,
      mcpEndpoint: typeof r.mcpEndpoint === "string" && r.mcpEndpoint ? r.mcpEndpoint : `${remoteMcpHealth.publicUrl}/mcp`,
      port: typeof r.port === "number" && r.port > 0 ? r.port : remoteMcpHealth.port,
      permissionLevel:
        pLvl === "collab_only" || pLvl === "collab_readonly" || pLvl === "collab_workspace" || pLvl === "full_computer_use"
          ? pLvl
          : remoteMcpHealth.permissionLevel,
      strictApprovals: r.strictApprovals !== false,
      emergencyStop: Boolean(r.emergencyStop),
      deskuseExePath: typeof r.deskuseExePath === "string" ? r.deskuseExePath : remoteMcpHealth.deskuseExePath,
      deskuseAvailable: Boolean(r.deskuseAvailable),
      pairing: {
        code: typeof pr.code === "string" ? pr.code : remoteMcpHealth.pairing.code,
        expiresInSec: typeof pr.expiresInSec === "number" ? pr.expiresInSec : 0,
        failedAttempts: typeof pr.failedAttempts === "number" ? pr.failedAttempts : 0,
        lockedSec: typeof pr.lockedSec === "number" ? pr.lockedSec : 0,
      },
      clients: Array.isArray(r.clients) ? (r.clients as RemoteMcpClientInfo[]) : [],
      clientsCount: typeof r.clientsCount === "number" ? r.clientsCount : 0,
    };
  }
  updateTopBadges();
  updateProgressStrip();
}

function syncDialogLayers(): void {
  const personaOpen = !els.personaModal.classList.contains("hidden");
  const settingsOpen = !els.settingsModal.classList.contains("hidden");
  const previewOpen = dialogOpeners.has(els.imgLightboxModal);
  els.personaModal.inert = previewOpen;
  els.settingsModal.inert = personaOpen || previewOpen;
  els.appShell.inert = settingsOpen || personaOpen || previewOpen;
}

function openFocusedDialog(dialog: HTMLElement, opener: HTMLElement, initialFocus: HTMLElement): void {
  if (!dialog.classList.contains("hidden")) return;
  dialogOpeners.set(dialog, opener);
  dialog.classList.remove("hidden");
  syncDialogLayers();
  initialFocus.focus();
}

function closeFocusedDialog(dialog: HTMLElement): void {
  if (dialog.classList.contains("hidden")) return;
  dialog.classList.add("hidden");
  let opener = dialogOpeners.get(dialog);
  dialogOpeners.delete(dialog);
  syncDialogLayers();
  const key = opener?.dataset.dialogTrigger;
  if (key && !opener?.getClientRects().length) {
    // Polling can replace the feed and recreate the button that opened the dialog.
    const candidates = els.appShell.querySelectorAll<HTMLElement>(`[data-dialog-trigger="${CSS.escape(key)}"]`);
    opener = Array.from(candidates).find((el) => el.getClientRects().length > 0);
  }
  const fallback = !els.personaModal.classList.contains("hidden") ? els.closePersonaModalBtn
    : !els.settingsModal.classList.contains("hidden") ? els.closeSettingsBtn : els.openSettingsBtn;
  const focusTarget = opener?.isConnected && opener.getClientRects().length &&
    !opener.closest("[inert]") && !opener.matches(":disabled") ? opener : fallback;
  focusTarget.focus({ preventScroll: true });
}

function trapDialogTab(ev: KeyboardEvent): void {
  if (ev.key !== "Tab" || !(ev.currentTarget instanceof HTMLElement)) return;
  const focusable = [...ev.currentTarget.querySelectorAll<HTMLElement>(
    "button, input, select, textarea, a[href], [tabindex]"
  )].filter((el) => el.tabIndex >= 0 && !el.matches(":disabled") && el.getClientRects().length > 0);
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  if (first && last && document.activeElement === (ev.shiftKey ? first : last)) {
    ev.preventDefault();
    (ev.shiftKey ? last : first).focus();
  }
}

function openSettings(opener: HTMLElement): void {
  badgeRenderKey = "";
  syncSettingsControls();
  syncRemoteMcpControls();
  openFocusedDialog(els.settingsModal, opener, els.closeSettingsBtn);
  void refreshPluginServiceInfo();
  void refreshStandaloneAndAccounts();
}

function closeSettings(): void {
  cancelRoomConfirmations();
  closeFocusedDialog(els.settingsModal);
  els.newThreadDrawer.classList.remove("open");
  els.newRoomDrawer.classList.remove("open");
  els.renameRoomDrawer.classList.remove("open");
}

function effectiveAgModelLabel(): string {
  const id = (agEngine === "ide_chat" ? agHealth.model : agModel) || DEFAULT_AG_MODEL;
  const found = agModels.find((m) => m.id === id);
  const full = found ? found.displayName : id;
  return full.replace(/^Gemini 4\s+/i, "").replace(/^Claude\s+/i, "");
}

function shortenTipText(raw: string, maxLen = 24): string {
  const clean = (raw || "").replace(/\s+/g, " ").trim();
  if (clean.length <= maxLen) return clean;
  return `${clean.slice(0, maxLen - 1)}…`;
}

function effectiveAgTooltip(): string {
  if (agEngine === "ide_chat") {
    const bound = ideConversations.find((c) => c.conversationId === agIdeConversationId);
    const rawTitle = bound?.title || agHealth.ideTitle || (agIdeConversationId ? agIdeConversationId.slice(0, 8) : "未绑定");
    const mName = agHealth.model ? ` · ${effectiveAgModelLabel()}` : "";
    return `AG (IDE)${mName}\n对话：${shortenTipText(rawTitle, 24)}`;
  }
  const id = agModel || DEFAULT_AG_MODEL;
  const found = agModels.find((m) => m.id === id);
  const name = found ? found.displayName : id;
  const perm = agPermMode === "full_access" ? "全权限" : "只读指挥";
  const orch = dispatchPolicyNames[currentDispatchPolicy()];
  return `AG (CLI) · ${name}${agEffort ? ` (${agEffort})` : ""}\n模式：${orch} · ${perm}`;
}

// Room polls often refresh the same models and blueprint several times. Only
// rebuild an option list if its contents actually changed, including custom ids.
function syncSelectChoices(
  select: HTMLSelectElement,
  choices: ReadonlyArray<{ id: string; label: string }>,
  value: string,
  customLabel = value
): void {
  const items = value && !choices.some(item => item.id === value)
    ? [...choices, { id: value, label: customLabel }]
    : choices;
  const options = select.options;
  if (options.length !== items.length || items.some(({ id, label }, i) =>
    options[i].value !== id || options[i].textContent !== label)) {
    select.replaceChildren(...items.map(({ id, label }) => new Option(label, id)));
  }
  if (select.value !== value || (value === "" && select.selectedIndex < 0 && items.length)) select.value = value;
}

function populateAgModelSelect(): void {
  const list = agModels.length ? agModels : FALLBACK_AG_MODELS;
  syncSelectChoices(els.agModelSelect, list.map(m => ({
    id: m.id, label: m.displayName === m.id ? m.id : `${m.displayName} (${m.id})`,
  })), agModel || DEFAULT_AG_MODEL);
  els.agEffortSelect.value = agEffort;
  refreshBlueprintModelSelects();
}

function populateAgSessionSelect(): void {
  els.agSessionSelect.innerHTML = "";
  if (agEngine === "ide_chat") {
    const emptyOpt = document.createElement("option");
    emptyOpt.value = "";
    emptyOpt.textContent = "（未绑定 · 选择左侧 IDE 本地对话）";
    els.agSessionSelect.appendChild(emptyOpt);

    for (const c of ideConversations) {
      const opt = document.createElement("option");
      opt.value = c.conversationId;
      const runMark = c.running ? "● " : "";
      const lbl = (c.title || c.conversationId.slice(0, 12)).slice(0, 34);
      opt.textContent = `${runMark}${lbl} · ${c.conversationId.slice(0, 8)}`;
      els.agSessionSelect.appendChild(opt);
    }
    if (agIdeConversationId && !ideConversations.some((c) => c.conversationId === agIdeConversationId)) {
      const curOpt = document.createElement("option");
      curOpt.value = agIdeConversationId;
      curOpt.textContent = `当前绑定 · ${agIdeConversationId.slice(0, 8)}`;
      els.agSessionSelect.appendChild(curOpt);
    }
    els.agSessionSelect.value = agIdeConversationId || "";
    return;
  }

  const freshOpt = document.createElement("option");
  freshOpt.value = "";
  freshOpt.textContent = agConversationId ? "（新建空白会话）" : "新会话（发消息自动创建）";
  els.agSessionSelect.appendChild(freshOpt);

  for (const s of agSessions) {
    const opt = document.createElement("option");
    opt.value = s.conversationId;
    const lbl = s.title || s.conversationId.slice(0, 12);
    const shortId = s.conversationId.slice(0, 8);
    opt.textContent = `${lbl} · ${shortId}`;
    els.agSessionSelect.appendChild(opt);
  }
  if (agConversationId && !agSessions.some((s) => s.conversationId === agConversationId)) {
    const curOpt = document.createElement("option");
    curOpt.value = agConversationId;
    curOpt.textContent = `当前会话 · ${agConversationId.slice(0, 8)}`;
    els.agSessionSelect.appendChild(curOpt);
  }
  els.agSessionSelect.value = agConversationId || "";
}

function effectiveClaudeModelLabel(): string {
  return claudeModel || claudeHealth.activeModel || "Sonnet 5.5";
}

function effectiveClaudeTooltip(): string {
  const m = claudeModel || claudeHealth.activeModel || "窗口当前";
  const e = claudeEffort || claudeHealth.activeEffort || "默认";
  return `Claude · 模型: ${m} · 思考: ${e}`;
}

function effectiveCodexModelLabel(): string {
  const activeId = codexModel || configDefaults.model || String(currentThreadMeta.model || "");
  if (!activeId) return "默认模型";
  const found = codexModels.find((m) => m.id === activeId);
  return found ? found.displayName : activeId;
}

function effectiveCodexTooltip(): string {
  const modelId = codexModel || configDefaults.model || String(currentThreadMeta.model || "默认");
  const effort = codexEffort || configDefaults.effort || "默认";
  return `Codex · 模型: ${modelId} · 推理: ${effort}`;
}

function syncClaudeSelectOptions(): void {
  const isCli = claudeEngine === "cli";
  const modelOptions: Array<[string, string]> = isCli
    ? [
        ["", "默认 (跟随 CLI 配置)"],
        ["sonnet", "Claude Sonnet (最新)"],
        ["opus", "Claude Opus (最新)"],
        ["haiku", "Claude Haiku (最新)"],
      ]
    : [
        [
          "",
          claudeHealth.activeModel ? `跟随窗口当前 (${claudeHealth.activeModel})` : "跟随窗口当前",
        ],
        ["Sonnet 5.5", "Claude Sonnet 5.5"],
        ["Opus 5.5", "Claude Opus 5.5"],
        ["Haiku 4.5", "Claude Haiku 4.5"],
      ];
  syncSelectChoices(els.claudeModelSelect, modelOptions.map(([id, label]) => ({ id, label })),
    claudeModel, claudeModel.toLowerCase().startsWith("claude") ? claudeModel : `Claude ${claudeModel}`);

  const effortOptions: Array<[string, string]> = isCli
    ? [
        ["", "默认 (跟随 CLI 配置)"],
        ["low", "low · 轻量"],
        ["medium", "medium · 均衡"],
        ["high", "high · 深度"],
        ["xhigh", "xhigh · 超高"],
        ["max", "max · 极限"],
      ]
    : [
        [
          "",
          claudeHealth.activeEffort ? `跟随窗口当前 (${claudeHealth.activeEffort})` : "跟随窗口当前",
        ],
        ["Off", "Off · 关闭"],
        ["Low", "Low · 轻量"],
        ["Medium", "Medium · 均衡"],
        ["High", "High · 深度"],
      ];
  syncSelectChoices(els.claudeEffortSelect, effortOptions.map(([id, label]) => ({ id, label })), claudeEffort);
}

function populateRoomSelect(): void {
  const list = rooms.length ? rooms : [{ id: collabRoomId, name: "默认协同频道" }];
  els.roomSelect.innerHTML = "";
  for (const r of list) {
    const opt = document.createElement("option");
    opt.value = r.id;
    opt.textContent = r.name || r.id;
    els.roomSelect.appendChild(opt);
  }
  if (list.some((r) => r.id === collabRoomId)) {
    els.roomSelect.value = collabRoomId;
  }
}

function populateEffortSelect(): void {
  const selectedModelObj = codexModels.find((m) => m.id === codexModel);
  const efforts = selectedModelObj?.efforts?.length
    ? selectedModelObj.efforts
    : ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"];

  const defaultHint = selectedModelObj?.defaultEffort || configDefaults.effort || "";
  syncSelectChoices(els.codexEffortSelect, [
    { id: "", label: defaultHint ? `跟随默认 (${defaultHint})` : "跟随默认配置" },
    ...efforts.map(id => ({ id, label: EFFORT_LABELS[id] || id })),
  ], efforts.includes(codexEffort) ? codexEffort : "");
}

function populateModelSelect(): void {
  const list = codexModels.length ? codexModels : FALLBACK_MODELS;
  syncSelectChoices(els.codexModelSelect, [
    { id: "", label: configDefaults.model ? `跟随默认配置 (${configDefaults.model})` : "跟随默认配置" },
    ...list.map(m => ({ id: m.id, label: m.displayName === m.id ? m.id : `${m.displayName} (${m.id})` })),
  ], codexModel);
  populateEffortSelect();
  refreshBlueprintModelSelects();
}

function applyThreadPermissions(raw: unknown): void {
  if (!raw || typeof raw !== "object") return;
  const p = raw as Record<string, unknown>;
  if (typeof p.approvalPolicy === "string" && p.approvalPolicy) {
    threadPermissions.approvalPolicy = p.approvalPolicy;
  }
  if (typeof p.sandbox === "string" && p.sandbox) {
    threadPermissions.sandbox = p.sandbox;
  }
}

const APPROVAL_LABELS_ZH: Record<string, string> = {
  never: "审批: 免审批",
  "on-request": "审批: 按需询问",
  untrusted: "审批: 严格审批",
  "on-failure": "审批: 失败时询问",
};

const SANDBOX_LABELS_ZH: Record<string, string> = {
  "danger-full-access": "沙箱: 无沙箱全权限",
  "workspace-write": "沙箱: 工作区可写",
  "read-only": "沙箱: 只读",
};

function syncPermissionSelects(): void {
  const ensureOpt = (sel: HTMLSelectElement, val: string, label: string) => {
    if (val && !Array.from(sel.options).some((o) => o.value === val)) {
      const opt = document.createElement("option");
      opt.value = val;
      opt.textContent = label;
      sel.appendChild(opt);
    }
    if (val) sel.value = val;
  };
  ensureOpt(
    els.liveApprovalSelect,
    threadPermissions.approvalPolicy,
    APPROVAL_LABELS_ZH[threadPermissions.approvalPolicy] || `审批: ${threadPermissions.approvalPolicy}`
  );
  ensureOpt(
    els.liveSandboxSelect,
    threadPermissions.sandbox,
    SANDBOX_LABELS_ZH[threadPermissions.sandbox] || `沙箱: ${threadPermissions.sandbox}`
  );
}

function syncSettingsControls(): void {
  const isCollab = mode === "collab";
  const isClaudeSolo = mode === "claude";
  const isBridgeSolo = mode === "bridge";
  const isRollout = mode === "rollout";
  const effTarget = getEffectiveTarget();
  const isAgTarget = !isRollout && effTarget === "antigravity";
  const isAgCli = agEngine === "agy_cli";
  const isClaudeCli = claudeEngine === "cli";
  const isCodexCli = codexEngine === "cli";
  const showAgCliOpts = isAgTarget && isAgCli;
  const showClaudeControls = isClaudeSolo || (isCollab && (collabTarget === "claude" || collabTarget === "antigravity"));
  const showPipelineField =
    (isCollab && (collabTarget === "claude" || collabTarget === "codex")) ||
    (isClaudeSolo && effTarget === "claude") ||
    (isBridgeSolo && effTarget === "codex");
  const showCodexControls = !isClaudeSolo;

  els.modeCollabBtn.classList.toggle("active", isCollab);
  els.modeBridgeBtn.classList.toggle("active", mode === "bridge");
  els.modeClaudeBtn.classList.toggle("active", isClaudeSolo);
  els.modeRolloutBtn.classList.toggle("active", mode === "rollout");

  els.agEngineIdeBtn.classList.toggle("active", !isAgCli);
  els.agEngineCliBtn.classList.toggle("active", isAgCli);
  els.agSessionLabel.textContent = isAgCli ? "内置 agy CLI 会话" : "绑定左侧 IDE 本地对话";
  const canCreateIde = agHealth.canCreateIdeConversation === true;
  els.newAgSessionBtn.textContent = isAgCli || canCreateIde ? "+ 新建" : "↻ 刷新列表";
  els.newAgSessionBtn.title = isAgCli
    ? "开启新的内置 agy CLI 总指挥会话"
    : canCreateIde
      ? "通过官方 ConversationService 新建本地 Antigravity IDE 对话"
      : "MCP 进程无权直接创建左侧 IDE 标签；请先在左侧 Antigravity 点「+」新建对话，再点此刷新并绑定";
  els.agIdeHint.textContent = isAgCli
    ? "独立后台 agy.exe 进程模式：上下文与左侧 IDE 隔离，支持多标签无人值守并发。"
    : agIdeConversationId
      ? "实时同步左侧 IDE 对话（用户发言 + Antigravity 回复/Token）；发给 @ag 或自动唤醒将直接注入当前左侧对话（后台其他标签启用防串台保护）。"
      : canCreateIde
        ? "请选择左侧正在进行的 Antigravity IDE 对话以实时同步记录，或点「+ 新建」创建新 IDE 对话。"
        : "请选择左侧正在进行的 Antigravity IDE 对话；若需新建，请先在左侧 IDE 点「+」，再点右侧「↻ 刷新列表」绑定。";

  els.claudeEngineDesktopBtn.classList.toggle("active", !isClaudeCli);
  els.claudeEngineCliBtn.classList.toggle("active", isClaudeCli);
  els.claudePermReadonlyBtn.classList.toggle("active", claudePermMode !== "full_access");
  els.claudePermFullBtn.classList.toggle("active", claudePermMode === "full_access");
  els.focusClaudeBtn.classList.toggle("hidden", isClaudeCli);
  els.newClaudeChatBtn.textContent = isClaudeCli ? "重置会话" : "+ 新开对话";
  els.newClaudeChatBtn.title = isClaudeCli
    ? "重置当前频道的 Claude Code CLI 上下文会话"
    : "在 Claude 中按 Ctrl+N 新开空白对话";
  els.claudePermHint.textContent =
    claudePermMode === "full_access"
      ? isClaudeCli
        ? "全权限执行（CLI）：使用 --dangerously-skip-permissions，可在隔离网关下直接读写代码并执行命令。"
        : "全权限执行（Desktop）：放行 claude_write_file / claude_edit_file / claude_run_command 工具，无目录限制。"
      : isClaudeCli
        ? "仅只读规划（CLI）：使用 --permission-mode plan，只分析代码并输出计划，不修改文件。"
        : "仅只读规划（Desktop）：仅允许读取文件与提交方案，写文件与跑命令工具将被安全拦截。";
  els.claudeModelHint.textContent = isClaudeCli
    ? "CLI 模式下将通过 --model 与 --effort 参数传递给隔离后台 claude.exe 进程。"
    : "切换时通过安全 UIA 自动同步到已打开的 Claude 窗口。";

  els.codexEngineAppBtn.classList.toggle("active", !isCodexCli);
  els.codexEngineCliBtn.classList.toggle("active", isCodexCli);
  els.codexAppSessionWrap.classList.toggle("hidden", isCodexCli);
  els.codexCliSessionWrap.classList.toggle("hidden", !isCodexCli);
  els.codexCliDot.className = `peer-dot ${codexCliRunning ? "running" : "online"}`;
  els.codexCliInfo.textContent = codexCliRunning
    ? "Codex CLI 执行中..."
    : codexCliSessionId
      ? `Codex CLI 会话 · ${codexCliSessionId.slice(0, 12)}`
      : "Codex CLI 就绪";
  els.codexEngineHint.textContent = isCodexCli
    ? "每个频道独立运行 codex exec --json。速度档位可在「模型与外观」中选择或跟随配置，Fast 和 Priority 消耗较高。"
    : "常驻 App-Server 模式：连接 codex app-server，支持多轮实时插话 (turn/steer) 与历史会话切换。";
  const activeCmd = getEffectiveCommander();
  const cmdDisplay = getCommanderDisplayName(activeCmd);
  const cmdShort = getCommanderShortTag(activeCmd);
  const setTargetCard = (btn: HTMLButtonElement, main: string, sub: string) => {
    const mEl = btn.querySelector(".target-card-main");
    const sEl = btn.querySelector(".target-card-sub");
    if (mEl && sEl) {
      mEl.textContent = main;
      sEl.textContent = sub;
    } else {
      btn.textContent = sub ? `${main} · ${sub}` : main;
    }
  };
  if (isClaudeSolo) {
    setTargetCard(els.targetAgBtn, "AG", activeCmd === "antigravity" ? "👑 指挥" : "实施");
    setTargetCard(els.targetClaudeBtn, "Claude", activeCmd === "claude" ? "👑 指挥" : "执行");
  } else if (isBridgeSolo) {
    setTargetCard(els.targetAgBtn, "AG", activeCmd === "antigravity" ? "👑 指挥" : "实施");
    setTargetCard(els.targetCodexBtn, "Codex", activeCmd === "codex" ? "👑 指挥" : "实施");
  } else {
    setTargetCard(els.targetAgBtn, "AG", activeCmd === "antigravity" ? "👑 指挥" : getAgentRoleShort("antigravity"));
    setTargetCard(els.targetClaudeBtn, "Claude", activeCmd === "claude" ? "👑 指挥" : getAgentRoleShort("claude"));
    setTargetCard(els.targetCodexBtn, "Codex", activeCmd === "codex" ? "👑 指挥" : getAgentRoleShort("codex"));
  }
  setTargetCard(els.targetDotBtn, "Dot", "云端");
  setTargetCard(els.targetGeminiBtn, "Gemini", "网页");
  els.commanderField.classList.toggle("hidden", isRollout);
  els.cmdAgBtn.classList.toggle("active", activeCmd === "antigravity");
  els.cmdClaudeBtn.classList.toggle("active", activeCmd === "claude");
  els.cmdCodexBtn.classList.toggle("active", activeCmd === "codex");
  els.cmdClaudeBtn.classList.toggle("hidden", isBridgeSolo);
  els.cmdCodexBtn.classList.toggle("hidden", isClaudeSolo);
  els.targetAgBtn.classList.remove("hidden");
  els.targetClaudeBtn.classList.toggle("hidden", isBridgeSolo);
  els.targetCodexBtn.classList.toggle("hidden", isClaudeSolo);

  // Sync pipelineSelect options per mode so solo modes only show their 2-end options
  const pipeOpts = Array.from(els.pipelineSelect.options);
  for (const opt of pipeOpts) {
    if (isClaudeSolo) {
      const keep = opt.value === "plan_then_ag" || opt.value === "auto_relay_ag" || opt.value === "free";
      opt.hidden = !keep;
      opt.disabled = !keep;
      if (opt.value === "plan_then_ag") opt.textContent = "Claude 指挥 → 确认后交 Antigravity 实施";
      else if (opt.value === "auto_relay_ag") opt.textContent = "Claude 指挥 → 自动交 Antigravity 实施";
      else if (opt.value === "free") opt.textContent = "自由单发（直发 Claude，不自动转交）";
    } else if (isBridgeSolo) {
      const keep = opt.value === "plan_then_ag" || opt.value === "auto_relay_ag" || opt.value === "free";
      opt.hidden = !keep;
      opt.disabled = !keep;
      if (opt.value === "plan_then_ag") opt.textContent = "Codex 指挥 → 确认后交 Antigravity 实施";
      else if (opt.value === "auto_relay_ag") opt.textContent = "Codex 指挥 → 自动交 Antigravity 实施";
      else if (opt.value === "free") opt.textContent = "自由单发（直发 Codex，支持实时插话）";
    } else {
      opt.hidden = false;
      opt.disabled = false;
      const sourceLabel = collabTarget === "codex" ? "Codex" : "Claude";
      if (opt.value === "plan_then_exec") opt.textContent = "Claude 出计划 → 确认后交 Codex 实施";
      else if (opt.value === "auto_relay") opt.textContent = "Claude 出计划 → 自动交 Codex 实施";
      else if (opt.value === "plan_then_ag") opt.textContent = `${sourceLabel} 指挥 → 确认后交 Antigravity 实施`;
      else if (opt.value === "auto_relay_ag") opt.textContent = `${sourceLabel} 指挥 → 自动交 Antigravity 实施`;
      else if (opt.value === "free") opt.textContent = "自由单发（不自动转交下一步）";
    }
  }
  els.agExecutorLabel.textContent = `${cmdDisplay} 默认下游执行端`;
  els.agExecAgBtn.classList.toggle("hidden", activeCmd === "antigravity");
  els.agExecCodexBtn.classList.toggle("hidden", activeCmd === "codex");
  els.agExecClaudeBtn.classList.toggle("hidden", activeCmd === "claude");
  if (agExecutor === "claude") {
    const engLabel = isClaudeCli ? "Claude Code CLI (隔离后台)" : "Claude Desktop (App)";
    const permLabel = claudePermMode === "full_access" ? "全权限执行" : "仅只读规划（如需改代码请在上方切换为全权限）";
    els.agExecHint.textContent = `当前下游：${engLabel} · ${permLabel}。完成后向 @${cmdShort} 汇报进度。`;
  } else if (agExecutor === "antigravity") {
    els.agExecHint.textContent = `当前下游：Antigravity（${isAgCli ? "agy CLI" : "IDE 对话"}）实施。完成后向 @${cmdShort} 汇报进度。`;
  } else if (agExecutor === "auto") {
    els.agExecHint.textContent = `三端自由编排：${cmdDisplay} 可按任务性质自动分派给其余两端，完成后向 @${cmdShort} 汇报进度。`;
  } else {
    els.agExecHint.textContent = `决定 ${cmdDisplay} 派发任务时的默认下游执行端。完成后向 @${cmdShort} 汇报进度。`;
  }
  els.autoMentionAgLabel.textContent = `执行端完成后自动向 @${cmdShort} 汇报`;
  els.autoMentionAgDesc.textContent = `${cmdDisplay} 只跟进和转述结果。派单者不参加验收。`;

  // Context-aware visibility & smart folding by default target & engine
  els.collabChannelField.classList.toggle("hidden", isRollout);
  els.collabChannelLabel.textContent = isCollab ? "当前协同频道" : "当前会话标签";
  els.agSessionField.classList.toggle("hidden", isRollout);
  els.claudeSessionField.classList.toggle("hidden", !(isCollab || isClaudeSolo));
  els.codexSessionField.classList.toggle("hidden", !showCodexControls);
  els.defaultTargetField.classList.toggle("hidden", isRollout);
  els.agExecutorField.classList.toggle("hidden", !isCollab);
  els.agCliPermWrap.classList.toggle("hidden", !showAgCliOpts);
  els.pipelineField.classList.toggle("hidden", !showPipelineField);
  els.swarmRelayField.classList.toggle("hidden", isRollout);
  els.relayHopsWrap.classList.toggle("hidden", isRollout);
  els.agModelField.classList.toggle("hidden", !showAgCliOpts);
  els.agEffortField.classList.toggle("hidden", !showAgCliOpts);
  els.agModelDivider.classList.toggle("hidden", !showAgCliOpts);
  els.claudeModelField.classList.toggle("hidden", !showClaudeControls);
  els.claudeEffortField.classList.toggle("hidden", !showClaudeControls);
  els.claudeModelDivider.classList.toggle("hidden", !(showClaudeControls && showCodexControls));
  els.codexModelField.classList.toggle("hidden", !showCodexControls);
  els.codexEffortField.classList.toggle("hidden", !showCodexControls);
  if (els.codexServiceTierField) els.codexServiceTierField.classList.toggle("hidden", !showCodexControls);
  syncCodexServiceTierUi();
  els.claudeWakeField.classList.toggle("hidden", !showClaudeControls || isClaudeCli);
  els.claudeFoldedHint.classList.toggle("hidden", !(isCollab && collabTarget === "codex"));
  els.codexPermField.classList.toggle("hidden", mode === "rollout" || isClaudeSolo);
  els.autoFollowRow.classList.toggle("hidden", mode !== "bridge");

  els.targetAgBtn.classList.toggle("active", effTarget === "antigravity");
  els.targetClaudeBtn.classList.toggle("active", effTarget === "claude");
  els.targetCodexBtn.classList.toggle("active", effTarget === "codex");
  els.targetDotBtn.classList.toggle("active", effTarget === "dot");
  els.targetDotBtn.classList.toggle("hidden", isRollout);
  els.targetGeminiBtn.classList.toggle("active", effTarget === "gemini");
  els.targetGeminiBtn.classList.toggle("hidden", isRollout);
  els.dotBridgeField.classList.toggle("hidden", isRollout);
  els.geminiWebField.classList.toggle("hidden", isRollout);
  els.remoteMcpField.classList.toggle("hidden", isRollout);
  els.agExecAgBtn.classList.toggle("active", agExecutor === "antigravity");
  els.agExecCodexBtn.classList.toggle("active", agExecutor === "codex");
  els.agExecClaudeBtn.classList.toggle("active", agExecutor === "claude");
  els.agExecAutoBtn.classList.toggle("active", agExecutor === "auto");
  syncDispatchPolicy();
  syncCommitPolicy();
  els.agPermReadonlyBtn.classList.toggle("active", agPermMode === "readonly_commander");
  els.agPermFullBtn.classList.toggle("active", agPermMode === "full_access");
  els.tzUtc8Btn.classList.toggle("active", timeZoneMode === "utc8");
  els.tzLocalBtn.classList.toggle("active", timeZoneMode === "local");
  els.pipelineSelect.value = collabPipelineMode;
  els.cwdInput.value = roomCwd;
  els.autoFollowBtn.classList.toggle("active", autoFollow);
  els.autoFollowBtn.textContent = autoFollow ? "开启" : "关闭";

  const isDefaultRoom = collabRoomId === "default";
  els.deleteRoomBtn.disabled = isDefaultRoom || els.deleteRoomBtn.dataset.busy === "true";
  els.deleteRoomBtn.title = isDefaultRoom
    ? "默认频道不可删除，可使用「清空消息」"
    : "删除当前自定义频道并切回默认频道";

  const autoWake = wakeMode !== "manual";
  els.wakeModeToggleBtn.classList.toggle("active", autoWake);
  els.wakeModeToggleBtn.textContent = autoWake ? "开启" : "关闭";

  els.autoMentionAgToggleBtn.classList.toggle("active", autoMentionAgOnCodexDone);
  els.autoMentionAgToggleBtn.textContent = autoMentionAgOnCodexDone ? "开启" : "关闭";
  const hopStr = String(maxRelayHops);
  if (!Array.from(els.maxRelayHopsSelect.options).some((o) => o.value === hopStr)) {
    const opt = document.createElement("option");
    opt.value = hopStr;
    opt.textContent = maxRelayHops === 0 ? "无上限（不自动熔断）" : `最多 ${maxRelayHops} 次`;
    els.maxRelayHopsSelect.appendChild(opt);
  }
  els.maxRelayHopsSelect.value = hopStr;
  els.relayHopStatus.textContent =
    maxRelayHops === 0 ? `当前已接力 ${relayHopCount} 次 · 无上限` : `当前 ${relayHopCount} / ${maxRelayHops} 次`;

  syncSwarmCapacity();
  els.swarmAutoNarratorBtn.classList.toggle("active", swarmAutoNarrator);
  els.swarmAutoNarratorBtn.textContent = swarmAutoNarrator ? "开启" : "关闭";
  els.swarmAutoMonitorBtn.classList.toggle("active", swarmAutoMonitor);
  els.swarmAutoMonitorBtn.textContent = swarmAutoMonitor ? "开启" : "关闭";

  populateRoomSelect();
  populateAgSessionSelect();
  populateAgModelSelect();
  syncPermissionSelects();
  syncClaudeSelectOptions();
  populateModelSelect();
  updateTopBadges();
  updateProgressStrip();
}

function syncSwarmCapacity(): void {
  countOptions(els.swarmMaxWorkersSelect, n => `${n} 席${n === DEFAULT_SWARM_SEATS ? "（默认）" : ""}`);
  els.swarmMaxWorkersSelect.value = String(swarmMaxWorkers);
  countOptions(els.bpImplCount, n => `${n} 人并发`);
  const bp = swarmBlueprintBundle?.effective;
  const seats = swarmUi?.syncCapacity(bp);
  els.swarmSeatHint.textContent = seats
    ? `已占 ${seats.used} / ${seats.limit} 席 · 可新增 ${seats.available} 人` : "正在读取可用席位…";
  if (!seats || !bp) {
    els.bpCapacityHint.textContent = "";
    return;
  }
  const shortfall = seats.required - seats.limit;
  const info = [seats.planner && "新增规划 1 席", seats.wanted &&
    `验收 ${seats.reviewers} 人（新增 ${seats.verifier} 席${seats.reviewers < seats.wanted ? `，建议共 ${seats.wanted} 人` : ""}）`].filter(Boolean).join(" · ");
  const warning = shortfall > 0 ? ` 当前蓝图还差 ${shortfall} 席，请${seats.required <= MAX_SWARM_SEATS ? "调高上限、" : ""}减少人数或让已完成成员退场。` : "";
  els.bpCapacityHint.textContent = `${info ? info + "。": ""}最多新增 ${seats.implementers} 名实施成员。${warning}`;
  els.bpCapacityHint.classList.toggle("sw-seat-warning", shortfall > 0);
}

function getActiveRoomName(): string {
  const cur = rooms.find((r) => r.id === collabRoomId);
  return (cur?.name || collabRoomId || "默认协同频道").trim();
}

const AG_MENTION_PREFIX_RE = /^@(?:ag|antigravity)(?![a-zA-Z0-9_-])/i;
const CLAUDE_MENTION_PREFIX_RE = /^@claude(?![a-zA-Z0-9_-])/i;
const CODEX_MENTION_PREFIX_RE = /^@codex(?![a-zA-Z0-9_-])/i;
const DOT_MENTION_PREFIX_RE = /^@dot(?![a-zA-Z0-9_-])/i;
const GEMINI_MENTION_PREFIX_RE = /^@gemini(?![a-zA-Z0-9_-])/i;
const AG_MENTION_STRIP_RE = /^@(?:ag|antigravity)(?![a-zA-Z0-9_-])[:：\s]*/i;
const CLAUDE_MENTION_STRIP_RE = /^@claude(?![a-zA-Z0-9_-])[:：\s]*/i;
const CODEX_MENTION_STRIP_RE = /^@codex(?![a-zA-Z0-9_-])[:：\s]*/i;
const DOT_MENTION_STRIP_RE = /^@dot(?![a-zA-Z0-9_-])[:：\s]*/i;
const GEMINI_MENTION_STRIP_RE = /^@gemini(?![a-zA-Z0-9_-])[:：\s]*/i;

function matchDirectSwarmMention(rawText: string): string {
  const m = rawText.trimStart().match(/^@([a-z0-9][a-z0-9_-]{0,23}|all|#[a-z0-9_-]+)(?![a-zA-Z0-9_-])/i);
  if (!m) return "";
  const tok = m[1].toLowerCase();
  if (["ag", "antigravity", "claude", "codex", "dot", "gemini"].includes(tok)) return "";
  const swarmNames = new Set((swarmUi?.getLiveMemberNames() || []).map((n) => n.toLowerCase()));
  if (tok === "all" || tok.startsWith("#") || swarmNames.has(tok)) {
    return m[1];
  }
  return "";
}

let composerComposing = false;
let composerMention = "";

// Only the leading address can affect the route. Leave long pasted bodies untouched.
function composerAddress(): string {
  return els.promptInput.value.match(/^\s*(@#?[a-z0-9_-]+)/i)?.[1].toLowerCase() || "";
}

function updateRouteChip(raw = composerComposing ? composerMention : composerAddress()): void {
  composerMention = raw;
  let label: string;
  let placeholder: string;
  let override = "";
  const agLbl = effectiveAgModelLabel();
  const claudeLbl = effectiveClaudeModelLabel();
  const inSplit = getEffectiveSplitCount() >= 2;
  const roomPrefix = inSplit ? `[${getActiveRoomName().slice(0, 12)}] · ` : "";

  if (mode === "collab") {
    const agModeTag = agEngine === "ide_chat" ? `AG (IDE) · ${agLbl}` : `AG · ${agLbl}`;
    const claudeTag = claudeEngine === "cli" ? "Claude (CLI)" : "Claude (App)";
    const claudeShortTag = claudeEngine === "cli" ? "Claude (CLI)" : "Claude";
    const execTag =
      agExecutor === "claude"
        ? `${claudeTag}${claudePermMode === "full_access" ? "·执行" : ""}`
        : agExecutor === "auto"
          ? "三端自由"
          : codexEngine === "cli"
            ? "Codex (CLI)"
            : "Codex";
    const modeShort = agOrchestrateMode === "confirm_before_dispatch" ? "确认派发" : "全自动";
    const swarmTarget = matchDirectSwarmMention(raw);
    if (swarmTarget) {
      label = `${roomPrefix}蜂群 → @${swarmTarget}`;
      override = "override-ag";
    } else if (AG_MENTION_PREFIX_RE.test(raw)) {
      label = `${roomPrefix}本次 → @${agModeTag}`;
      override = "override-ag";
    } else if (CLAUDE_MENTION_PREFIX_RE.test(raw)) {
      label = `${roomPrefix}本次 → @${claudeShortTag} · ${claudeLbl}`;
      override = "override-claude";
    } else if (CODEX_MENTION_PREFIX_RE.test(raw)) {
      label = `${roomPrefix}本次 → @${codexEngine === "cli" ? "Codex (CLI)" : "Codex"} · ${effectiveCodexModelLabel()}`;
      override = "override-codex";
    } else if (DOT_MENTION_PREFIX_RE.test(raw)) {
      label = `${roomPrefix}本次 → @Dot · 云端常驻`;
      override = "override-dot";
    } else if (GEMINI_MENTION_PREFIX_RE.test(raw)) {
      label = `${roomPrefix}本次 → @Gemini · 网页直连`;
      override = "override-gemini";
    } else if (collabTarget === "dot") {
      label = `${roomPrefix}Dot · 云端常驻 (${dotHealth.channel || "default"})`;
      override = "override-dot";
    } else if (collabTarget === "gemini") {
      label = `${roomPrefix}Gemini · 网页直连 (CDP:${geminiHealth.cdpPort || 9225})`;
      override = "override-gemini";
    } else if (collabTarget === "antigravity" && getEffectiveCommander() !== "antigravity") {
      label = `${roomPrefix}${agModeTag} · ${getAgentRoleShort("antigravity")}`;
    } else if (collabTarget === "antigravity") {
      if (agEngine === "ide_chat") {
        label = `${roomPrefix}AG (IDE) → ${execTag} · ${modeShort}`;
      } else {
        label = `${roomPrefix}AG · ${agLbl} → ${execTag} · ${modeShort}`;
      }
    } else if (collabTarget === "codex") {
      label = `${roomPrefix}Codex · ${effectiveCodexModelLabel()}${handoffHint("codex")}`;
    } else {
      label = `${roomPrefix}${claudeShortTag} · ${claudeLbl}${handoffHint("claude")}`;
    }
    placeholder = inSplit
      ? `发送给【${getActiveRoomName()}】（Ctrl+Enter 发送，点击任意分屏栏即可切换焦点）...`
      : "输入消息（Ctrl+Enter 发送，@ag/@claude/@codex/@dot/@gemini 点名）...";
  } else if (mode === "claude") {
    const effTarget = getEffectiveTarget();
    const agModeTag = agEngine === "ide_chat" ? `AG (IDE) · ${agLbl}` : `AG · ${agLbl}`;
    const claudeTag = claudeEngine === "cli" ? "Claude (CLI)" : "Claude (App)";
    const effRaw = claudeEffort || claudeHealth.activeEffort || "";
    const effTag = effRaw ? ` (${effRaw})` : "";
    const permTag = claudePermMode === "full_access" ? "全权限" : "只读";
    const modeShort = agOrchestrateMode === "confirm_before_dispatch" ? "确认派发" : "全自动";
    const swarmTargetCl = matchDirectSwarmMention(raw);
    if (swarmTargetCl) {
      label = `${roomPrefix}蜂群 → @${swarmTargetCl}`;
      override = "override-claude";
    } else if (AG_MENTION_PREFIX_RE.test(raw)) {
      label = `${roomPrefix}本次 → @${agModeTag}`;
      override = "override-ag";
    } else if (CLAUDE_MENTION_PREFIX_RE.test(raw)) {
      label = `${roomPrefix}本次 → @${claudeTag} · ${claudeLbl}${effTag}`;
      override = "override-claude";
    } else if (effTarget === "antigravity") {
      const agHead = agEngine === "ide_chat" ? "AG (IDE)" : `AG · ${agLbl}`;
      label = `${roomPrefix}${agHead} → ${claudeTag}·${permTag} · ${modeShort}`;
    } else if (handoffHint("claude")) {
      label = `${roomPrefix}${claudeTag} · ${claudeLbl}${effTag}${handoffHint("claude")}`;
    } else {
      label = `${roomPrefix}${claudeTag} · ${claudeLbl}${effTag} · ${permTag}`;
    }
    const targetName = effTarget === "antigravity" ? "Antigravity" : "Claude";
    const altMention = effTarget === "antigravity" ? "@claude" : "@ag";
    placeholder = inSplit
      ? `发送给【${getActiveRoomName()}】的 ${targetName}（${altMention} 可临时点名，Ctrl+Enter 发送）...`
      : `输入发给 ${targetName} 的消息（${altMention} 可临时点名，Ctrl+Enter 发送）...`;
  } else if (mode === "bridge") {
    const effTarget = getEffectiveTarget();
    const agModeTag = agEngine === "ide_chat" ? `AG (IDE) · ${agLbl}` : `AG · ${agLbl}`;
    const effRaw = codexEffort || configDefaults.effort || "";
    const effTag = effRaw ? ` (${effRaw})` : "";
    const modeShort = agOrchestrateMode === "confirm_before_dispatch" ? "确认派发" : "全自动";
    const apprShort =
      threadPermissions.approvalPolicy === "never"
        ? "免审批"
        : threadPermissions.approvalPolicy === "untrusted"
          ? "严格审批"
          : "按需审批";
    const sbShort =
      threadPermissions.sandbox === "danger-full-access"
        ? "全权限"
        : threadPermissions.sandbox === "read-only"
          ? "只读"
          : "工作区可写";
    const codexLbl = codexEngine === "cli" ? "Codex (CLI)" : "Codex";
    const swarmTargetCx = matchDirectSwarmMention(raw);
    if (swarmTargetCx) {
      label = `${roomPrefix}蜂群 → @${swarmTargetCx}`;
      override = "override-codex";
    } else if (AG_MENTION_PREFIX_RE.test(raw)) {
      label = `${roomPrefix}本次 → @${agModeTag}`;
      override = "override-ag";
    } else if (CODEX_MENTION_PREFIX_RE.test(raw)) {
      label = `${roomPrefix}本次 → @${codexLbl} · ${effectiveCodexModelLabel()}${effTag}`;
      override = "override-codex";
    } else if (effTarget === "antigravity") {
      const agHead = agEngine === "ide_chat" ? "AG (IDE)" : `AG · ${agLbl}`;
      label = `${roomPrefix}${agHead} → ${codexLbl} · ${effectiveCodexModelLabel()}${effTag} · ${modeShort}`;
    } else if (handoffHint("codex")) {
      label = `${roomPrefix}${codexLbl} · ${effectiveCodexModelLabel()}${effTag}${handoffHint("codex")}`;
    } else {
      label = `${roomPrefix}${codexLbl} · ${effectiveCodexModelLabel()}${effTag} · ${apprShort}/${sbShort}`;
    }
    const targetName = effTarget === "antigravity" ? "Antigravity" : "Codex";
    const altMention = effTarget === "antigravity" ? "@codex" : "@ag";
    placeholder = inSplit
      ? `发送给【${getActiveRoomName()}】的 ${targetName}（${altMention} 可临时点名，Ctrl+Enter 发送）...`
      : `输入发给 ${targetName} 的消息（${altMention} 可临时点名，Ctrl+Enter 发送）...`;
  } else {
    label = `桌面日志 · ${effectiveCodexModelLabel()}`;
    placeholder = "输入消息以接入 Codex 会话（Ctrl+Enter 发送）...";
  }

  const routeTipLines: string[] = [`频道：${getActiveRoomName()}`];
  if (mode !== "rollout") {
    const agM = agHealth.model ? ` · ${effectiveAgModelLabel()}` : "";
    routeTipLines.push(`AG：${agEngine === "ide_chat" ? "IDE 主对话" : "CLI"}${agM}`);
  }
  if (mode === "collab" || mode === "claude") {
    const clM = claudeModel || claudeHealth.activeModel || "窗口当前";
    const clE = claudeEffort || claudeHealth.activeEffort || "";
    routeTipLines.push(`Claude：${clM}${clE ? ` (${clE})` : ""}`);
  }
  if (mode === "collab" || mode === "bridge" || mode === "rollout") {
    const cxM = codexModel || configDefaults.model || String(currentThreadMeta.model || "默认");
    const cxE = codexEffort || configDefaults.effort || "";
    routeTipLines.push(`Codex：${cxM}${cxE ? ` (${cxE})` : ""}`);
  }
  if (roomCwd) {
    routeTipLines.push(`目录：${shortenTipText(roomCwd, 30)}`);
  }
  routeTipLines.push("点击快捷切换默认发送对象");
  const chip = els.routeSummaryBtn;
  syncLabel(chip, label);
  for (const name of ["override-ag", "override-claude", "override-codex", "override-dot", "override-gemini"]) {
    chip.classList.toggle(name, override === name);
  }
  if (els.promptInput.placeholder !== placeholder) els.promptInput.placeholder = placeholder;
  syncTooltip(chip, routeTipLines.join("\n"));
}

function isPersonaSender(s: SenderKind): s is PersonaKey {
  return s === "antigravity" || s === "claude" || s === "codex";
}

function sizeDockStand(img: HTMLImageElement): void {
  const dpr = window.devicePixelRatio || 1;
  img.style.setProperty("--stand-native-w", `${Math.floor(img.naturalWidth / dpr)}px`);
  img.style.setProperty("--stand-native-h", `${Math.floor(img.naturalHeight / dpr)}px`);
}

function initDockAgents(): void {
  const names = { antigravity: "AG", claude: "CL", codex: "CX" } as const;
  for (const [key, shortName] of Object.entries(names) as [PersonaKey, string][]) {
    const asset = PERSONA_ASSETS[key];
    const portrait = document.createElement("button");
    portrait.type = "button";
    portrait.className = "shell-dock-agent offline";
    portrait.dataset.persona = key;
    portrait.setAttribute("aria-haspopup", "dialog");
    portrait.setAttribute("aria-label", `查看 ${asset.name} 立绘`);
    portrait.onclick = () => openPersonaModal(key, portrait);
    const art = document.createElement("span");
    art.className = "shell-dock-art";
    const stand = document.createElement("img");
    stand.alt = "";
    stand.decoding = "async";
    stand.onload = () => sizeDockStand(stand);
    stand.src = asset.stand;
    const letter = document.createElement("span");
    letter.className = "shell-dock-letter";
    letter.textContent = shortName;
    art.append(stand, letter);
    const name = document.createElement("span");
    name.className = "shell-dock-name";
    name.textContent = asset.name;
    const meta = document.createElement("span");
    meta.className = "shell-dock-agent-meta";
    const dot = document.createElement("span");
    dot.className = "status-dot";
    const role = document.createElement("span");
    const timer = document.createElement("span");
    timer.className = "shell-dock-timer";
    meta.append(dot, role, timer);
    const wrap = document.createElement("div");
    wrap.className = "shell-dock-agent-wrap";
    wrap.dataset.persona = key;
    portrait.append(art, name, meta);
    const cmdBtn = document.createElement("button");
    cmdBtn.type = "button";
    cmdBtn.className = "shell-dock-cmd-btn";
    cmdBtn.textContent = "设为总指挥";
    cmdBtn.title = `一键切换 ${asset.name} 为当前频道与蜂群总指挥`;
    cmdBtn.onclick = (ev) => {
      ev.stopPropagation();
      if (mode === "rollout") return;
      if (getEffectiveCommander() === key) return;
      switchRoomCommander(key);
    };
    wrap.append(portrait, cmdBtn);
    els.shellDockPortraits.appendChild(wrap);

    const mini = document.createElement("button");
    mini.type = "button";
    mini.className = "shell-dock-mini-btn offline";
    mini.dataset.persona = key;
    mini.setAttribute("aria-label", `打开 ${asset.name} 状态`);
    const avatar = document.createElement("img");
    avatar.alt = "";
    avatar.src = asset.avatar;
    mini.append(avatar, letter.cloneNode(true), dot.cloneNode(true));
    mini.onclick = () => {
      if (els.appShell.dataset.dockOverlay === "open" && swarmUi?.getTab() === "chat") {
        closeDockOverlay();
        return;
      }
      swarmUi?.setTab("chat");
      openDockOverlay(mini, portrait);
    };
    mini.ondblclick = (ev) => {
      ev.preventDefault();
      closeDockOverlay();
    };
    els.shellDockMiniAgents.appendChild(mini);

    const metrics = document.createElement("div");
    metrics.className = "shell-dock-metric";
    metrics.dataset.persona = key;
    const metricsName = document.createElement("strong");
    metricsName.textContent = asset.name;
    const context = document.createElement("span");
    context.className = "shell-dock-context";
    const quota = document.createElement("span");
    quota.className = "shell-dock-quota";
    metrics.append(metricsName, context, quota);
    els.shellDockMetrics.appendChild(metrics);
    dockAgents.set(key, { portrait, cmdBtn, mini, stand, role, timer, quota, context });
  }
  window.addEventListener("resize", () => {
    for (const { stand } of dockAgents.values()) sizeDockStand(stand);
  });
}

function setDockAgentStatus(key: PersonaKey, tone: BadgeTone, role: string, commander: boolean, title: string): void {
  const agent = dockAgents.get(key);
  if (!agent) return;
  syncLabel(agent.role, role);
  const portraitClass = `shell-dock-agent ${tone}${commander ? " is-commander" : ""}`;
  const miniClass = `shell-dock-mini-btn ${tone}`;
  if (agent.portrait.className !== portraitClass) agent.portrait.className = portraitClass;
  if (agent.mini.className !== miniClass) agent.mini.className = miniClass;
  syncTooltip(agent.portrait, `${title}\n点击查看角色立绘`);
  syncTooltip(agent.mini, title);
  const hideCmd =
    mode === "rollout" ||
    (mode === "claude" && key === "codex") ||
    (mode === "bridge" && key === "claude");
  agent.cmdBtn.classList.toggle("hidden", hideCmd);
  agent.cmdBtn.classList.toggle("is-active", commander);
  syncLabel(agent.cmdBtn, commander ? "👑 总指挥" : "设为总指挥");
  syncTooltip(agent.cmdBtn, commander
    ? `${PERSONA_ASSETS[key].name} 是当前频道与蜂群总指挥`
    : `点击切换 ${PERSONA_ASSETS[key].name} 为当前频道与蜂群总指挥`);
}

function getPersonaRoleText(key: PersonaKey): string {
  const activeCmd = getEffectiveCommander();
  if (key === activeCmd) return "👑 总指挥";
  if (key === "antigravity") {
    return agExecutor === "antigravity" || agPermMode === "full_access" ? "实施执行" : "协同联动";
  }
  if (key === "claude") {
    return claudePermMode === "full_access" || agExecutor === "claude" ? "全权限执行" : "只读规划";
  }
  return "编码实施";
}

function getPersonaModelText(key: PersonaKey): string {
  if (key === "antigravity") return effectiveAgModelLabel();
  if (key === "claude") {
    const eff = claudeEffort || claudeHealth.activeEffort || "";
    return eff ? `${effectiveClaudeModelLabel()} (${eff})` : effectiveClaudeModelLabel();
  }
  const eff = codexEffort || configDefaults.effort || "";
  return eff ? `${effectiveCodexModelLabel()} (${eff})` : effectiveCodexModelLabel();
}

function getPersonaStatusText(key: PersonaKey): string {
  if (key === "antigravity") {
    if (agHealth.running) return "运行中";
    if (agEngine === "ide_chat") return agIdeConversationId ? "已联动左侧 IDE" : "未绑定 IDE 对话";
    return agHealth.ready ? "CLI 就绪" : "未就绪";
  }
  if (key === "claude") {
    if (hasActiveClaudeTask || claudeHealth.running) return "执行中";
    if (claudeEngine === "cli") return claudeHealth.binaryInstalled === false ? "CLI 未安装" : "CLI 隔离就绪";
    return claudeHealth.online ? "桌面端在线" : "未就绪";
  }
  if (activeTurnId) return "执行中";
  return codexHealth.ready && !codexBridgeError ? "桥接就绪" : "未就绪";
}

function getTrioBackground(): string {
  return shellLayout === "portrait" ? TRIO_BG_IMAGE : TRIO_BG_LANDSCAPE_IMAGE;
}

function syncTrioBackground(): void {
  const variant = shellLayout === "portrait" ? "portrait" : "landscape";
  if (els.personaWatermarkImg.dataset.variant === variant) return;
  const image = getTrioBackground();
  els.personaWatermarkImg.src = image;
  els.personaWatermarkImg.dataset.variant = variant;
  els.personaWatermarkLabel.textContent = variant === "portrait" ? "合影背景 + 气泡水印" : "横版合影背景";
  const thumbnail = els.personaGalleryStrip.querySelector<HTMLImageElement>("[data-trio-thumbnail]");
  if (thumbnail) thumbnail.src = image;
}

function syncPersonaChrome(hasFeedMessages = true): void {
  const target = getEffectiveTarget();
  if (document.body.dataset.personaStyle !== personaStyle) document.body.dataset.personaStyle = personaStyle;
  if (document.body.dataset.commander !== target) document.body.dataset.commander = target;
  if (!els.agTopAvatar.getAttribute("src")) {
    els.agTopAvatar.src = PERSONA_ASSETS.antigravity.avatar;
    els.claudeTopAvatar.src = PERSONA_ASSETS.claude.avatar;
    els.codexTopAvatar.src = PERSONA_ASSETS.codex.avatar;
  }
  const showBackdrop =
    personaStyle === "anime" &&
    personaWatermark &&
    mode !== "rollout";
  els.personaWatermark.classList.toggle("hidden", !showBackdrop);
  els.personaWatermark.classList.toggle("is-empty", !hasFeedMessages);
  syncTrioBackground();

  els.personaStyleAnimeBtn.classList.toggle("active", personaStyle === "anime");
  els.personaStyleMinimalBtn.classList.toggle("active", personaStyle === "minimal");
  els.personaWatermarkRow.classList.toggle("hidden", personaStyle !== "anime");
  els.personaWatermarkToggleBtn.classList.toggle("active", personaWatermark);
  syncLabel(els.personaWatermarkToggleBtn, personaWatermark ? "开启" : "关闭");

  if (!personaGalleryBuilt) {
    personaGalleryBuilt = true;
    els.personaGalleryStrip.innerHTML = "";
    for (const pk of ["antigravity", "claude", "codex"] as PersonaKey[]) {
      const p = PERSONA_ASSETS[pk];
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "persona-mini-chip";
      chip.title = `查看 ${p.name} 立绘与三视图设定图`;
      chip.setAttribute("aria-haspopup", "dialog");
      const img = document.createElement("img");
      img.src = p.avatar;
      img.alt = p.name;
      const sp = document.createElement("span");
      sp.textContent = p.name === "Antigravity" ? "AG" : p.name;
      chip.appendChild(img);
      chip.appendChild(sp);
      chip.onclick = () => openPersonaModal(pk, chip);
      els.personaGalleryStrip.appendChild(chip);
    }
    const trioChip = document.createElement("button");
    trioChip.type = "button";
    trioChip.className = "persona-mini-chip";
    trioChip.title = "查看三角色全员合影原图";
    trioChip.setAttribute("aria-haspopup", "dialog");
    const trioImg = document.createElement("img");
    trioImg.src = getTrioBackground();
    trioImg.dataset.trioThumbnail = "";
    trioImg.alt = "";
    const trioSp = document.createElement("span");
    trioSp.textContent = "合影";
    trioChip.appendChild(trioImg);
    trioChip.appendChild(trioSp);
    trioChip.onclick = () => {
      const orientation = shellLayout === "portrait" ? "竖版" : "横版";
      openImageLightbox(`多端协同台 · 三角色${orientation}合影`, "", {
        dataUrl: getTrioBackground(),
        ...(orientation === "横版" ? { width: 1440, height: 810 } : {}),
        name: "Antigravity × Claude × Codex",
      }, trioChip);
    };
    els.personaGalleryStrip.appendChild(trioChip);

    // Reuse the artwork already embedded in the startup screen.
    const bootArt = els.bootSplash.style.getPropertyValue("--boot-art").trim().slice(4, -1);
    const bootChip = document.createElement("button");
    bootChip.type = "button";
    bootChip.className = "persona-mini-chip";
    bootChip.title = "查看启动启幕合影";
    bootChip.setAttribute("aria-haspopup", "dialog");
    const bootImage = document.createElement("img");
    bootImage.src = bootArt;
    bootImage.alt = "";
    const bootLabel = document.createElement("span");
    bootLabel.textContent = "启幕合影";
    bootChip.append(bootImage, bootLabel);
    bootChip.onclick = () => openImageLightbox("启动启幕合影 · 星暮迎晨", "", {
      dataUrl: bootArt,
      width: 1280,
      height: 720,
      name: "Antigravity × Claude × Codex",
    }, bootChip);
    els.personaGalleryStrip.appendChild(bootChip);
  }
}

type PlanExpiryProvider = "ag" | "claude" | "codex";
type PlanExpiryMap = Partial<Record<PlanExpiryProvider, string>>;

const PLAN_EXPIRY_STORAGE_KEY = "hub_plan_expiry_v1";

function normalizePlanExpiryMap(raw: unknown): PlanExpiryMap {
  if (!raw || typeof raw !== "object") return {};
  const src = raw as Record<string, unknown>;
  const out: PlanExpiryMap = {};
  for (const key of ["ag", "claude", "codex"] as const) {
    const val = typeof src[key] === "string" ? src[key].trim() : "";
    if (/^\d{4}-\d{2}-\d{2}$/.test(val)) {
      out[key] = val;
    }
  }
  return out;
}

function loadLocalPlanExpiry(): PlanExpiryMap {
  try {
    const raw = window.localStorage.getItem(PLAN_EXPIRY_STORAGE_KEY);
    if (!raw) return {};
    return normalizePlanExpiryMap(JSON.parse(raw));
  } catch {
    return {};
  }
}

function persistLocalPlanExpiry(map: PlanExpiryMap): void {
  try {
    window.localStorage.setItem(PLAN_EXPIRY_STORAGE_KEY, JSON.stringify(map));
  } catch {
    // Ignore storage quota / sandbox errors
  }
}

let planExpiry: PlanExpiryMap = loadLocalPlanExpiry();
let planExpirySyncedFromLocal = false;

function syncPlanExpiryInputs(): void {
  els.expAgInput.value = planExpiry.ag || "";
  els.expClaudeInput.value = planExpiry.claude || "";
  els.expCodexInput.value = planExpiry.codex || "";
}

function togglePlanExpiryEditor(force?: boolean, focusProvider?: PlanExpiryProvider): void {
  const isHidden = els.quotaExpiryEditor.classList.contains("hidden");
  const nextOpen = force !== undefined ? force : isHidden;
  els.quotaExpiryEditor.classList.toggle("hidden", !nextOpen);
  els.editPlanExpiryBtn.textContent = nextOpen ? "收起" : "到期日";
  if (nextOpen) {
    syncPlanExpiryInputs();
    if (focusProvider === "ag") els.expAgInput.focus();
    else if (focusProvider === "claude") els.expClaudeInput.focus();
    else if (focusProvider === "codex") els.expCodexInput.focus();
  }
}

function applyUiPrefs(raw: unknown): void {
  if (!raw || typeof raw !== "object") return;
  const p = raw as Record<string, unknown>;
  if (!layoutPrefPending && isLayoutMode(p.layoutMode) && p.layoutMode !== layoutMode) {
    setLayoutPreference(p.layoutMode);
  }
  let changed = false;
  let expiryChanged = false;
  if (p.personaStyle === "anime" || p.personaStyle === "minimal") {
    if (personaStyle !== p.personaStyle) {
      personaStyle = p.personaStyle;
      changed = true;
    }
  }
  if (typeof p.personaWatermark === "boolean" && personaWatermark !== p.personaWatermark) {
    personaWatermark = p.personaWatermark;
    changed = true;
  }
  if ("planExpiry" in p && p.planExpiry && typeof p.planExpiry === "object") {
    const remote = normalizePlanExpiryMap(p.planExpiry);
    const hasRemote = Object.keys(remote).length > 0;
    const hasLocal = Object.keys(planExpiry).length > 0;
    if (!hasRemote && hasLocal && !planExpirySyncedFromLocal) {
      planExpirySyncedFromLocal = true;
      void saveUiPrefs({ planExpiry: { ag: planExpiry.ag || "", claude: planExpiry.claude || "", codex: planExpiry.codex || "" } });
    } else if (JSON.stringify(remote) !== JSON.stringify(planExpiry)) {
      planExpiry = remote;
      persistLocalPlanExpiry(planExpiry);
      expiryChanged = true;
    }
  }
  if (changed) {
    renderFeed(true);
  }
  if (expiryChanged) {
    renderTelemetry();
  }
}

async function saveUiPrefs(patch: {
  personaStyle?: "anime" | "minimal";
  personaWatermark?: boolean;
  planExpiry?: Record<string, string>;
}): Promise<void> {
  if (patch.personaStyle) personaStyle = patch.personaStyle;
  if (typeof patch.personaWatermark === "boolean") personaWatermark = patch.personaWatermark;
  if (patch.planExpiry) {
    planExpiry = normalizePlanExpiryMap(patch.planExpiry);
    planExpirySyncedFromLocal = true;
    persistLocalPlanExpiry(planExpiry);
    renderTelemetry();
  }
  syncPersonaChrome(activeFeedItems().length > 0);
  if (patch.personaStyle !== undefined || patch.personaWatermark !== undefined) {
    renderFeed(true);
  }
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "set_ui_prefs",
      roomId: collabRoomId,
      ...patch,
    });
    if (res.uiPrefs) applyUiPrefs(res.uiPrefs);
  } catch {
    // Keep optimistic local visual preference if backend is older
  }
}

function openPersonaModal(key: PersonaKey, opener: HTMLElement): void {
  activePersonaModalKey = key;
  const asset = PERSONA_ASSETS[key];
  els.personaCardDialog.dataset.persona = key;
  els.personaCardStandImg.src = asset.stand;
  els.personaCardStandImg.alt = asset.name;
  els.personaCardEyebrow.textContent = asset.title;
  els.personaCardName.textContent = asset.name;
  els.personaCardTagline.textContent = asset.tagline;
  els.personaCardRole.textContent = getPersonaRoleText(key);
  els.personaCardModel.textContent = getPersonaModelText(key);
  els.personaCardStatus.textContent = getPersonaStatusText(key);

  const unavailableInMode =
    mode === "rollout" ||
    (mode === "claude" && key === "codex") ||
    (mode === "bridge" && key === "claude");
  const alreadyCommander = !unavailableInMode && getEffectiveTarget() === key;
  els.personaSetCommanderBtn.classList.toggle("hidden", unavailableInMode);
  els.personaSetCommanderBtn.disabled = alreadyCommander;
  els.personaSetCommanderBtn.textContent = alreadyCommander ? "✓ 当前主控/指挥端" : "设为当前指挥端";

  openFocusedDialog(els.personaModal, opener, els.closePersonaModalBtn);
}

function closePersonaModal(): void {
  activePersonaModalKey = null;
  closeFocusedDialog(els.personaModal);
}

function renderEmptyPersonaWelcome(container: HTMLElement): void {
  const keys: PersonaKey[] =
    mode === "claude"
      ? ["antigravity", "claude"]
      : mode === "bridge"
        ? ["antigravity", "codex"]
        : ["antigravity", "claude", "codex"];
  const effTarget = getEffectiveTarget();

  const wrap = document.createElement("div");
  wrap.className = "persona-welcome";

  const head = document.createElement("div");
  head.className = "persona-welcome-head";
  const title = document.createElement("div");
  title.className = "persona-welcome-title";
  title.textContent =
    mode === "claude"
      ? "Antigravity × Claude 双向协同就绪"
      : mode === "bridge"
        ? "Antigravity × Codex 双向协同就绪"
        : "多端协同台 · 三端就绪";
  const sub = document.createElement("div");
  sub.className = "persona-welcome-sub";
  sub.textContent = "点击角色卡可查看立绘与三视图设定图，或点击顶部状态胶囊一键切换谁指挥谁";
  head.appendChild(title);
  head.appendChild(sub);
  wrap.appendChild(head);

  const grid = document.createElement("div");
  grid.className = "persona-welcome-grid";

  for (const key of keys) {
    const asset = PERSONA_ASSETS[key];
    const isCmd = effTarget === key;
    const card = document.createElement("button");
    card.type = "button";
    card.className = `persona-roster-card${isCmd ? " is-commander" : ""}`;
    card.dataset.persona = key;
    card.dataset.dialogTrigger = JSON.stringify([collabRoomId, "welcome", key]);
    card.title = `点击查看 ${asset.name} 角色详情与设定图`;
    card.setAttribute("aria-haspopup", "dialog");

    const sWrap = document.createElement("div");
    sWrap.className = "persona-roster-sprite-wrap";
    const img = document.createElement("img");
    img.className = "persona-roster-sprite";
    img.src = asset.stand;
    img.alt = asset.name;
    sWrap.appendChild(img);
    card.appendChild(sWrap);

    const nm = document.createElement("div");
    nm.className = "persona-roster-name";
    nm.textContent = asset.name;
    card.appendChild(nm);

    const role = document.createElement("div");
    role.className = "persona-roster-role";
    role.textContent = isCmd ? `★ ${getPersonaRoleText(key)}` : getPersonaRoleText(key);
    card.appendChild(role);

    const mdl = document.createElement("div");
    mdl.className = "persona-roster-model";
    mdl.textContent = getPersonaModelText(key);
    card.appendChild(mdl);

    card.onclick = () => openPersonaModal(key, card);
    grid.appendChild(card);
  }

  wrap.appendChild(grid);
  container.innerHTML = "";
  container.appendChild(wrap);
}

let settingsContext = "";
function updateModeChrome(feedFollows = false): void {
  if (els.quickViewSelect.value !== mode) {
    els.quickViewSelect.value = mode;
  }
  const supportsSwarm = mode !== "rollout";
  els.tabStrip.classList.toggle("hidden", !supportsSwarm);
  swarmUi?.setVisible(supportsSwarm);
  const settingsOpen = !els.settingsModal.classList.contains("hidden");
  // The modal always hydrates on open. While editing, keep stable options (and
  // keyboard focus) intact until their backing settings actually change.
  const context = JSON.stringify([mode, collabRoomId, settingsOpen && [
    rooms, agSessions, ideConversations, agModels, codexModels, threadPermissions, selectedThreadId,
    agHealth.canCreateIdeConversation, agHealth.model, codexHealth, claudeHealth, configDefaults,
    autoFollow, collabTarget, collabPipelineMode, getEffectiveCommander(), agExecutor, agEngine,
    agPermMode, claudePermMode, claudeEngine, codexEngine, agModel, agEffort, claudeModel, claudeEffort,
    codexModel, codexEffort, codexServiceTier, roomCwd, wakeMode, maxRelayHops, relayHopCount,
    swarmMaxWorkers, swarmAutoNarrator, swarmAutoMonitor, swarmBlueprintBundle, currentDispatchPolicy(), timeZoneMode,
  ]]);
  if (settingsContext !== context || (settingsOpen && !feedFollows)) {
    settingsContext = context;
    syncSettingsControls();
  } else {
    updateTopBadges();
  }
  renderTabBar();
  updateRouteChip();
  renderTelemetry();
  if (!feedFollows) {
    syncSplitLayout();
    updateProgressStrip();
    syncPersonaChrome(activeFeedItems().length > 0);
  }
}

function formatElapsedDuration(totalSecs: number): string {
  const s = Math.max(0, Math.floor(totalSecs));
  if (s < 60) return `${s}s`;
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const rem = s % 60;
  const pad = (n: number) => String(n).padStart(2, "0");
  if (h > 0) return `${h}h ${pad(m)}m ${pad(rem)}s`;
  return `${m}m ${pad(rem)}s`;
}

function updateComposerSendLabel(): void {
  const interruptTurn = mode === "bridge" && codexEngine !== "cli" && activeTurnId &&
    (CODEX_MENTION_PREFIX_RE.test(composerMention) ||
      (getEffectiveTarget() === "codex" && !AG_MENTION_PREFIX_RE.test(composerMention)));
  const label = interruptTurn ? "插话" : "发送";
  syncLabel(els.sendBtnLabel, label);
}

function updateProgressStrip(): void {
  const isClaudeRunning = Boolean(hasActiveClaudeTask || claudeHealth.running);
  const isCodexRunning = Boolean(activeTurnId || codexCliRunning);
  const canInterruptAg = agHealth.running && agEngine !== "ide_chat";
  const canInterrupt =
    (mode === "collab" && (canInterruptAg || isCodexRunning || isClaudeRunning || hasPendingClaudeTask)) ||
    (mode === "claude" && (canInterruptAg || isClaudeRunning || hasPendingClaudeTask)) ||
    (mode === "bridge" && (canInterruptAg || isCodexRunning));
  els.interruptBtn.classList.toggle("hidden", !canInterrupt);
  updateComposerSendLabel();

  const codexStart = activeTurnId ? turnStartedAtMs : codexCliRunning ? codexCliStartedAtMs : null;
  const claudeStart = claudeHealth.activeStartedAtMs || claudeTaskStartedAtMs;
  const dotRunningNow = Boolean(dotHealth.running || dotLiveRunning);
  const dotStart = dotHealth.activeStartedAtMs || dotLiveStartedAtMs || null;
  const now = Date.now();
  for (const [key, label, start] of [
    ["antigravity", els.agTimerLabel, agHealth.running ? agHealth.activeStartedAtMs : null],
    ["claude", els.claudeTimerLabel, isClaudeRunning ? claudeStart : null],
    ["codex", els.timerLabel, isCodexRunning ? codexStart : null],
  ] as const) {
    if (!label.dataset.liveStartMs) {
      syncLabel(label, start ? formatElapsedDuration(Math.max(0, (now - start) / 1000)) : "");
    }
    const agent = dockAgents.get(key);
    if (agent) syncLabel(agent.timer, label.textContent || "");
  }
  syncLabel(els.dotTimerLabel, dotRunningNow && dotStart ? formatElapsedDuration(Math.max(0, (now - dotStart) / 1000)) : "");
  const gemRunningNow = Boolean(geminiHealth.running || geminiLiveRunning);
  const gemStart = geminiHealth.activeStartedAtMs || geminiLiveStartedAtMs || null;
  syncLabel(els.geminiTimerLabel, gemRunningNow && gemStart ? formatElapsedDuration(Math.max(0, (now - gemStart) / 1000)) : "");
}

function resetRollout(): void {
  rolloutFileId = "";
  rolloutNextLine = undefined;
  rolloutItems = [];
  rolloutMeta = {};
}

function setViewMode(next: Mode): void {
  if (mode === next) return;
  mode = next;
  viewGeneration++;
  resetTelemetry();
  resetRollout();
}

function setSelectedThread(next: string): void {
  if (selectedThreadId === next) return;
  selectedThreadId = next;
  viewGeneration++;
  resetTelemetry();
  activeTurnId = null;
  turnStartedAtMs = null;
  currentThreadMeta = {};
  pendingApprovals = [];
  pendingLocalUsers = [];
  lastKnownThreadUpdatedAt = 0;
  resetRollout();
}

function setBoundCodexThread(next: string): void {
  if (collabCodexThreadId === next) return;
  collabCodexThreadId = next;
  collabCodexCursor = 0;
  viewGeneration++;
  resetTelemetry();
}

function setSplitRoomIds(next: string[]): void {
  if (next.length === splitRoomIds.length && next.every((id, i) => id === splitRoomIds[i])) return;
  splitRoomIds = next;
  splitLayoutGeneration++;
  multiCodexCursor = 0;
}

function setSplitSlot(index: number, roomId: string): void {
  const next = [...splitRoomIds];
  next[index] = roomId;
  setSplitRoomIds(next);
}

function setDesiredSplitCount(next: 1 | 2 | 3): void {
  const previous = getEffectiveSplitCount();
  desiredSplitCount = next;
  if (getEffectiveSplitCount() !== previous) splitLayoutGeneration++;
  syncShellDock();
}

function readShellPreference(key: string): string | null {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function writeShellPreference(key: string, value: string): void {
  try {
    localStorage.setItem(key, value);
  } catch {
    // The UI still works in hosts with storage disabled.
  }
}

function isLayoutMode(value: unknown): value is LayoutMode {
  return value === "auto" || value === "portrait" || value === "landscape";
}

function setLayoutPreference(value: LayoutMode): void {
  layoutMode = value;
  writeShellPreference("hub.layoutMode", value);
  updateShellLayout();
}

function saveLayoutPreference(value: LayoutMode): void {
  layoutPrefPending = true;
  const id = ++layoutWriteId;
  const roomId = collabRoomId;
  setLayoutPreference(value);
  layoutWrite = layoutWrite.then(async () => {
    try {
      const res = await callTool("collab_set_pipeline", { action: "set_ui_prefs", roomId, layoutMode: value });
      const prefs = res.uiPrefs as { layoutMode?: unknown } | undefined;
      if (id === layoutWriteId && isLayoutMode(prefs?.layoutMode)) {
        layoutPrefPending = false;
        setLayoutPreference(prefs.layoutMode);
      }
    } catch {
      // Keep the local preference when the host cannot save it.
    }
  });
}

function getAutomaticShellLayout(width: number, height: number, previous: ShellLayout): ShellLayout {
  if ((width >= 900 && height < 500) || (previous === "short" && height < 540)) return "short";
  const ratio = width / height;
  if (previous === "landscape") {
    return width >= 868 && height >= 500 && ratio >= 1.05 ? "landscape" : "portrait";
  }
  return width >= 932 && height >= 540 && ratio >= 1.15 ? "landscape" : "portrait";
}

function isRailCollapsed(): boolean {
  return railPreference === null ? shellTier === "m" : railPreference === "true";
}

function isDockCollapsed(): boolean {
  return dockCollapsedByUser || getEffectiveSplitCount() >= 2;
}

function syncShellDock(): void {
  const split = getEffectiveSplitCount() >= 2;
  const collapsed = isDockCollapsed();
  const dock = els.appShell;
  const dockState = collapsed ? "collapsed" : "expanded";
  if (dock.dataset.dock !== dockState) dock.dataset.dock = dockState;
  const expandedWidth = shellWidths[shellTier].dock;
  const dockWidth = `${collapsed ? dockCollapsedWidth : expandedWidth}px`;
  if (dock.style.getPropertyValue("--dock-w") !== dockWidth) dock.style.setProperty("--dock-w", dockWidth);
  const panelWidth = `${expandedWidth}px`;
  if (dock.style.getPropertyValue("--dock-expanded-w") !== panelWidth) dock.style.setProperty("--dock-expanded-w", panelWidth);
  if (!collapsed || shellLayout !== "landscape") {
    dockOverlayOpener = null;
    delete dock.dataset.dockOverlay;
  }
  const overlay = dock.dataset.dockOverlay === "open";
  els.shellDockClose.classList.toggle("hidden", !overlay);
  els.shellDockToggle.classList.toggle("hidden", split);
  const label = collapsed ? "固定展开右栏" : "收起右栏";
  if (els.shellDockToggle.getAttribute("aria-label") !== label) {
    els.shellDockToggle.setAttribute("aria-label", label);
    els.shellDockToggle.title = label;
    els.shellDockToggle.textContent = collapsed ? "‹" : "›";
  }
  els.shellDockExpandBtn.classList.toggle("hidden", split);
}

function openDockOverlay(opener: HTMLElement, focus?: HTMLElement | null): void {
  if (shellLayout !== "landscape" || !isDockCollapsed()) return;
  if (els.appShell.dataset.dockOverlay !== "open" || els.shellDockCompact.contains(opener)) {
    dockOverlayOpener = opener;
  }
  els.appShell.dataset.dockOverlay = "open";
  syncShellDock();
  focus?.focus({ preventScroll: true });
}

function closeDockOverlay(restoreFocus = true): void {
  if (els.appShell.dataset.dockOverlay !== "open") return;
  const opener = dockOverlayOpener;
  delete els.appShell.dataset.dockOverlay;
  dockOverlayOpener = null;
  syncShellDock();
  if (restoreFocus && opener?.isConnected) opener.focus({ preventScroll: true });
}

function setSwarmWide(open: boolean, focusToggle = true): void {
  if (open && (shellLayout !== "landscape" || swarmUi?.getTab() === "chat")) return;
  if ((els.appShell.dataset.swarmWide === "true") === open) return;
  if (open) els.appShell.dataset.swarmWide = "true";
  else delete els.appShell.dataset.swarmWide;
  (open || shellLayout !== "landscape" ? els.feedStage : els.shellDockContent).appendChild(els.swarmWorkspace);
  swarmUi?.setWide(open);
  syncSplitLayout(false);
  updateScrollButtonUI();
  if (focusToggle) els.swarmWideToggle.focus({ preventScroll: true });
}

function updateShellLayout(width = paneWidthPx, height = paneHeightPx, previousSplit = getEffectiveSplitCount()): void {
  const previousLayout = shellLayout;
  const active = document.activeElement;
  const swarmHasFocus = (active instanceof HTMLElement || active instanceof SVGElement) && els.swarmWorkspace.contains(active);
  paneWidthPx = width;
  paneHeightPx = height;
  automaticShellLayout = getAutomaticShellLayout(width, height, automaticShellLayout);
  const fallback = layoutMode === "landscape" && width < 760;
  const forceShort = height < 500 || (previousLayout === "short" && height < 540) || automaticShellLayout === "short";
  shellLayout = layoutMode === "portrait" ? "portrait"
    : layoutMode === "landscape" && !fallback
      ? forceShort ? "short" : "landscape"
      : automaticShellLayout;
  shellTier = width >= 1920 ? "xl" : width >= 1280 ? "l" : "m";

  const shell = els.appShell;
  const modeChanged = shell.dataset.layout !== shellLayout;
  if (modeChanged) shell.dataset.layout = shellLayout;
  if (shell.dataset.tier !== shellTier) shell.dataset.tier = shellTier;
  const collapsed = isRailCollapsed();
  const rail = collapsed ? "collapsed" : "expanded";
  const railChanged = shell.dataset.rail !== rail;
  if (railChanged) shell.dataset.rail = rail;
  const railWidth = `${collapsed ? railCollapsedWidth : shellWidths[shellTier].rail}px`;
  if (shell.style.getPropertyValue("--rail-w") !== railWidth) shell.style.setProperty("--rail-w", railWidth);
  if (modeChanged || railChanged) {
    const railLabel = collapsed ? "展开频道栏" : "收起频道栏";
    els.shellRailToggle.setAttribute("aria-label", railLabel);
    els.shellRailToggle.setAttribute("aria-expanded", String(!collapsed));
    els.shellRailToggle.title = railLabel;
    els.shellRailToggle.firstElementChild!.textContent = collapsed ? "›" : "‹";
    els.tabList.setAttribute("aria-orientation", shellLayout === "landscape" ? "vertical" : "horizontal");
  }

  if (modeChanged && previousLayout !== shellLayout) {
    const docked = shellLayout === "landscape";
    const destination = docked ? els.shellDockContent : els.feedStage;
    if (!docked) {
      delete shell.dataset.swarmWide;
      swarmUi?.setWide(false);
    }
    destination.appendChild(els.swarmWorkspace);
    swarmUi?.setDocked(docked);
  }
  if (modeChanged) syncTrioBackground();
  if (shellLayout === "landscape" && swarmHasFocus && isDockCollapsed() && !dockOverlayOpener) {
    const opener = els.shellDockCompact.querySelector<HTMLElement>('[data-dock-tab="' + swarmUi?.getTab() + '"]');
    if (opener) openDockOverlay(opener);
  }
  if (shellLayout === "landscape" && collapsed && renamingTabRoomId) {
    els.tabList.querySelector(".tab-rename-input")?.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
  }
  syncShellDock();

  const nextSplit = getEffectiveSplitCount();
  if (nextSplit !== previousSplit) {
    splitLayoutGeneration++;
    renderedSplitKey = "";
    markVisibleRoomsSeen();
    renderTabBar();
    syncSplitLayout(true);
    updateRouteChip();
    if (nextSplit >= 2) void pollSecondarySplitRooms();
  } else if (modeChanged || railChanged) {
    renderTabBar();
    syncSplitLayout();
    updateScrollButtonUI();
  }
  if (modeChanged && previousLayout === "short") autoResizeComposer();
  if (modeChanged && swarmHasFocus && active.isConnected) active.focus({ preventScroll: true });
  updateTabScrollControls();
  updateTabAddPopoverHeight();
  for (const button of layoutButtons) {
    const checked = button.dataset.layoutMode === layoutMode;
    button.classList.toggle("active", checked);
    button.setAttribute("aria-pressed", String(checked));
  }
  const label = shellLayout === "landscape" ? "横屏" : shellLayout === "short" ? "矮横屏" : "竖屏";
  els.layoutModeStatus.textContent = `当前：${label} · ${width}×${height}${fallback
    ? ` · 当前宽度不足，已按${label}显示` : ""}`;
}

function setPaneThread(cache: RoomPaneCache, threadId: string): void {
  if (cache.codexThreadId === threadId) return;
  cache.codexThreadId = threadId;
  cache.bindingGeneration++;
}

function setCurrentRoom(roomId: string): void {
  if (roomId === collabRoomId) return;
  cancelRoomConfirmations();
  const previousDraft = currentDraft();
  if (previousDraft.text || previousDraft.images.length) roomDrafts.set(collabRoomId, previousDraft);
  collabRoomId = roomId;
  confirmedSettings = null;
  roomSelectionGeneration++;
  viewGeneration++;
  taskTokenMap = {};
  turnUsageByTurnId = new Map();
  claudeLiveRunning = false;
  claudeLiveTaskId = agLiveTaskId = "";
  claudeLiveStartedAtMs = 0;
  claudeLiveTurnUsage = agLiveTurnUsage = null;
  resetTelemetry();
  renderRoomDraft(roomDrafts.get(roomId));
  roomDrafts.delete(roomId);
  els.sendBtn.disabled = sendingRooms.has(roomId);
  codexCliRunning = false;
  codexCliStartedAtMs = 0;
  const nextRoom = rooms.find((r) => r.id === roomId);
  roomCwd = nextRoom?.cwd || "";
  codexServiceTier = nextRoom?.codexServiceTier || "";
  swarmMaxWorkers = seatLimit(nextRoom?.swarmMaxWorkers);
  swarmBlueprintBundle = null;
  swarmUi?.resetRoomControls();
  resetGitPanel();
  resetRollout();
  pendingApprovals = [];
}

function resetGitPanel(): void {
  gitPanelUi?.resetWorkspace();
  if (swarmUi?.getTab() === "git") void gitPanelUi?.refresh(true);
}

function cancelRoomConfirmations(): void {
  if (!els.deleteRoomBtn || !els.clearRoomMsgsBtn) return;
  for (const btn of roomConfirmations.keys()) {
    btn.textContent = btn === els.deleteRoomBtn ? "删除频道" : "清空消息";
  }
  roomConfirmations.clear();
}

function confirmRoomAction(btn: HTMLButtonElement, label: string): boolean {
  const before = roomConfirmations.get(btn);
  cancelRoomConfirmations();
  if (before && before.until > Date.now() && isCurrentRoom(before.room, before.generation)) return true;
  const entry = { room: collabRoomId, generation: roomSelectionGeneration, until: Date.now() + 3500 };
  roomConfirmations.set(btn, entry);
  btn.textContent = label;
  window.setTimeout(() => {
    if (roomConfirmations.get(btn) === entry) cancelRoomConfirmations();
  }, 3500);
  return false;
}

function isCurrentRoom(roomId: string, generation: number): boolean {
  return collabRoomId === roomId && roomSelectionGeneration === generation;
}

async function saveRoomSettings(
  patch: Record<string, unknown>,
  quiet = false,
  originRoomId = collabRoomId,
  originGeneration = roomSelectionGeneration
): Promise<boolean> {
  const request = ++roomSettingsGeneration;
  const context = viewGeneration;
  collabPollGeneration++;
  splitPollGeneration++;
  const pending = roomSettingsWrites.get(originRoomId);
  const write = Promise.resolve(pending).catch(() => undefined)
    .then(() => callTool("collab_set_pipeline", { ...patch, roomId: originRoomId }));
  roomSettingsWrites.set(originRoomId, write);
  try {
    const res = await write;
    const rm = res.room && typeof res.room === "object" ? res.room as Record<string, unknown> : null;
    if (res.ok !== true || !rm || rm.id !== originRoomId) {
      throw new Error(String(res.error || "后端未确认当前频道设置"));
    }
    const mismatch = Object.keys(patch).filter((key) => rm[key] !== patch[key]);
    if (mismatch.length) throw new Error(`后端未保存 ${mismatch.join("、")}，请检查插件版本或刷新设置`);
    // Writes are serialized per room. Even if a newer change is queued, a
    // confirmed write is the rollback point should that newer change fail.
    if (isCurrentRoom(originRoomId, originGeneration)) confirmedSettings = { ...rm };
    if (request !== roomSettingsGeneration || context !== viewGeneration || !isCurrentRoom(originRoomId, originGeneration)) {
      return false;
    }
    collabPollGeneration++;
    splitPollGeneration++;
    if (Array.isArray(res.rooms)) rooms = res.rooms as RoomSummary[];
    if (Array.isArray(res.agSessions)) agSessions = res.agSessions as AgSessionSummary[];
    if (Array.isArray(res.ideConversations)) ideConversations = res.ideConversations as IdeConversationSummary[];
    if (res.health) applyHealthBundle(res.health);
    applyRoomFields(rm, false);
    updateModeChrome();
    if (!quiet) showTransientHint("设置已保存", 2000);
    return true;
  } catch (err) {
    if (request === roomSettingsGeneration && context === viewGeneration && isCurrentRoom(originRoomId, originGeneration)) {
      if (confirmedSettings?.id === originRoomId) {
        applyRoomFields(confirmedSettings, "viewMode" in patch);
      }
      updateModeChrome();
      showTransientHint(`保存失败: ${String(err)}`, 4000);
    }
    return false;
  } finally {
    if (roomSettingsWrites.get(originRoomId) === write) roomSettingsWrites.delete(originRoomId);
  }
}

function applyRoomFields(room: Record<string, unknown>, allowViewSwitch: boolean): void {
  if (typeof room.id === "string") setCurrentRoom(room.id);
  if (room.id === collabRoomId) confirmedSettings = { ...room };
  if (typeof room.codexThreadId === "string" && room.codexThreadId !== collabCodexThreadId) {
    setBoundCodexThread(room.codexThreadId);
    if (!explicitThreadArg && mode !== "rollout") {
      setSelectedThread(collabCodexThreadId);
      currentThreadMeta = {};
      bridgeItems = [];
      bridgeItemIndex = new Map();
      pendingApprovals = [];
      activeTurnId = null;
      turnStartedAtMs = null;
    }
  }
  if (typeof room.pipelineMode === "string") collabPipelineMode = room.pipelineMode;
  if (room.commander === "antigravity" || room.commander === "claude" || room.commander === "codex") {
    roomCommander = room.commander;
  } else if (typeof room.commander === "string" && room.commander === "") {
    roomCommander = "";
  }
  if (room.defaultTarget === "antigravity" || room.defaultTarget === "claude" || room.defaultTarget === "codex" || room.defaultTarget === "dot" || room.defaultTarget === "gemini") {
    collabTarget = room.defaultTarget;
  }
  if (room.agEngine === "ide_chat" || room.agEngine === "agy_cli") {
    agEngine = room.agEngine;
  }
  if (room.agExecutor === "codex" || room.agExecutor === "claude" || room.agExecutor === "antigravity" || room.agExecutor === "auto") {
    agExecutor = room.agExecutor;
  }
  if (room.claudeEngine === "desktop" || room.claudeEngine === "cli") {
    claudeEngine = room.claudeEngine;
  }
  if (room.claudePermMode === "readonly_plan" || room.claudePermMode === "full_access") {
    claudePermMode = room.claudePermMode;
  }
  if (typeof room.claudeCliSessionId === "string") {
    claudeCliSessionId = room.claudeCliSessionId;
  }
  if (room.codexEngine === "app_server" || room.codexEngine === "cli") {
    codexEngine = room.codexEngine;
  }
  if (typeof room.codexCliSessionId === "string") {
    codexCliSessionId = room.codexCliSessionId;
  }
  if (typeof room.swarmMaxWorkers === "number" && Number.isFinite(room.swarmMaxWorkers)) {
    swarmMaxWorkers = seatLimit(room.swarmMaxWorkers);
  }
  if (typeof room.swarmAutoMonitor === "boolean") {
    swarmAutoMonitor = room.swarmAutoMonitor;
  }
  if (typeof room.swarmAutoNarrator === "boolean") {
    swarmAutoNarrator = room.swarmAutoNarrator;
  }
  if (typeof room.agIdeConversationId === "string") {
    agIdeConversationId = room.agIdeConversationId;
  }
  if (typeof room.agConversationId === "string") agConversationId = room.agConversationId;
  if (typeof room.agModel === "string" && room.agModel) agModel = room.agModel;
  if (typeof room.agEffort === "string") agEffort = room.agEffort;
  if (room.agOrchestrateMode === "auto_orchestrate" || room.agOrchestrateMode === "confirm_before_dispatch") {
    agOrchestrateMode = room.agOrchestrateMode;
  }
  if (room.agPermMode === "readonly_commander" || room.agPermMode === "full_access") {
    agPermMode = room.agPermMode;
  }
  if (room.wakeMode === "auto" || room.wakeMode === "manual") {
    wakeMode = room.wakeMode;
  }
  if (typeof room.autoMentionAgOnCodexDone === "boolean") {
    autoMentionAgOnCodexDone = room.autoMentionAgOnCodexDone;
  }
  if (typeof room.maxRelayHops === "number" && Number.isFinite(room.maxRelayHops)) {
    maxRelayHops = Math.max(0, Math.floor(room.maxRelayHops));
  }
  if (typeof room.relayHopCount === "number" && Number.isFinite(room.relayHopCount)) {
    relayHopCount = Math.max(0, Math.floor(room.relayHopCount));
  }
  if (typeof room.claudeModel === "string") claudeModel = room.claudeModel;
  if (typeof room.claudeEffort === "string") claudeEffort = room.claudeEffort;
  if (typeof room.codexModel === "string") codexModel = room.codexModel;
  if (typeof room.codexEffort === "string") codexEffort = room.codexEffort;
  if (typeof room.codexServiceTier === "string") codexServiceTier = room.codexServiceTier;
  syncCodexServiceTierUi();
  if (room.timeZoneMode === "utc8" || room.timeZoneMode === "local") {
    const changed = timeZoneMode !== room.timeZoneMode;
    timeZoneMode = room.timeZoneMode;
    if (changed) resetTelemetry();
  }
  if (typeof room.codexApprovalPolicy === "string" && room.codexApprovalPolicy) {
    threadPermissions.approvalPolicy = room.codexApprovalPolicy;
  }
  if (typeof room.codexSandbox === "string" && room.codexSandbox) {
    threadPermissions.sandbox = room.codexSandbox;
  }
  if (typeof room.cwd === "string" && room.cwd !== roomCwd) {
    roomCwd = room.cwd;
    resetGitPanel();
  }
  if (
    allowViewSwitch &&
    !explicitThreadArg &&
    (room.viewMode === "collab" || room.viewMode === "bridge" || room.viewMode === "claude" || room.viewMode === "rollout")
  ) {
    setViewMode(room.viewMode);
  }
}

function formatCompactTokens(n: number): string {
  if (!Number.isFinite(n) || n <= 0) return "0";
  if (n >= 1_000_000_000) return `${(n / 1_000_000_000).toFixed(1)}B`;
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return String(Math.round(n));
}

function formatExactInt(n: number): string {
  if (!Number.isFinite(n) || n <= 0) return "0";
  return Math.round(n).toLocaleString("en-US");
}

function formatDurationMs(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return "";
  if (ms < 1000) return `${(ms / 1000).toFixed(1)}s`;
  return formatElapsedDuration(Math.round(ms / 1000));
}

function parseTurnUsage(raw: unknown): TurnUsage | undefined {
  if (!raw || typeof raw !== "object") return undefined;
  const u = raw as Record<string, unknown>;
  const total = Number(u.totalTokens || 0);
  const rate = Number(u.tokPerSec || 0);
  if (!Number.isFinite(total) || !Number.isFinite(rate) || total < 0 || rate < 0) return undefined;
  const startedAtMs = typeof u.startedAtMs === "number" && u.startedAtMs > 0 ? u.startedAtMs : undefined;
  const durationMs = typeof u.durationMs === "number" && u.durationMs > 0 ? u.durationMs : undefined;
  const model = typeof u.model === "string" && u.model ? u.model : undefined;
  const effort = typeof u.effort === "string" && u.effort ? u.effort : undefined;
  if (total <= 0 && rate <= 0 && !durationMs && !startedAtMs && !model) return undefined;
  return {
    provider: typeof u.provider === "string" ? u.provider : undefined,
    totalTokens: total,
    inputTokens: typeof u.inputTokens === "number" ? u.inputTokens : undefined,
    uncachedInputTokens: typeof u.uncachedInputTokens === "number" ? u.uncachedInputTokens : undefined,
    cachedInputTokens: typeof u.cachedInputTokens === "number" ? u.cachedInputTokens : undefined,
    outputTokens: typeof u.outputTokens === "number" ? u.outputTokens : undefined,
    cacheHitPct: typeof u.cacheHitPct === "number" ? u.cacheHitPct : undefined,
    tokPerSec: rate,
    model,
    effort,
    estimated: Boolean(u.estimated),
    running: Boolean(u.running),
    turnId: typeof u.turnId === "string" ? u.turnId : undefined,
    startedAtMs,
    durationMs,
  };
}

function formatTurnUsageTooltip(u: TurnUsage): string {
  const parts: string[] = [];
  const prefix = u.estimated ? "~" : "";
  if (u.totalTokens > 0) {
    parts.push(`本轮总计: ${prefix}${formatExactInt(u.totalTokens)} tok`);
  }
  if (u.inputTokens !== undefined && u.inputTokens > 0) {
    parts.push(`输入: ${prefix}${formatExactInt(u.inputTokens)}`);
  }
  if (u.cachedInputTokens !== undefined && u.cachedInputTokens > 0) {
    const pct = u.cacheHitPct !== undefined ? ` (${u.cacheHitPct.toFixed(1)}%)` : "";
    parts.push(`缓存读取: ${formatExactInt(u.cachedInputTokens)}${pct}`);
  }
  if (u.outputTokens !== undefined && u.outputTokens > 0) {
    parts.push(`输出: ${prefix}${formatExactInt(u.outputTokens)}`);
  }
  if (u.tokPerSec > 0) {
    parts.push(`输出速度: ${prefix}${u.tokPerSec.toFixed(1)} tok/s`);
  }
  if (u.running && u.startedAtMs && u.startedAtMs > 0) {
    parts.push(`已运行: ${formatElapsedDuration(Math.max(0, (Date.now() - u.startedAtMs) / 1000))}`);
  } else if (u.durationMs && u.durationMs > 0) {
    parts.push(`本轮耗时: ${formatDurationMs(u.durationMs)}`);
  }
  if (u.model) {
    parts.push(`模型: ${u.model}${u.effort ? ` (${u.effort})` : ""}`);
  }
  if (u.estimated) {
    parts.push("用量为估算值，以最终回执为准");
  }
  return parts.join(" · ");
}

function telemetryThreadId(): string {
  if (mode === "rollout") return selectedThreadId || String(rolloutMeta.id || "");
  return mode === "bridge" ? selectedThreadId : collabCodexThreadId;
}

function setUsageRefreshing(pending: boolean): void {
  for (const button of [els.refreshQuotaBtn, els.refreshUsageBtn]) {
    button.disabled = pending;
    button.textContent = pending ? "刷新中…" : "↻ 刷新";
  }
}

function resetTelemetry(): void {
  quotaRefreshGeneration++;
  setUsageRefreshing(false);
  selectedContextProvider = selectedSpeedProvider = "";
  if (!telemetryData) return;
  telemetryData = null;
  renderTelemetry();
}

function applyTelemetryData(raw: unknown): boolean {
  if (!raw || typeof raw !== "object") return false;
  const t = raw as TelemetrySummary;
  if (!Number.isFinite(t.session?.totalTokens)) return false;
  if (t.roomId !== undefined && t.roomId !== collabRoomId) return false;
  if (t.threadId !== undefined && t.threadId !== telemetryThreadId()) return false;
  if (t.asOfMs && telemetryData?.asOfMs && t.asOfMs < telemetryData.asOfMs) return false;
  telemetryData = {
    ...t, liveTurn: parseTurnUsage(t.liveTurn), agLiveTurn: parseTurnUsage(t.agLiveTurn),
  };
  renderTelemetry();
  return true;
}

let lastTelemetryRender = "";
function renderTelemetry(): void {
  // Tooltips and reset labels use minute precision. Data, scope, and model changes
  // still invalidate immediately, including a corrected summary with the same timestamp.
  const renderKey = JSON.stringify([telemetryData, mode, collabRoomId, collabTarget, agEngine, agHealth.model,
    agModel, agExecutor, claudeEngine, modelScope, timeZoneMode, planExpiry, Math.floor(Date.now() / 60000),
    els.speedPopover.classList.contains("hidden"), els.contextPopover.classList.contains("hidden"),
    Boolean(quotaHoverCardsList), dockAgents.size]);
  if (lastTelemetryRender === renderKey) return;
  lastTelemetryRender = renderKey;
  const s = telemetryData?.session ?? {
    totalTokens: 0,
    inputTokens: 0,
    uncachedInputTokens: 0,
    cachedInputTokens: 0,
    outputTokens: 0,
    cacheHitPct: 0,
    contextTokens: 0,
    contextWindow: 0,
    contextUsedPct: 0,
  };
  const speed = telemetryData?.currentTokPerSec ?? 0;
  const isLiveSpeed = telemetryData?.currentTokPerSecLive === true;
  const warnings = Array.isArray(telemetryData?.warnings) ? telemetryData.warnings.filter(Boolean) : [];
  const incomplete = Boolean(telemetryData?.incomplete || warnings.length);
  const ctxPct = Math.max(0, Math.min(100, Math.round(s.contextUsedPct ?? 0)));

  // Image 2: Bottom composer telemetry bar (hide 0.0 tok/s cleanly when no speed available)
  if (speed > 0) {
    els.teleSpeedWrap.classList.remove("hidden");
    els.teleSpeedWrap.classList.toggle("is-live", isLiveSpeed);
    const liveSource = telemetryData?.agLiveTurn?.tokPerSec ? telemetryData.agLiveTurn : telemetryData?.liveTurn;
    els.teleSpeedVal.textContent = `${isLiveSpeed && liveSource?.estimated ? "~" : ""}${speed.toFixed(1)}`;
    els.teleSpeedWrap.title = isLiveSpeed
      ? "实时流式生成速度 · 点击展开会话统计"
      : "最近一轮生成速率 · 点击展开会话统计";
  } else if (telemetryData?.sessionStats?.byProvider && Object.keys(telemetryData.sessionStats.byProvider).length > 0) {
    els.teleSpeedWrap.classList.remove("hidden");
    els.teleSpeedWrap.classList.remove("is-live");
    els.teleSpeedVal.textContent = "—";
    els.teleSpeedWrap.title = "点击展开会话速率与耗时统计";
  } else {
    els.teleSpeedWrap.classList.add("hidden");
    els.teleSpeedWrap.classList.remove("is-live");
  }
  if (!els.speedPopover.classList.contains("hidden")) {
    renderSpeedPopover();
  }
  els.teleTotalVal.textContent = telemetryData ? `${formatCompactTokens(s.totalTokens)} tok${incomplete ? " *" : ""}` : "— tok";
  els.teleTotalVal.classList.toggle("is-incomplete", incomplete);
  const usageScope = mode === "collab" ? "当前频道" : "当前会话";
  els.teleToggleBtn.title = !telemetryData ? `正在读取${usageScope}用量` :
    `${incomplete ? "统计不完整 · " : ""}${usageScope} ${formatExactInt(s.totalTokens)} tok，含缓存输入及输出 · 点击查看明细`;
  els.teleCacheVal.textContent = telemetryData ? `${(s.cacheHitPct ?? 0).toFixed(1)}%` : "—";
  const ctxProvRaw = String(s.contextProvider || telemetryData?.contextBreakdown?.activeProvider || "");
  const ctxProvLbl =
    ctxProvRaw === "claude"
      ? "Claude"
      : ctxProvRaw === "antigravity"
        ? "Antigravity"
        : ctxProvRaw === "codex"
          ? "Codex"
          : "";
  els.teleCtxVal.textContent = telemetryData && s.contextWindow > 0 && s.contextTokens > 0 ? `${ctxPct}%` : "—";
  els.teleCtxRing.style.setProperty("--pct", `${ctxPct}%`);
  els.teleCtxWrap.title =
    s.contextWindow > 0 && s.contextTokens > 0
      ? `${ctxProvLbl ? `${ctxProvLbl} ` : ""}上下文窗口占用: ${formatExactInt(s.contextTokens)} / ${formatExactInt(s.contextWindow)} (${(s.contextUsedPct ?? 0).toFixed(1)}%) · 点击查看分布采样`
      : "点击查看上下文窗口分布与采样明细";
  if (!els.contextPopover.classList.contains("hidden")) {
    renderContextPopover();
  }

  // Popover & Hover Card: Unified Dual-Track Visual Quota Cards (AG Gemini + AG Claude/GPT + Claude + Codex)
  type QuotaTone = "ok" | "warn" | "danger" | "muted";
  interface QuotaBarSpec {
    label: string;
    pct: number;
    tone: QuotaTone;
    resetText: string;
  }
  interface QuotaCardSpec {
    dotClass: "ag" | "claude" | "codex";
    providerKey: PlanExpiryProvider;
    showExpirySlot: boolean;
    title: string;
    expiryText: string;
    expiryTone: QuotaTone;
    expiryTip?: string;
    bars: QuotaBarSpec[];
    statusText?: string;
    statusTone?: QuotaTone;
    tip?: string;
  }

  const quotaPctTone = (pct: number | null | undefined): QuotaTone => {
    if (typeof pct !== "number" || !Number.isFinite(pct)) return "muted";
    if (pct < 20) return "danger";
    if (pct < 50) return "warn";
    return "ok";
  };

  const formatResetCompact = (epochSec?: number | null): string => {
    if (!epochSec || !Number.isFinite(epochSec) || epochSec <= 86400) return "";
    const tsMs = epochSec * 1000;
    const p = getClockParts(tsMs);
    if (!p) return "";
    const pad = (n: number) => String(n).padStart(2, "0");
    const diffSec = Math.round((tsMs - Date.now()) / 1000);
    if (diffSec <= 0) return "已重置";
    if (diffSec < 24 * 3600) {
      const h = Math.floor(diffSec / 3600);
      const m = Math.floor((diffSec % 3600) / 60);
      return h > 0 ? `${h}h${pad(m)}m 后` : `${Math.max(1, m)}m 后`;
    }
    return `${pad(p.mo)}/${pad(p.da)} ${pad(p.h)}:${pad(p.mi)}`;
  };

  const formatPlanExpiryBadge = (
    manualDate?: string,
    autoEpochSec?: number | null,
  ): { text: string; tone: QuotaTone; tip: string } => {
    let isoDate = manualDate && /^\d{4}-\d{2}-\d{2}$/.test(manualDate) ? manualDate : "";
    let isAuto = false;
    if (!isoDate && autoEpochSec && Number.isFinite(autoEpochSec) && autoEpochSec > 86400) {
      const ap = getClockParts(autoEpochSec * 1000);
      if (ap) {
        const pad = (n: number) => String(n).padStart(2, "0");
        isoDate = `${ap.y}-${pad(ap.mo)}-${pad(ap.da)}`;
        isAuto = true;
      }
    }
    if (!isoDate) return { text: "", tone: "muted", tip: "" };
    const [yy, mm, dd] = isoDate.split("-").map((x) => Number(x));
    const nowP = getClockParts(Date.now());
    const todayUtc = nowP
      ? Date.UTC(nowP.y, nowP.mo - 1, nowP.da)
      : Date.UTC(new Date().getFullYear(), new Date().getMonth(), new Date().getDate());
    const targetUtc = Date.UTC(yy, mm - 1, dd);
    const diffDays = Math.round((targetUtc - todayUtc) / 86400000);
    const md = `${String(mm).padStart(2, "0")}/${String(dd).padStart(2, "0")}`;
    const srcTag = isAuto ? "（自动读取）" : "";
    if (diffDays < 0) {
      return {
        text: `已过期 ${md}`,
        tone: "danger",
        tip: `套餐到期：${isoDate}（已过期 ${Math.abs(diffDays)} 天）${srcTag}`,
      };
    }
    if (diffDays === 0) {
      return { text: "今日到期", tone: "danger", tip: `套餐到期：${isoDate}（今日到期）${srcTag}` };
    }
    if (diffDays === 1) {
      return { text: "明日到期", tone: "danger", tip: `套餐到期：${isoDate}（明日到期）${srcTag}` };
    }
    const tone: QuotaTone = diffDays <= 5 ? "warn" : "muted";
    return {
      text: `到期 ${md} · 剩${diffDays}天`,
      tone,
      tip: `套餐到期：${isoDate}（剩余 ${diffDays} 天）${srcTag}`,
    };
  };

  const formatResetChipTag = (epochSec?: number | null): string => {
    if (!epochSec || !Number.isFinite(epochSec) || epochSec <= 86400) return "";
    const tsMs = epochSec * 1000;
    const p = getClockParts(tsMs);
    if (!p) return "";
    const pad = (n: number) => String(n).padStart(2, "0");
    const diffSec = Math.round((tsMs - Date.now()) / 1000);
    if (diffSec <= 0) return "";
    if (diffSec < 24 * 3600) {
      const h = Math.floor(diffSec / 3600);
      const m = Math.floor((diffSec % 3600) / 60);
      return h > 0 ? `${h}h${pad(m)}m后` : `${Math.max(1, m)}m后`;
    }
    return `${pad(p.mo)}/${pad(p.da)} ${pad(p.h)}:${pad(p.mi)}`;
  };

  const pickMinPct = (a: number | null | undefined, b: number | null | undefined): number | null => {
    const hasA = typeof a === "number" && Number.isFinite(a);
    const hasB = typeof b === "number" && Number.isFinite(b);
    if (hasA && hasB) return Math.min(a as number, b as number);
    if (hasA) return a as number;
    if (hasB) return b as number;
    return null;
  };

  const buildBars = (
    fiveRem: number | null | undefined,
    fiveResetSec: number | null | undefined,
    sevenRem: number | null | undefined,
    sevenResetSec: number | null | undefined,
  ): QuotaBarSpec[] => {
    const out: QuotaBarSpec[] = [];
    if (typeof fiveRem === "number" && Number.isFinite(fiveRem)) {
      const clamped = Math.max(0, Math.min(100, fiveRem));
      const rst = formatResetCompact(fiveResetSec) || (clamped >= 100 ? "满额" : "—");
      out.push({ label: "5h", pct: clamped, tone: quotaPctTone(clamped), resetText: rst });
    }
    if (typeof sevenRem === "number" && Number.isFinite(sevenRem)) {
      const clamped = Math.max(0, Math.min(100, sevenRem));
      const rst = formatResetCompact(sevenResetSec) || (clamped >= 100 ? "满额" : "—");
      out.push({ label: "7天", pct: clamped, tone: quotaPctTone(clamped), resetText: rst });
    }
    return out;
  };

  const agExp = formatPlanExpiryBadge(planExpiry.ag, null);
  const claudeExp = formatPlanExpiryBadge(planExpiry.claude, null);
  const codexExp = formatPlanExpiryBadge(planExpiry.codex, telemetryData?.quota?.planExpiresAt ?? null);

  const quotaCards: QuotaCardSpec[] = [];

  // 1) Antigravity Gemini & Claude/GPT buckets
  const agQ = telemetryData?.agQuota;
  const agGem = agQ?.gemini;
  const ag3p = agQ?.thirdParty;
  let agGemMin: number | null = null;
  let ag3pMin: number | null = null;
  let agGemResetSec = 0;
  let ag3pResetSec = 0;

  if (agGem && (typeof agGem.fiveHourRemainingPct === "number" || typeof agGem.weeklyRemainingPct === "number")) {
    agGemMin = pickMinPct(agGem.fiveHourRemainingPct, agGem.weeklyRemainingPct);
    agGemResetSec = Number(agGem.fiveHourResetsAt || agGem.weeklyResetsAt || 0);
    const r5 = agGem.fiveHourResetsAt ? `5h 重置：${formatFullDateTime(agGem.fiveHourResetsAt * 1000)}` : "";
    const r7 = agGem.weeklyResetsAt ? `7天 重置：${formatFullDateTime(agGem.weeklyResetsAt * 1000)}` : "";
    quotaCards.push({
      dotClass: "ag",
      providerKey: "ag",
      showExpirySlot: true,
      title: "AG · Gemini",
      expiryText: agExp.text,
      expiryTone: agExp.tone,
      expiryTip: agExp.tip,
      bars: buildBars(agGem.fiveHourRemainingPct, agGem.fiveHourResetsAt, agGem.weeklyRemainingPct, agGem.weeklyResetsAt),
      tip: ["Antigravity Gemini 配额池", r5, r7, agExp.tip].filter(Boolean).join("\n"),
    });
  } else {
    quotaCards.push({
      dotClass: "ag",
      providerKey: "ag",
      showExpirySlot: true,
      title: "AG · Gemini",
      expiryText: agExp.text,
      expiryTone: agExp.tone,
      expiryTip: agExp.tip,
      bars: [],
      statusText: "点击右上角 ↻ 刷新拉取实时额度",
      statusTone: "muted",
      tip: agExp.tip || undefined,
    });
  }

  if (ag3p && (typeof ag3p.fiveHourRemainingPct === "number" || typeof ag3p.weeklyRemainingPct === "number")) {
    ag3pMin = pickMinPct(ag3p.fiveHourRemainingPct, ag3p.weeklyRemainingPct);
    ag3pResetSec = Number(ag3p.fiveHourResetsAt || ag3p.weeklyResetsAt || 0);
    const r5 = ag3p.fiveHourResetsAt ? `5h 重置：${formatFullDateTime(ag3p.fiveHourResetsAt * 1000)}` : "";
    const r7 = ag3p.weeklyResetsAt ? `7天 重置：${formatFullDateTime(ag3p.weeklyResetsAt * 1000)}` : "";
    quotaCards.push({
      dotClass: "ag",
      providerKey: "ag",
      showExpirySlot: false,
      title: "AG · Claude/GPT",
      expiryText: "",
      expiryTone: "muted",
      bars: buildBars(ag3p.fiveHourRemainingPct, ag3p.fiveHourResetsAt, ag3p.weeklyRemainingPct, ag3p.weeklyResetsAt),
      tip: ["Antigravity Claude/GPT 配额池", r5, r7, agExp.tip].filter(Boolean).join("\n"),
    });
  } else {
    quotaCards.push({
      dotClass: "ag",
      providerKey: "ag",
      showExpirySlot: false,
      title: "AG · Claude/GPT",
      expiryText: "",
      expiryTone: "muted",
      bars: [],
      statusText: "暂无数据",
      statusTone: "muted",
    });
  }

  // 2) Claude Pro/Max (Fail-Closed OAuth live usage + CLI passive fallback)
  const cq = telemetryData?.claudeQuota;
  const claudeCardTitle = cq?.planType ? `Claude (${cq.planType})` : "Claude (Pro)";
  let claudeMin: number | null = null;
  let claudeChipText = "--";
  let claudeChipTone: QuotaTone = "muted";
  const nowSec = Math.floor(Date.now() / 1000);
  const cq5Reset = Number(cq?.fiveHourResetsAt || cq?.resetsAt || 0);
  const cq7Reset = Number(cq?.sevenDayResetsAt || 0);
  const cq5Expired = cq5Reset > 0 && nowSec > cq5Reset;
  const cq7Expired = cq7Reset > 0 && nowSec > cq7Reset;
  const claudeStatusLow = String(cq?.status || "allowed").toLowerCase();
  const isOauthLive = String(cq?.source || "").toLowerCase() === "oauth_usage";
  let rawRem5 = typeof cq?.fiveHourRemainingPct === "number"
    ? cq.fiveHourRemainingPct
    : (typeof cq?.remainingPct === "number" ? cq.remainingPct : null);
  let rawRem7 = typeof cq?.sevenDayRemainingPct === "number" ? cq.sevenDayRemainingPct : null;
  if (cq5Expired || (!isOauthLive && claudeStatusLow === "allowed" && rawRem5 !== null && rawRem5 <= 20)) {
    rawRem5 = null;
  }
  if (cq7Expired || (!isOauthLive && claudeStatusLow === "allowed" && rawRem7 !== null && rawRem7 <= 20)) {
    rawRem7 = null;
  }
  const activeCq5Reset = cq5Expired ? 0 : cq5Reset;
  const activeCq7Reset = cq7Expired ? 0 : cq7Reset;
  const claudeResetSec = activeCq5Reset || activeCq7Reset;

  if (cq && (rawRem5 !== null || rawRem7 !== null)) {
    claudeMin = pickMinPct(rawRem5, rawRem7);
    const displayNum = claudeMin ?? rawRem5 ?? rawRem7 ?? 100;
    claudeChipText = `${displayNum.toFixed(0)}%`;
    claudeChipTone = quotaPctTone(displayNum);
    const r5 = activeCq5Reset ? `5h 重置：${formatFullDateTime(activeCq5Reset * 1000)}` : "";
    const r7 = activeCq7Reset ? `7天 重置：${formatFullDateTime(activeCq7Reset * 1000)}` : "";
    const srcLabel = isOauthLive ? "隔离网关实时 OAuth 采集" : "CLI 被动采集";
    quotaCards.push({
      dotClass: "claude",
      providerKey: "claude",
      showExpirySlot: true,
      title: claudeCardTitle,
      expiryText: claudeExp.text,
      expiryTone: claudeExp.tone,
      expiryTip: claudeExp.tip,
      bars: buildBars(rawRem5, activeCq5Reset, rawRem7, activeCq7Reset),
      tip: [`${claudeCardTitle}（${srcLabel}）`, r5, r7, claudeExp.tip].filter(Boolean).join("\n"),
    });
  } else if (cq && (cq.status || claudeResetSec > 0)) {
    const stLow = (cq5Expired && cq7Expired) ? "allowed" : claudeStatusLow;
    const isDanger = stLow.includes("reject") || stLow.includes("limit");
    const isWarn = stLow.includes("warn");
    const statusLabel = isDanger ? "已限额" : isWarn ? "接近限额" : "正常";
    claudeChipText = statusLabel;
    claudeChipTone = isDanger ? "danger" : isWarn ? "warn" : "ok";
    const rCompact = formatResetCompact(claudeResetSec);
    const rFull = claudeResetSec > 0 ? `5h 重置：${formatFullDateTime(claudeResetSec * 1000)}` : "";
    quotaCards.push({
      dotClass: "claude",
      providerKey: "claude",
      showExpirySlot: true,
      title: claudeCardTitle,
      expiryText: claudeExp.text,
      expiryTone: claudeExp.tone,
      expiryTip: claudeExp.tip,
      bars: [],
      statusText: `${statusLabel}${rCompact ? ` · ${rCompact}重置` : "（未到阈值或等待 OAuth 刷新）"}`,
      statusTone: claudeChipTone,
      tip: [`${claudeCardTitle}（CLI 被动采集）`, rFull, claudeExp.tip].filter(Boolean).join("\n"),
    });
  } else {
    const waitTxt = claudeEngine === "cli" ? "CLI 首轮后自动同步" : "桌面版不开放接口";
    quotaCards.push({
      dotClass: "claude",
      providerKey: "claude",
      showExpirySlot: true,
      title: claudeCardTitle,
      expiryText: claudeExp.text,
      expiryTone: claudeExp.tone,
      expiryTip: claudeExp.tip,
      bars: [],
      statusText: waitTxt,
      statusTone: "muted",
      tip: claudeExp.tip || undefined,
    });
  }

  // 3) Codex (primary + secondary)
  const q = telemetryData?.quota;
  let codexMin: number | null = null;
  let codexResetSec = 0;
  if (q && Number.isFinite(q.remainingPct)) {
    const isPrim7d = q.windowMinutes >= 10000;
    const rem5 = isPrim7d ? (typeof q.secondaryRemainingPct === "number" ? q.secondaryRemainingPct : null) : q.remainingPct;
    const rem7 = isPrim7d ? q.remainingPct : (typeof q.secondaryRemainingPct === "number" ? q.secondaryRemainingPct : null);
    const reset5 = isPrim7d ? (q.secondaryResetsAt || 0) : (q.resetsAt || 0);
    const reset7 = isPrim7d ? (q.resetsAt || 0) : (q.secondaryResetsAt || 0);
    codexMin = pickMinPct(rem5, rem7) ?? q.remainingPct;
    codexResetSec = Number(reset5 || reset7 || 0);
    const r5Text = reset5 > 0 ? `5h 重置：${formatFullDateTime(reset5 * 1000)}` : "";
    const r7Text = reset7 > 0 ? `7天 重置：${formatFullDateTime(reset7 * 1000)}` : "";
    const planText = q.planType ? `Codex (${q.planType})` : "Codex";
    const credText =
      typeof q.creditsBalance === "number" && Number.isFinite(q.creditsBalance)
        ? `Credits：${q.creditsBalance.toLocaleString("en-US")}`
        : "";
    quotaCards.push({
      dotClass: "codex",
      providerKey: "codex",
      showExpirySlot: true,
      title: planText,
      expiryText: codexExp.text,
      expiryTone: codexExp.tone,
      expiryTip: codexExp.tip,
      bars: buildBars(rem5, reset5, rem7, reset7),
      tip: [planText, credText, r5Text, r7Text, codexExp.tip].filter(Boolean).join("\n"),
    });
  } else {
    quotaCards.push({
      dotClass: "codex",
      providerKey: "codex",
      showExpirySlot: true,
      title: "Codex",
      expiryText: codexExp.text,
      expiryTone: codexExp.tone,
      expiryTip: codexExp.tip,
      bars: [],
      statusText: "暂无本地额度记录",
      statusTone: "muted",
      tip: codexExp.tip || undefined,
    });
  }

  // Render unified dual-track quota cards into both Popover & Hover Preview Card
  const renderQuotaCardsInto = (container: HTMLElement, cards: QuotaCardSpec[], interactive: boolean): void => {
    container.innerHTML = "";
    for (const c of cards) {
      const card = document.createElement("div");
      card.className = "quota-card";
      if (interactive && c.tip) card.title = c.tip;

      const head = document.createElement("div");
      head.className = "quota-card-head";
      const name = document.createElement("span");
      name.className = "quota-card-name";
      const dot = document.createElement("span");
      dot.className = `quota-dot ${c.dotClass}`;
      name.appendChild(dot);
      name.appendChild(document.createTextNode(c.title));
      head.appendChild(name);

      if (c.showExpirySlot) {
        if (c.expiryText) {
          if (interactive) {
            const btn = document.createElement("button");
            btn.type = "button";
            btn.className = `quota-card-expiry ${c.expiryTone}`;
            btn.textContent = c.expiryText;
            btn.title = `${c.expiryTip || c.expiryText}\n点击修改套餐到期日`;
            btn.onclick = (ev) => {
              ev.stopPropagation();
              togglePlanExpiryEditor(true, c.providerKey);
            };
            head.appendChild(btn);
          } else {
            const sp = document.createElement("span");
            sp.className = `quota-card-expiry ${c.expiryTone}`;
            sp.textContent = c.expiryText;
            head.appendChild(sp);
          }
        } else if (interactive) {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "quota-card-expiry is-unset";
          btn.textContent = "设到期日";
          btn.title = "点击设置套餐到期时间";
          btn.onclick = (ev) => {
            ev.stopPropagation();
            togglePlanExpiryEditor(true, c.providerKey);
          };
          head.appendChild(btn);
        }
      }
      card.appendChild(head);

      if (c.bars.length) {
        const barsWrap = document.createElement("div");
        barsWrap.className = "quota-bars";
        for (const b of c.bars) {
          const row = document.createElement("div");
          row.className = "quota-bar-row";
          const lbl = document.createElement("span");
          lbl.className = "quota-bar-label";
          lbl.textContent = b.label;
          const track = document.createElement("div");
          track.className = "quota-bar-track";
          const fill = document.createElement("div");
          fill.className = `quota-bar-fill ${b.tone}`;
          fill.style.width = `${Math.max(2, Math.round(b.pct))}%`;
          track.appendChild(fill);
          const pctEl = document.createElement("span");
          pctEl.className = `quota-bar-pct ${b.tone}`;
          pctEl.textContent = `${Math.round(b.pct)}%`;
          const rstEl = document.createElement("span");
          rstEl.className = "quota-bar-reset";
          rstEl.textContent = b.resetText;
          row.appendChild(lbl);
          row.appendChild(track);
          row.appendChild(pctEl);
          row.appendChild(rstEl);
          barsWrap.appendChild(row);
        }
        card.appendChild(barsWrap);
      } else if (c.statusText) {
        const st = document.createElement("div");
        st.className = `quota-card-status ${c.statusTone || "muted"}`;
        st.textContent = c.statusText;
        card.appendChild(st);
      }
      container.appendChild(card);
    }
  };

  renderQuotaCardsInto(els.popQuotaCards, quotaCards, true);
  if (quotaHoverCardsList) {
    renderQuotaCardsInto(quotaHoverCardsList, quotaCards, false);
  }

  // Bottom bar role-aware prefixed quota chips (synced 3-tier green/amber/red coding)
  const activeAgModelLow = ((agEngine === "ide_chat" ? agHealth.model : agModel) || "").toLowerCase();
  const agActiveMin = (activeAgModelLow.includes("claude") || activeAgModelLow.includes("gpt"))
    ? (ag3pMin ?? agGemMin)
    : (agGemMin ?? ag3pMin);
  const agActiveResetSec = (activeAgModelLow.includes("claude") || activeAgModelLow.includes("gpt"))
    ? (ag3pResetSec || agGemResetSec)
    : (agGemResetSec || ag3pResetSec);

  for (const [key, pct, resetAt, unknownText] of [
    ["antigravity", agActiveMin, agActiveResetSec, "额度暂无数据"],
    ["claude", claudeMin, claudeResetSec, claudeChipText === "--" ? "额度暂无数据" : claudeChipText],
    ["codex", codexMin, codexResetSec, "额度暂无数据"],
  ] as const) {
    const agent = dockAgents.get(key);
    if (!agent) continue;
    const context = telemetryData?.contextBreakdown?.byProvider?.[key];
    const occupancy = context && context.contextWindow > 0 ? context.usedPct
      : ctxProvRaw === key && s.contextWindow > 0 ? ctxPct : null;
    agent.context.textContent = occupancy !== null && Number.isFinite(occupancy)
      ? `上下文 ${Math.max(0, Math.min(100, Math.round(occupancy)))}%` : "上下文 —";
    const untilReset = resetAt - nowSec;
    const reset = resetAt > 86400
      ? untilReset > 0 ? ` · ${Math.max(1, Math.ceil(untilReset / 3600))} 小时后重置` : " · 已重置"
      : "";
    agent.quota.className = `shell-dock-quota ${quotaPctTone(pct)}`;
    agent.quota.textContent = pct !== null ? `剩余 ${pct.toFixed(0)}%${reset}` : `${unknownText}${reset}`;
  }

  const bottomChips: Array<{
    prefix: string;
    valueText: string;
    tone: QuotaTone;
    resetTag?: string;
    secondary?: boolean;
  }> = [];
  if (mode === "claude") {
    bottomChips.push({
      prefix: "CL",
      valueText: claudeChipText,
      tone: claudeChipTone,
      resetTag: formatResetChipTag(claudeResetSec),
    });
  } else if (mode !== "collab") {
    if (codexMin !== null) {
      bottomChips.push({
        prefix: "CX",
        valueText: `${codexMin.toFixed(0)}%`,
        tone: quotaPctTone(codexMin),
        resetTag: mode === "bridge" ? formatResetChipTag(codexResetSec) : "",
      });
    }
  } else {
    const primaryKey = collabTarget === "claude" ? "CL" : collabTarget === "codex" ? "CX" : "AG";
    const candidates: Array<{
      prefix: string;
      valueText: string;
      tone: QuotaTone;
      resetTag?: string;
    }> = [];
    if (agActiveMin !== null) {
      candidates.push({
        prefix: "AG",
        valueText: `${agActiveMin.toFixed(0)}%`,
        tone: quotaPctTone(agActiveMin),
        resetTag: formatResetChipTag(agActiveResetSec),
      });
    }
    if (claudeMin !== null || claudeChipText !== "--") {
      candidates.push({
        prefix: "CL",
        valueText: claudeChipText,
        tone: claudeChipTone,
        resetTag: formatResetChipTag(claudeResetSec),
      });
    }
    if (codexMin !== null) {
      candidates.push({
        prefix: "CX",
        valueText: `${codexMin.toFixed(0)}%`,
        tone: quotaPctTone(codexMin),
        resetTag: formatResetChipTag(codexResetSec),
      });
    }
    const compactMulti = candidates.length >= 2;
    const hasExplicitPrimary = candidates.some((c) => c.prefix === primaryKey);
    candidates.forEach((c, idx) => {
      const isPrimary = hasExplicitPrimary ? c.prefix === primaryKey : idx === 0;
      bottomChips.push({
        prefix: c.prefix,
        valueText: c.valueText,
        tone: c.tone,
        resetTag: compactMulti ? "" : c.resetTag,
        secondary: !isPrimary,
      });
    });
  }

  els.teleQuotaChips.innerHTML = "";
  if (bottomChips.length) {
    els.teleQuotaWrap.classList.remove("hidden");
    bottomChips.forEach((chip, idx) => {
      if (idx > 0) {
        const sep = document.createElement("span");
        sep.className = "tele-quota-sep";
        sep.textContent = "·";
        els.teleQuotaChips.appendChild(sep);
      }
      const sp = document.createElement("span");
      sp.className = `tele-quota-chip${chip.secondary ? " secondary" : ""} ${chip.tone}`;
      sp.textContent = `${chip.prefix} `;
      const st = document.createElement("strong");
      st.textContent = chip.valueText;
      if (/^\d+%$/.test(chip.valueText)) {
        const prefix = document.createElement("span");
        prefix.className = "tele-quota-prefix";
        prefix.textContent = "剩余 ";
        st.prepend(prefix);
      }
      sp.appendChild(st);
      if (chip.resetTag) {
        const rs = document.createElement("span");
        rs.className = "tele-quota-reset";
        rs.textContent = ` · ${chip.resetTag}`;
        sp.appendChild(rs);
      }
      els.teleQuotaChips.appendChild(sp);
    });
    // Ensure plain text tooltip never overrides the rich visual #quotaHoverCard
    els.teleQuotaWrap.removeAttribute("title");
    delete els.teleQuotaWrap.dataset.tip;
  } else {
    els.teleQuotaWrap.classList.add("hidden");
    hideQuotaHoverCard();
  }

  els.popUsageStatus.classList.toggle("hidden", Boolean(telemetryData) && !incomplete);
  els.popUsageStatus.classList.toggle("is-incomplete", incomplete);
  els.popUsageStatus.textContent = !telemetryData ? "正在读取用量…" :
    incomplete ? `* 统计不完整。${warnings.join(" ")}` : "";
  const zone = timeZoneMode === "utc8" ? "UTC+8" : "本机时区";
  const scope = mode === "collab" ? "当前频道" : "当前会话";
  const scopeTitle = document.getElementById("usageViewTitle");
  if (scopeTitle) scopeTitle.textContent = scope + "用量";
  els.modelScopeSessionBtn.textContent = scope;
  const scopeDetail = mode === "collab" ? "频道合计含历史任务和蜂群成员。" : "";
  els.popUsageScope.textContent = `${scopeDetail}全局按${zone}统计。总量含缓存输入、未缓存输入和输出。tok/s 仅计输出。Dot 和 Gemini 网页端暂无精确用量。`;
  const exact = (n?: number) => telemetryData && typeof n === "number" && Number.isFinite(n) ? `${formatExactInt(n)} tok` : "—";
  els.popTotalExact.textContent = exact(s.totalTokens);
  els.popCacheHit.textContent = els.teleCacheVal.textContent;
  els.popUncachedIn.textContent = exact(s.uncachedInputTokens);
  els.popCachedIn.textContent = exact(s.cachedInputTokens);
  els.popOutput.textContent = exact(s.outputTokens);
  const unclassified = telemetryData?.session.unclassifiedTokens || 0;
  els.popUnclassifiedRow.classList.toggle("hidden", unclassified <= 0);
  els.popUnclassified.textContent = exact(unclassified);
  for (const [el, value] of [[els.popTodayBig, telemetryData?.todayTokens], [els.popMonthBig, telemetryData?.monthTokens]] as const) {
    el.textContent = typeof value === "number" && Number.isFinite(value) ? formatCompactTokens(value) : "—";
    el.title = exact(value);
  }

  els.modelScopeSessionBtn.classList.toggle("active", modelScope === "session");
  els.modelScopeMonthBtn.classList.toggle("active", modelScope === "month");

  const list =
    modelScope === "session"
      ? telemetryData?.byModelSession ?? []
      : telemetryData?.byModelMonth ?? [];

  els.popModelList.innerHTML = "";
  if (!list.length) {
    const empty = document.createElement("div");
    empty.className = "tele-model-empty";
    if (!telemetryData) {
      empty.textContent = "等待当前会话统计";
    } else if (modelScope === "session" && mode === "collab" && claudeEngine === "desktop" && (collabTarget === "claude" || agExecutor === "claude")) {
      empty.textContent = "Claude Desktop 不开放精确 Token 接口（切为 Claude Code CLI 可统计真实用量）";
    } else {
      empty.textContent = modelScope === "session" ? "当前会话暂无精确模型消耗记录" : "本月暂无精确模型消耗记录";
    }
    els.popModelList.appendChild(empty);
    return;
  }

  for (const m of list) {
    const isClaude = m.provider === "claude";
    const isAg = m.provider === "antigravity";
    const providerCls = isAg ? "antigravity" : isClaude ? "claude" : "codex";
    const row = document.createElement("div");
    row.className = "model-stat-row";

    const top = document.createElement("div");
    top.className = "model-stat-top";

    const nameEl = document.createElement("span");
    nameEl.className = "model-stat-name";
    const provFull = isAg ? "Antigravity" : isClaude ? "Claude CLI" : m.provider === "codex" ? "Codex" : m.provider || "未知";
    const provTag = isAg ? "AG" : isClaude ? "CL" : m.provider === "codex" ? "CX" : provFull;
    nameEl.title = `${m.displayName} (${m.model}) · 来源：${provFull}`;
    const dot = document.createElement("span");
    dot.className = `model-dot ${providerCls}`;
    nameEl.appendChild(dot);
    nameEl.appendChild(document.createTextNode(m.displayName || m.model));
    const pTag = document.createElement("span");
    pTag.className = `model-prov-tag ${providerCls}`;
    pTag.textContent = provTag;
    nameEl.appendChild(pTag);

    const totEl = document.createElement("span");
    totEl.className = "model-stat-total";
    totEl.textContent = `${formatCompactTokens(m.totalTokens)} tok`;
    totEl.title = [
      `共 ${formatExactInt(m.totalTokens)} tok`,
      `缓存输入 ${formatExactInt(m.cachedInputTokens)}`,
      `未缓存输入 ${formatExactInt(m.uncachedInputTokens)}`,
      `输出 ${formatExactInt(m.outputTokens)}`,
    ].join("\n");

    top.appendChild(nameEl);
    top.appendChild(totEl);

    const bar = document.createElement("div");
    bar.className = "model-stat-bar";
    const fill = document.createElement("div");
    fill.className = `model-stat-fill${isAg ? " antigravity" : isClaude ? " claude" : ""}`;
    fill.style.width = `${Math.max(2, Math.min(100, m.sharePct || 0))}%`;
    bar.appendChild(fill);

    const sub = document.createElement("div");
    sub.className = "model-stat-sub";
    const leftSub = document.createElement("span");
    leftSub.textContent = `缓存 ${(m.cacheHitPct ?? 0).toFixed(1)}% · 输出 ${formatCompactTokens(m.outputTokens)}`;
    const rightSub = document.createElement("span");
    const ratePart = m.avgTokPerSec > 0 ? `${m.avgTokPerSec.toFixed(1)} tok/s · ` : "";
    rightSub.textContent = `${ratePart}${(m.sharePct ?? 0).toFixed(1)}%`;
    sub.appendChild(leftSub);
    sub.appendChild(rightSub);

    row.appendChild(top);
    row.appendChild(bar);
    row.appendChild(sub);
    els.popModelList.appendChild(row);
  }
}

async function refreshAllQuotas(quiet = false): Promise<void> {
  if (els.refreshQuotaBtn.disabled) return;
  const request = ++quotaRefreshGeneration;
  const generation = viewGeneration;
  const roomId = collabRoomId;
  const threadId = telemetryThreadId();
  const current = () => request === quotaRefreshGeneration && generation === viewGeneration &&
    roomId === collabRoomId && threadId === telemetryThreadId();
  setUsageRefreshing(true);
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "refresh_quota",
      roomId, threadId,
    });
    if (!current()) return;
    if (res.ok !== true || !applyTelemetryData(res.telemetry)) {
      throw new Error(String(res.error || "未收到当前会话的最新统计"));
    }
    renderFeed();
    if (!quiet) showTransientHint(telemetryData?.incomplete ? "用量已更新，部分记录缺失" : "已重新读取用量和额度", 2600);
  } catch (err) {
    if (current() && !quiet) showTransientHint(`用量和额度刷新失败: ${String(err)}`, 3500);
  } finally {
    if (current()) setUsageRefreshing(false);
  }
}

let selectedContextProvider = "";

function renderContextPopover(): void {
  const cb = telemetryData?.contextBreakdown;
  const byProv = cb?.byProvider && typeof cb.byProvider === "object" ? cb.byProvider : {};
  const availableKeys = ["claude", "codex", "antigravity"].filter((k) => Boolean(byProv[k]));
  const preferredDefault =
    mode === "claude"
      ? "claude"
      : mode === "bridge"
        ? "codex"
        : String(cb?.activeProvider || telemetryData?.session?.contextProvider || "");
  if (!selectedContextProvider || !byProv[selectedContextProvider]) {
    selectedContextProvider =
      preferredDefault && byProv[preferredDefault]
        ? preferredDefault
        : availableKeys[0] || preferredDefault || "claude";
  }

  const provLabels: Record<string, string> = {
    claude: "Claude",
    codex: "Codex",
    antigravity: "AG",
  };
  els.ctxProviderTabs.innerHTML = "";
  if (availableKeys.length > 0) {
    for (const pk of availableKeys) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `seg-btn${pk === selectedContextProvider ? " active" : ""}`;
      btn.textContent = provLabels[pk] || pk;
      btn.onclick = (ev) => {
        ev.stopPropagation();
        selectedContextProvider = pk;
        renderContextPopover();
      };
      els.ctxProviderTabs.appendChild(btn);
    }
  }

  const snap = byProv[selectedContextProvider];
  if (!snap) {
    els.ctxPopRing.style.setProperty("--pct", "0%");
    els.ctxHeroUsed.textContent = "暂无当前端上下文数据";
    els.ctxHeroModel.textContent = provLabels[selectedContextProvider] || "";
    els.ctxStackedBar.innerHTML = "";
    els.ctxHeroPct.textContent = "占用 0.0%";
    els.ctxHeroFree.textContent = "剩余 100%";
    els.ctxCatList.innerHTML =
      '<div class="tele-model-empty">当前端尚未产生本地会话记录（重启 MCP 服务端或执行一轮对话后即可采样）。</div>';
    els.ctxCacheStrip.innerHTML = "";
    els.ctxCacheStrip.classList.add("hidden");
    els.ctxTopWrap.classList.add("hidden");
    return;
  }

  const usedPct = Math.max(0, Math.min(100, Number(snap.usedPct || 0)));
  els.ctxPopRing.style.setProperty("--pct", `${Math.round(usedPct)}%`);
  els.ctxHeroUsed.textContent = `${formatCompactTokens(snap.contextTokens)} / ${formatCompactTokens(snap.contextWindow)} tok`;
  els.ctxHeroModel.textContent = `${snap.model || provLabels[snap.provider] || ""}${snap.compacted ? " · 已压缩" : ""}`;
  els.ctxHeroPct.textContent = `已占用 ${usedPct.toFixed(1)}% (${formatExactInt(snap.contextTokens)})`;
  els.ctxHeroFree.textContent = `剩余 ${formatCompactTokens(snap.freeTokens)} (${Number(snap.freePct || 0).toFixed(1)}%)`;

  els.ctxStackedBar.innerHTML = "";
  for (const cat of snap.categories || []) {
    if (!cat || cat.tokens <= 0) continue;
    const seg = document.createElement("span");
    seg.className = `ctx-seg ${cat.key}`;
    const wPct = Math.max(0.6, Math.min(100, Number(cat.pctOfWindow || 0)));
    seg.style.width = `${wPct}%`;
    seg.title = `${cat.label}: ~${formatExactInt(cat.tokens)} tok (${cat.pctOfWindow.toFixed(1)}%)`;
    els.ctxStackedBar.appendChild(seg);
  }

  const countUnit: Record<string, string> = {
    images: "张",
    user: "条",
    assistant: "条",
    thinking: "段",
    tool_use: "次",
    tool_result: "次",
    system: "项",
  };
  els.ctxCatList.innerHTML = "";
  for (const cat of snap.categories || []) {
    if (!cat || cat.tokens <= 0) continue;
    const row = document.createElement("div");
    row.className = "ctx-cat-row";
    const left = document.createElement("span");
    left.className = "ctx-cat-left";
    const dot = document.createElement("span");
    dot.className = `ctx-dot ${cat.key}`;
    left.appendChild(dot);
    const lbl = document.createElement("span");
    lbl.textContent = cat.label;
    left.appendChild(lbl);
    if (cat.count > 0) {
      const cnt = document.createElement("span");
      cnt.className = "ctx-cat-count";
      cnt.textContent = `${cat.count}${countUnit[cat.key] || "项"}`;
      left.appendChild(cnt);
    }
    const right = document.createElement("span");
    right.className = "ctx-cat-right";
    right.innerHTML = `~${formatCompactTokens(cat.tokens)} tok<span class="ctx-pct">${cat.pctOfWindow.toFixed(1)}%</span>`;
    row.appendChild(left);
    row.appendChild(right);
    els.ctxCatList.appendChild(row);
  }

  // Free space row
  const freeRow = document.createElement("div");
  freeRow.className = "ctx-cat-row free-row";
  freeRow.innerHTML = `<span class="ctx-cat-left"><span class="ctx-dot free"></span><span>剩余可用窗口</span></span><span class="ctx-cat-right">${formatCompactTokens(snap.freeTokens)} tok<span class="ctx-pct">${Number(snap.freePct || 0).toFixed(1)}%</span></span>`;
  els.ctxCatList.appendChild(freeRow);

  // Cache strip
  const cache = snap.cache;
  if (cache && (cache.cacheRead > 0 || cache.cacheWrite > 0 || cache.uncachedInput > 0)) {
    els.ctxCacheStrip.classList.remove("hidden");
    const parts = [
      `<span>缓存命中 <strong>${cache.hitPct.toFixed(1)}%</strong></span>`,
      `<span>缓存读 <strong>${formatCompactTokens(cache.cacheRead)}</strong></span>`,
    ];
    if (cache.cacheWrite > 0) {
      parts.push(`<span>缓存写 <strong>${formatCompactTokens(cache.cacheWrite)}</strong></span>`);
    }
    parts.push(`<span>未缓存 <strong>${formatCompactTokens(cache.uncachedInput)}</strong></span>`);
    if (cache.lastOutput > 0) {
      parts.push(`<span>最近输出 <strong>${formatCompactTokens(cache.lastOutput)}</strong></span>`);
    }
    els.ctxCacheStrip.innerHTML = parts.join("");
  } else {
    els.ctxCacheStrip.classList.add("hidden");
  }

  // Top heavy sampled items
  const tops = Array.isArray(snap.topItems) ? snap.topItems : [];
  els.ctxTopList.innerHTML = "";
  if (tops.length > 0) {
    els.ctxTopWrap.classList.remove("hidden");
    for (const item of tops) {
      const row = document.createElement("div");
      row.className = "ctx-top-row";
      const left = document.createElement("span");
      left.className = "ctx-top-left";
      const dot = document.createElement("span");
      dot.className = `ctx-dot ${item.category}`;
      left.appendChild(dot);
      const lbl = document.createElement("span");
      lbl.className = "ctx-top-label";
      lbl.textContent = item.label;
      lbl.title = item.label;
      left.appendChild(lbl);
      const tok = document.createElement("span");
      tok.className = "ctx-top-tok";
      tok.textContent = `~${formatCompactTokens(item.tokens)} tok (${item.pctOfWindow.toFixed(1)}%)`;
      row.appendChild(left);
      row.appendChild(tok);
      els.ctxTopList.appendChild(row);
    }
  } else {
    els.ctxTopWrap.classList.add("hidden");
  }
}

let selectedSpeedProvider = "";

function formatCnDuration(totalSec: number): string {
  const s = Math.max(0, Math.round(totalSec || 0));
  if (s <= 0) return "0秒";
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const rem = s % 60;
  if (h > 0) return `${h}小时${m}分${rem}秒`;
  if (m > 0) return `${m}分${rem}秒`;
  return `${rem}秒`;
}

function renderSpeedPopover(): void {
  const ss = telemetryData?.sessionStats;
  const byProv = ss?.byProvider && typeof ss.byProvider === "object" ? ss.byProvider : {};
  const availableKeys = ["claude", "codex", "antigravity"].filter((k) => Boolean(byProv[k]));
  const preferredDefault =
    mode === "claude"
      ? "claude"
      : mode === "bridge"
        ? "codex"
        : String(ss?.activeProvider || telemetryData?.session?.contextProvider || "");
  if (!selectedSpeedProvider || !byProv[selectedSpeedProvider]) {
    selectedSpeedProvider =
      preferredDefault && byProv[preferredDefault]
        ? preferredDefault
        : availableKeys[0] || preferredDefault || "claude";
  }

  const provLabels: Record<string, string> = {
    claude: "Claude",
    codex: "Codex",
    antigravity: "AG",
  };
  els.speedProviderTabs.innerHTML = "";
  if (availableKeys.length > 1) {
    els.speedProviderTabs.classList.remove("hidden");
    for (const pk of availableKeys) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `seg-btn${pk === selectedSpeedProvider ? " active" : ""}`;
      btn.textContent = provLabels[pk] || pk;
      btn.onclick = (ev) => {
        ev.stopPropagation();
        selectedSpeedProvider = pk;
        renderSpeedPopover();
      };
      els.speedProviderTabs.appendChild(btn);
    }
  } else {
    els.speedProviderTabs.classList.add("hidden");
  }

  const st = byProv[selectedSpeedProvider];
  if (!st) {
    els.speedPopSummary.textContent = "0轮 0步 · 0 次采样";
    els.speedModelTime.textContent = "--";
    els.speedToolTime.textContent = "--";
    els.speedTtft.textContent = "--";
    els.speedSessionTps.textContent = "--";
    els.speedLatestTps.textContent = "--";
    els.speedTextThink.textContent = "--";
    return;
  }

  els.speedPopSummary.textContent = `${st.turns}轮 ${st.steps}步 · ${st.samples} 次采样`;
  els.speedModelTime.textContent = formatCnDuration(st.modelTimeSec);
  els.speedToolTime.textContent = formatCnDuration(st.toolTimeSec);
  els.speedTtft.textContent = st.avgTtftSec > 0 ? `${st.avgTtftSec.toFixed(2)} 秒` : "--";
  els.speedSessionTps.textContent = st.sessionTps > 0 ? `${st.sessionTps.toFixed(1)} tok/s` : "--";
  els.speedLatestTps.textContent = st.latestTps > 0 ? `${st.latestTps.toFixed(1)} tok/s` : "--";
  els.speedTextThink.textContent = `${formatExactInt(st.textOutputTokens)} / ${formatExactInt(st.thinkingOutputTokens)} tok`;
}

function toggleSpeedPopover(force?: boolean): void {
  const isHidden = els.speedPopover.classList.contains("hidden");
  const nextOpen = force !== undefined ? force : isHidden;
  if (nextOpen) {
    toggleTelemetryPopover(false);
    toggleQuotaPopover(false);
    toggleContextPopover(false);
    selectedSpeedProvider = "";
  }
  els.speedPopover.classList.toggle("hidden", !nextOpen);
  els.teleSpeedWrap.classList.toggle("active", nextOpen);
  if (nextOpen) {
    renderSpeedPopover();
  }
}

function toggleContextPopover(force?: boolean): void {
  const isHidden = els.contextPopover.classList.contains("hidden");
  const nextOpen = force !== undefined ? force : isHidden;
  if (nextOpen) {
    toggleTelemetryPopover(false);
    toggleQuotaPopover(false);
    els.speedPopover.classList.add("hidden");
    els.teleSpeedWrap.classList.remove("active");
    selectedContextProvider = "";
  }
  els.contextPopover.classList.toggle("hidden", !nextOpen);
  els.teleCtxWrap.classList.toggle("active", nextOpen);
  if (nextOpen) {
    renderContextPopover();
  }
}

function toggleQuotaPopover(force?: boolean): void {
  const isHidden = els.quotaPopover.classList.contains("hidden");
  const nextOpen = force !== undefined ? force : isHidden;
  if (nextOpen) {
    hideQuotaHoverCard();
    els.telemetryPopover.classList.add("hidden");
    els.teleToggleBtn.classList.remove("active");
    els.contextPopover.classList.add("hidden");
    els.teleCtxWrap.classList.remove("active");
    els.speedPopover.classList.add("hidden");
    els.teleSpeedWrap.classList.remove("active");
    els.routeTargetPopover.classList.add("hidden");
    els.routeSummaryBtn.classList.remove("active");
  }
  els.quotaPopover.classList.toggle("hidden", !nextOpen);
  els.teleQuotaWrap.classList.toggle("active", nextOpen);
  if (!nextOpen) {
    togglePlanExpiryEditor(false);
  } else {
    renderTelemetry();
    els.quotaPopover.scrollTop = 0;
    if (!STANDALONE_CFG?.independent && !telemetryData?.agQuota) {
      void refreshAllQuotas(true);
    }
  }
}

function toggleTelemetryPopover(force?: boolean): void {
  const isHidden = els.telemetryPopover.classList.contains("hidden");
  const nextOpen = force !== undefined ? force : isHidden;
  if (nextOpen) {
    els.quotaPopover.classList.add("hidden");
    els.teleQuotaWrap.classList.remove("active");
    els.contextPopover.classList.add("hidden");
    els.teleCtxWrap.classList.remove("active");
    els.speedPopover.classList.add("hidden");
    els.teleSpeedWrap.classList.remove("active");
    els.routeTargetPopover.classList.add("hidden");
    els.routeSummaryBtn.classList.remove("active");
  }
  els.telemetryPopover.classList.toggle("hidden", !nextOpen);
  els.teleToggleBtn.classList.toggle("active", nextOpen);
  if (nextOpen) {
    renderTelemetry();
    els.telemetryPopover.scrollTop = 0;
  }
}

function renderRouteTargetPopover(): void {
  const eff = getEffectiveTarget();
  const activeCmd = getEffectiveCommander();
  const isClaudeSolo = mode === "claude";
  const isBridgeSolo = mode === "bridge";
  const items: Array<{
    target: "antigravity" | "claude" | "codex" | "dot" | "gemini";
    name: string;
    desc: string;
    tone: "online" | "standby" | "offline";
    configField?: HTMLElement | null;
    hidden?: boolean;
    canCommand?: boolean;
  }> = [
    {
      target: "antigravity",
      name: `Antigravity · ${activeCmd === "antigravity" ? "👑 总指挥" : getAgentRoleShort("antigravity")}`,
      desc: `${agEngine === "ide_chat" ? "IDE 同步" : "CLI"} · ${effectiveAgModelLabel()}`,
      tone: agHealth.ready ? "online" : "standby",
      canCommand: true,
    },
    {
      target: "claude",
      name: `Claude · ${activeCmd === "claude" ? "👑 总指挥" : getAgentRoleShort("claude")}`,
      desc: `${claudeEngine === "cli" ? "CLI" : "Desktop"} · ${effectiveClaudeModelLabel()}`,
      tone: claudeHealth.online ? "online" : "offline",
      hidden: isBridgeSolo,
      canCommand: true,
    },
    {
      target: "codex",
      name: `Codex · ${activeCmd === "codex" ? "👑 总指挥" : getAgentRoleShort("codex")}`,
      desc: `${codexEngine === "cli" ? "CLI" : "App-Server"} · ${effectiveCodexModelLabel()}`,
      tone: codexHealth.ready || codexEngine === "cli" ? "online" : "offline",
      hidden: isClaudeSolo,
      canCommand: true,
    },
    {
      target: "dot",
      name: "Dot · 云端常驻",
      desc: dotHealth.ready
        ? `已订阅 (${dotHealth.channel || "default"})${dotHealth.expiresInSec ? ` · 余 ${formatDotRemaining(dotHealth.expiresInSec)}` : ""}`
        : dotHealth.online
          ? "网关在线 · 待订阅或隧道断"
          : "未连接本机网关",
      tone: dotHealth.ready ? "online" : dotHealth.online ? "standby" : "offline",
      configField: els.dotBridgeField,
    },
    {
      target: "gemini",
      name: "Gemini · 网页直连",
      desc: geminiHealth.ready
        ? `已登录就绪 · CDP :${geminiHealth.cdpPort || 9225}`
        : geminiHealth.browserRunning
          ? "专用窗口已开 · 待登录"
          : "专用浏览器未启动",
      tone: geminiHealth.ready ? "online" : geminiHealth.browserRunning ? "standby" : "offline",
      configField: els.geminiWebField,
    },
  ];

  els.routeTargetList.innerHTML = "";
  for (const it of items) {
    if (it.hidden) continue;
    const isActive = eff === it.target;
    const row = document.createElement("div");
    row.className = `route-target-opt${isActive ? " active" : ""}`;
    row.setAttribute("role", "button");
    row.tabIndex = 0;

    const left = document.createElement("div");
    left.className = "route-target-opt-left";
    const dot = document.createElement("span");
    dot.className = `route-target-dot ${it.tone}`;
    const meta = document.createElement("div");
    meta.className = "route-target-opt-meta";
    const nm = document.createElement("span");
    nm.className = "route-target-opt-name";
    nm.textContent = it.name;
    const ds = document.createElement("span");
    ds.className = "route-target-opt-desc";
    ds.textContent = it.desc;
    meta.append(nm, ds);
    left.append(dot, meta);

    const right = document.createElement("div");
    right.className = "route-target-opt-right";
    if (it.canCommand && (it.target === "antigravity" || it.target === "claude" || it.target === "codex")) {
      if (activeCmd === it.target) {
        const cmdBadge = document.createElement("span");
        cmdBadge.className = "route-target-cmd-badge";
        cmdBadge.textContent = "👑 总指挥";
        right.appendChild(cmdBadge);
      } else {
        const cmdBtn = document.createElement("button");
        cmdBtn.type = "button";
        cmdBtn.className = "route-target-cmd-btn";
        cmdBtn.textContent = "👑 设总指挥";
        cmdBtn.title = `将 ${getCommanderDisplayName(it.target)} 设为当前频道与蜂群总指挥`;
        cmdBtn.onclick = (ev) => {
          ev.stopPropagation();
          toggleRouteTargetPopover(false);
          switchRoomCommander(it.target as "antigravity" | "claude" | "codex");
        };
        right.appendChild(cmdBtn);
      }
    }
    if (it.configField && it.tone !== "online") {
      const cfgBtn = document.createElement("button");
      cfgBtn.type = "button";
      cfgBtn.className = "route-target-cfg-link";
      cfgBtn.textContent = "去配置";
      cfgBtn.onclick = (ev) => {
        ev.stopPropagation();
        toggleRouteTargetPopover(false);
        openEngineFieldSettings(els.routeSummaryBtn, it.configField || null);
      };
      right.appendChild(cfgBtn);
    }
    if (isActive) {
      const chk = document.createElement("span");
      chk.className = "route-target-check";
      chk.textContent = "✓";
      right.appendChild(chk);
    }

    const pick = () => {
      toggleRouteTargetPopover(false);
      selectCommanderTarget(it.target, true);
    };
    row.onclick = pick;
    row.onkeydown = (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        pick();
      }
    };
    row.append(left, right);
    els.routeTargetList.appendChild(row);
  }
}

function toggleRouteTargetPopover(force?: boolean): void {
  if (mode === "rollout") {
    els.routeTargetPopover.classList.add("hidden");
    els.routeSummaryBtn.classList.remove("active");
    return;
  }
  const isHidden = els.routeTargetPopover.classList.contains("hidden");
  const nextOpen = force !== undefined ? force : isHidden;
  if (nextOpen) {
    const tip = document.getElementById("uiTooltip");
    if (tip) {
      tip.classList.remove("visible");
      tip.classList.add("hidden");
    }
    toggleQuotaPopover(false);
    toggleTelemetryPopover(false);
    toggleContextPopover(false);
    toggleSpeedPopover(false);
    renderRouteTargetPopover();
  }
  els.routeTargetPopover.classList.toggle("hidden", !nextOpen);
  els.routeSummaryBtn.classList.toggle("active", nextOpen);
}

function openCollabDefaultTargetSettings(opener: HTMLElement): void {
  openSettings(opener);
  const collabTab = document.getElementById("settingsTabCollab") as HTMLButtonElement | null;
  if (collabTab) collabTab.click();
  els.defaultTargetField?.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function normalizeTsMs(raw: unknown, fallback?: number): number {
  if (typeof raw === "number" && Number.isFinite(raw) && raw > 0) return raw;
  if (typeof fallback === "number" && Number.isFinite(fallback) && fallback > 0) return fallback;
  return Date.now();
}

function getClockParts(tsMs: number): { y: number; mo: number; da: number; h: number; mi: number; s: number } | null {
  if (timeZoneMode === "utc8") {
    const d = new Date(tsMs + 8 * 3600_000);
    if (Number.isNaN(d.getTime())) return null;
    return {
      y: d.getUTCFullYear(),
      mo: d.getUTCMonth() + 1,
      da: d.getUTCDate(),
      h: d.getUTCHours(),
      mi: d.getUTCMinutes(),
      s: d.getUTCSeconds(),
    };
  }
  const d = new Date(tsMs);
  if (Number.isNaN(d.getTime())) return null;
  return {
    y: d.getFullYear(),
    mo: d.getMonth() + 1,
    da: d.getDate(),
    h: d.getHours(),
    mi: d.getMinutes(),
    s: d.getSeconds(),
  };
}

function formatTimeClock(tsMs?: number): string {
  const p = getClockParts(normalizeTsMs(tsMs));
  if (!p) return "";
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(p.h)}:${pad(p.mi)}:${pad(p.s)}`;
}

function formatFullDateTime(tsMs?: number): string {
  const p = getClockParts(normalizeTsMs(tsMs));
  if (!p) return "";
  const pad = (n: number) => String(n).padStart(2, "0");
  const tzTag = timeZoneMode === "utc8" ? " (UTC+8)" : "";
  return `${p.y}-${pad(p.mo)}-${pad(p.da)} ${pad(p.h)}:${pad(p.mi)}:${pad(p.s)}${tzTag}`;
}

function formatDividerTime(tsMs: number): string {
  const p = getClockParts(tsMs);
  const nowP = getClockParts(Date.now());
  if (!p || !nowP) return "";
  const pad = (n: number) => String(n).padStart(2, "0");
  const hm = `${pad(p.h)}:${pad(p.mi)}`;
  const sameDay = p.y === nowP.y && p.mo === nowP.mo && p.da === nowP.da;
  if (sameDay) return `今天 ${hm}`;
  return `${pad(p.mo)}-${pad(p.da)} ${hm}`;
}

function getDefaultUserSender(): { sender: SenderKind; senderName: string } {
  const selected = threads.find((t) => t.id === selectedThreadId);
  const originator = String(currentThreadMeta.originator || selected?.originator || "").toLowerCase();
  const source = String(currentThreadMeta.source || selected?.source || "").toLowerCase();
  if (originator.includes("cli") || source === "cli") {
    return { sender: "cli", senderName: "用户 (CLI)" };
  }
  if (originator.includes("exec") || source === "exec") {
    return { sender: "exec", senderName: "用户 (Exec)" };
  }
  return { sender: "desktop", senderName: "用户 (桌面端)" };
}

function avatarLabel(sender: SenderKind): string {
  switch (sender) {
    case "panel": return "我";
    case "antigravity": return "AG";
    case "claude": return "CL";
    case "codex": return "CX";
    case "dot": return "DT";
    case "gemini": return "GM";
    case "cli": return "CLI";
    case "exec": return "EX";
    case "desktop":
    default: return "桌";
  }
}

function createDotCloudSvg(): SVGSVGElement {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", "dot-cloud-svg");
  svg.setAttribute("aria-hidden", "true");
  const cloud = document.createElementNS(ns, "path");
  cloud.setAttribute(
    "d",
    "M8.4 17.5h7.4a4.1 4.1 0 0 0 .55-8.16A5.3 5.3 0 0 0 6.2 10.6a3.6 3.6 0 0 0 2.2 6.9Z"
  );
  cloud.setAttribute("fill", "currentColor");
  const eyeL = document.createElementNS(ns, "circle");
  eyeL.setAttribute("cx", "10.3");
  eyeL.setAttribute("cy", "12.9");
  eyeL.setAttribute("r", "1.05");
  eyeL.setAttribute("fill", "#064e3b");
  const eyeR = document.createElementNS(ns, "circle");
  eyeR.setAttribute("cx", "14.1");
  eyeR.setAttribute("cy", "12.9");
  eyeR.setAttribute("r", "1.05");
  eyeR.setAttribute("fill", "#064e3b");
  svg.append(cloud, eyeL, eyeR);
  return svg;
}

function createGeminiStarSvg(): SVGSVGElement {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", "gemini-star-svg");
  svg.setAttribute("aria-hidden", "true");
  const star = document.createElementNS(ns, "path");
  star.setAttribute(
    "d",
    "M12 2.4c.5 4.9 4.7 9.1 9.6 9.6-4.9.5-9.1 4.7-9.6 9.6-.5-4.9-4.7-9.1-9.6-9.6 4.9-.5 9.1-4.7 9.6-9.6Z"
  );
  star.setAttribute("fill", "currentColor");
  svg.appendChild(star);
  return svg;
}

const collapsedDotProgressKeys = new Set<string>();

function formatRadarAge(sec: number): string {
  const s = Math.max(0, Math.round(sec));
  if (s < 60) return `${s}s前`;
  const m = Math.floor(s / 60);
  return `${m}m前`;
}

function formatRadarBytes(bytes: number): string {
  if (!bytes || bytes < 1024) return `${Math.max(0, bytes)}B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)}KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)}MB`;
}

async function requestCommanderReview(roomId: string, prompt: string): Promise<void> {
  const room = rooms.find(r => r.id === roomId);
  if (!room && roomId !== collabRoomId) throw new Error("未找到原频道，无法转交");
  const target = getEffectiveCommander(roomId === collabRoomId ? undefined : room);
  const res = await callTool("collab_assign_task", { roomId, target, kind: "review", prompt, sender: "panel" });
  if (res.ok === false || res.blocked || res.status === "failed") throw new Error(String(res.error || "任务未派发"));
  if (res.deliverViaIdeHost) {
    await sendPromptToIdeHost(String(res.idePrompt || prompt), roomId, String(res.ideConversationId || room?.agIdeConversationId || ""));
  }
}

function buildDotProgressCard(item: FeedItem, roomId: string): HTMLElement {
  const card = document.createElement("div");
  const isRunning = Boolean(item.running);
  const rawChunks = (item.text || "")
    .split(/\n{2,}/)
    .map((s) => s.trim())
    .filter(Boolean);
  const entries = rawChunks.length ? rawChunks : ["已送达云端 Dot，正在处理中…"];
  const isWaitingOnly = rawChunks.length <= 1 && /(?:正在处理中|等待下一条阶段进展)/.test(entries[0]);
  const key = item.key || item.meta || "dot-progress";
  const collapsed = collapsedDotProgressKeys.has(key);

  card.className = `dot-progress-card${isRunning ? " is-running" : " is-done"}${collapsed ? " is-collapsed" : ""}`;
  if (item.meta) card.title = `请求 ID: ${item.meta}`;

  const head = document.createElement("div");
  head.setAttribute("role", "button");
  head.tabIndex = 0;
  head.className = "dot-prog-head";

  const left = document.createElement("span");
  left.className = "dot-prog-head-left";
  const indicator = document.createElement("span");
  indicator.className = `dot-prog-pulse${isRunning ? " live" : ""}`;
  const titleEl = document.createElement("span");
  titleEl.className = "dot-prog-title";
  titleEl.textContent = isWaitingOnly
    ? "Dot 思考中…"
    : isRunning
      ? `Dot 实时进展 · ${entries.length} 条更新`
      : `Dot 阶段记录 · ${entries.length} 条更新`;
  left.append(indicator, titleEl);

  const right = document.createElement("span");
  right.className = "dot-prog-head-right";
  if (isRunning) {
    if (entries.length > 0 && mode !== "rollout") {
      const handoffProgBtn = document.createElement("button");
      handoffProgBtn.type = "button";
      handoffProgBtn.className = "dot-prog-check-btn";
      handoffProgBtn.textContent = "⚡ 交总指挥";
      handoffProgBtn.title = "将 Dot 最新进展一键转交给当前频道指挥端审阅/拍板（不取消原任务）";
      handoffProgBtn.onclick = async (ev) => {
        ev.stopPropagation();
        handoffProgBtn.disabled = true;
        handoffProgBtn.textContent = "转交中…";
        const latestSlice = entries
          .slice(-3)
          .join("\n\n")
          .slice(0, 3600);
        const handoffPrompt = `Dot 在任务执行中回报了以下最新进展（原任务仍在后台运行），请总指挥审阅并在需要时直接拍板回复 Dot：\n\n${latestSlice}`;
        try {
          await requestCommanderReview(roomId, handoffPrompt);
          showTransientHint("已将 Dot 最新进展转交指挥端审阅", 2400);
          handoffProgBtn.textContent = "✓ 已转交";
          void pollCollabOnce(false);
        } catch (err) {
          showTransientHint(`转交失败：${String(err)}`, 3200);
          handoffProgBtn.disabled = false;
          handoffProgBtn.textContent = "⚡ 交总指挥";
        } finally {
          window.setTimeout(() => {
            handoffProgBtn.disabled = false;
            handoffProgBtn.textContent = "⚡ 交总指挥";
          }, 4000);
        }
      };
      right.appendChild(handoffProgBtn);
    }
    const checkBtn = document.createElement("button");
    checkBtn.type = "button";
    checkBtn.className = "dot-prog-check-btn";
    checkBtn.textContent = "🔎 查进展";
    checkBtn.title = "一键轻询 Dot 当前阶段进度（明确声明不取消当前任务）";
    checkBtn.onclick = async (ev) => {
      ev.stopPropagation();
      checkBtn.disabled = true;
      checkBtn.textContent = "查询中…";
      try {
        const res = await callTool("collab_set_pipeline", {
          action: "dot_check_progress",
          roomId,
        });
        if (res.ok === false) {
          showTransientHint(`查进展失败：${String(res.error || "")}`, 3000);
        } else {
          showTransientHint("已轻询 Dot 进展（不取消原任务）", 2400);
        }
      } catch (err) {
        showTransientHint(`查进展失败：${String(err)}`, 3000);
      } finally {
        window.setTimeout(() => {
          checkBtn.disabled = false;
          checkBtn.textContent = "🔎 查进展";
        }, 3500);
      }
    };
    right.appendChild(checkBtn);
  }
  if (item.tsMs) {
    const timeEl = document.createElement("span");
    timeEl.className = "dot-prog-time";
    timeEl.textContent = formatTimeClock(item.tsMs);
    right.appendChild(timeEl);
  }
  const toggleEl = document.createElement("span");
  toggleEl.className = "dot-prog-toggle";
  toggleEl.textContent = collapsed ? "展开 ▸" : "收起 ▾";
  right.appendChild(toggleEl);

  head.append(left, right);
  const toggleCard = () => {
    const nextCollapsed = !card.classList.contains("is-collapsed");
    card.classList.toggle("is-collapsed", nextCollapsed);
    toggleEl.textContent = nextCollapsed ? "展开 ▸" : "收起 ▾";
    if (nextCollapsed) collapsedDotProgressKeys.add(key);
    else collapsedDotProgressKeys.delete(key);
  };
  head.onclick = toggleCard;
  head.onkeydown = (ev) => {
    if (ev.key === "Enter" || ev.key === " ") {
      ev.preventDefault();
      toggleCard();
    }
  };
  card.appendChild(head);

  const list = document.createElement("div");
  list.className = "dot-prog-timeline";
  entries.forEach((rawEntry, idx) => {
    const row = document.createElement("div");
    row.className = `dot-tl-item${idx === entries.length - 1 && isRunning ? " is-latest" : ""}`;

    const rail = document.createElement("span");
    rail.className = "dot-tl-rail";
    const node = document.createElement("span");
    node.className = "dot-tl-node";
    rail.appendChild(node);
    row.appendChild(rail);

    const body = document.createElement("div");
    body.className = "dot-tl-body";
    const tsMatch = rawEntry.match(/^\[(\d{2}:\d{2}:\d{2})\]\s*([\s\S]*)$/);
    const cleanText = tsMatch ? tsMatch[2].trim() : rawEntry;
    if (tsMatch) {
      const tsTag = document.createElement("span");
      tsTag.className = "dot-tl-ts";
      tsTag.textContent = tsMatch[1];
      body.appendChild(tsTag);
    }
    const md = renderMarkdown(cleanText);
    md.root.classList.add("dot-tl-md");
    body.appendChild(md.root);

    row.appendChild(body);
    list.appendChild(row);
  });
  card.appendChild(list);

  // Local workspace activity radar (zero quota cost)
  const radarItems = Array.isArray(item.radar) ? item.radar : [];
  if (isRunning || radarItems.length > 0) {
    const radar = document.createElement("div");
    radar.className = "dot-radar-strip";
    const rHead = document.createElement("div");
    rHead.className = "dot-radar-head";
    const rTitle = document.createElement("span");
    rTitle.textContent = radarItems.length
      ? `📡 工作区活动雷达 · 近 15 分钟 ${radarItems.length} 处写入`
      : "📡 工作区活动雷达 · 近 15 分钟暂无新文件写入";
    const rMeta = document.createElement("span");
    rMeta.textContent = "零额度 · 3s 刷新";
    rHead.append(rTitle, rMeta);
    radar.appendChild(rHead);
    if (radarItems.length > 0) {
      const rList = document.createElement("div");
      rList.className = "dot-radar-list";
      for (const rf of radarItems.slice(0, 5)) {
        const chip = document.createElement("span");
        chip.className = "dot-radar-chip";
        chip.title = `${rf.path} (${formatRadarBytes(rf.sizeBytes)})`;
        const ageSpan = document.createElement("span");
        ageSpan.className = "radar-age";
        ageSpan.textContent = formatRadarAge(rf.ageSec);
        const pathSpan = document.createElement("span");
        pathSpan.textContent = rf.path.length > 34 ? `…${rf.path.slice(-33)}` : rf.path;
        chip.append(ageSpan, pathSpan);
        rList.appendChild(chip);
      }
      radar.appendChild(rList);
    }
    card.appendChild(radar);
  }
  return card;
}

function normalizeSender(raw: unknown, kind: FeedItem["kind"]): SenderKind {
  if (
    raw === "panel" ||
    raw === "antigravity" ||
    raw === "claude" ||
    raw === "codex" ||
    raw === "dot" ||
    raw === "gemini" ||
    raw === "desktop" ||
    raw === "cli" ||
    raw === "exec"
  ) {
    return raw;
  }
  return kind === "user" ? getDefaultUserSender().sender : "codex";
}

function shortenCommandTitle(rawTitle: string): string {
  let s = rawTitle.replace(/^命令:\s*/, "").trim();
  s = s.replace(
    /^["']?(?:[A-Za-z]:\\+windows\\+system32\\+windowspowershell\\+v1\.0\\+powershell\.exe|powershell(?:\.exe)?|pwsh(?:\.exe)?|cmd(?:\.exe)?)["']?\s+(?:-NoProfile\s+)?(?:-Command|-c|\/c)\s+/i,
    ""
  );
  s = s.replace(/^["']|["']$/g, "");
  return s.length > 86 ? `${s.slice(0, 83)}...` : s;
}

function cleanLinkTarget(raw: string): string {
  let s = raw.trim();
  if (s.startsWith("<") && s.endsWith(">") && s.length > 2) {
    s = s.slice(1, -1).trim();
  }
  return s;
}

function toFileUri(pathStr: string): string | null {
  const clean = cleanLinkTarget(pathStr);
  if (/^file:\/\//i.test(clean)) return encodeURI(clean);
  if (/^[A-Za-z]:[\\/]/.test(clean)) {
    const normalized = clean.replace(/\\/g, "/");
    return `file:///${encodeURI(normalized)}`;
  }
  return null;
}

function openFileInEditor(target: string): void {
  const clean = cleanLinkTarget(target);
  if (/^https?:\/\//i.test(clean)) {
    if (STANDALONE_CFG) {
      window.open(clean, "_blank", "noopener,noreferrer");
    } else {
      void app.openLink({ url: clean });
    }
    return;
  }
  if (STANDALONE_CFG) {
    void openFileViewerModal("", clean);
    return;
  }
  const uri = toFileUri(clean);
  if (uri) {
    void app
      .request(
        { method: "com.google.antigravity/toggle-aux-pane", params: { tabType: "fileView", uri } },
        { "~standard": { version: 1, vendor: "codex-app-bridge", validate: (value: unknown) => ({ value }) } }
      )
      .catch(() => {
        showTransientHint("当前视图无法直接拉起 IDE 侧栏，可点「系统打开」", 3200);
      });
  }
}

async function openLocalPathInOs(target: string): Promise<void> {
  const clean = cleanLinkTarget(target);
  if (!clean) return;
  try {
    await callTool("codex_open_local_path", { path: clean });
    showTransientHint("已用系统默认程序打开", 2000);
  } catch (err) {
    showTransientHint(`系统打开失败: ${String(err)}`, 4000);
  }
}

function closeFileViewerModal(): void {
  els.fileViewerModal.classList.add("hidden");
  els.fileViewerBody.innerHTML = "";
  fileViewerCurrentPath = "";
}

async function openFileViewerModal(label: string, target: string): Promise<void> {
  const clean = cleanLinkTarget(target);
  fileViewerCurrentPath = clean;
  els.fileViewerTitle.textContent = label || clean.split(/[\\/]/).pop() || "文档预览";
  els.fileViewerTitle.title = clean;
  els.fileViewerMeta.textContent = "加载中...";
  els.fileViewerBody.innerHTML = '<div class="md-img-status">正在读取文件内容...</div>';
  els.fileViewerModal.classList.remove("hidden");

  try {
    const res = await callTool("codex_read_local_file", { path: clean, maxBytes: 240000 });
    if (fileViewerCurrentPath !== clean) return;
    const sizeBytes = Number(res.sizeBytes || 0);
    const isDir = Boolean(res.isDir);
    const sizeStr = isDir
      ? `${sizeBytes} 项`
      : sizeBytes >= 1024
        ? `${(sizeBytes / 1024).toFixed(1)} KB`
        : `${sizeBytes} B`;
    els.fileViewerMeta.textContent = `${String(res.name || "")} · ${sizeStr}`;
    els.fileViewerBody.innerHTML = "";

    const content = String(res.content || "");
    if (res.isMarkdown) {
      const md = renderMarkdown(content, `file:${clean}`);
      els.fileViewerBody.appendChild(md.root);
    } else {
      const pre = document.createElement("pre");
      pre.className = "file-viewer-code";
      pre.textContent = content;
      els.fileViewerBody.appendChild(pre);
    }
    if (res.truncated) {
      const note = document.createElement("div");
      note.className = "file-viewer-note";
      note.textContent = "注：文件较大，预览已截断至前 240 KB，点击右上角「系统打开」或「IDE 打开」查看完整内容。";
      els.fileViewerBody.appendChild(note);
    }
  } catch (err) {
    if (fileViewerCurrentPath !== clean) return;
    els.fileViewerMeta.textContent = "读取失败";
    els.fileViewerBody.innerHTML = "";
    const errDiv = document.createElement("div");
    errDiv.className = "md-img-status error";
    errDiv.textContent = `无法预览该文件：${String(err)}`;
    els.fileViewerBody.appendChild(errDiv);
  }
}

function formatImageMeta(info: CachedImageInfo): string {
  const parts: string[] = [];
  if (info.width && info.height) parts.push(`${info.width}×${info.height}`);
  if (info.sizeBytes && info.sizeBytes > 0) {
    const kb = info.sizeBytes / 1024;
    parts.push(kb >= 1024 ? `${(kb / 1024).toFixed(1)} MB` : `${Math.round(kb)} KB`);
  }
  return parts.join(" · ");
}

async function fetchImagePreview(target: string, maxWidth = 1600): Promise<CachedImageInfo> {
  const clean = cleanLinkTarget(target);
  const cacheKey = `${clean}::${maxWidth}`;
  const cached = imagePreviewCache.get(cacheKey);
  if (cached) return cached;
  const res = await callTool("codex_read_local_image", { path: clean, maxWidth });
  const dataUrl = typeof res.dataUrl === "string" ? res.dataUrl : "";
  if (!dataUrl) throw new Error("未返回图片数据");
  const info: CachedImageInfo = {
    dataUrl,
    width: typeof res.width === "number" ? res.width : undefined,
    height: typeof res.height === "number" ? res.height : undefined,
    sizeBytes: typeof res.sizeBytes === "number" ? res.sizeBytes : undefined,
    name: typeof res.name === "string" ? res.name : undefined,
  };
  imagePreviewCache.set(cacheKey, info);
  return info;
}

function openImageLightbox(label: string, target: string, info: CachedImageInfo, opener?: HTMLElement): void {
  lightboxCurrentPath = target ? cleanLinkTarget(target) : "";
  els.imgLightboxTitle.textContent = label || info.name || "图片预览";
  els.imgLightboxMeta.textContent = formatImageMeta(info);
  els.imgLightboxImg.src = info.dataUrl;
  const hasLocalPath = Boolean(lightboxCurrentPath);
  els.imgLightboxOpenFileBtn.classList.toggle("hidden", !hasLocalPath);
  els.imgLightboxOpenOsBtn.classList.toggle("hidden", !hasLocalPath);
  if (opener) openFocusedDialog(els.imgLightboxModal, opener, els.imgLightboxCloseBtn);
  else els.imgLightboxModal.classList.remove("hidden");
}

function closeImageLightbox(): void {
  if (dialogOpeners.has(els.imgLightboxModal)) closeFocusedDialog(els.imgLightboxModal);
  else els.imgLightboxModal.classList.add("hidden");
  els.imgLightboxImg.src = "";
  lightboxCurrentPath = "";
}

interface MarkdownImageEntry {
  label: string;
  target: string;
  imgKey: string;
  chipEl: HTMLAnchorElement;
}

interface MarkdownRenderContext {
  scopeKey: string;
  images: MarkdownImageEntry[];
  onToggleImage: (entry: MarkdownImageEntry) => void;
  onBoardReference?: (seq: number, opener: HTMLButtonElement) => void;
}

function appendMarkdownText(parent: HTMLElement, text: string, ctx?: MarkdownRenderContext): void {
  const jump = ctx?.onBoardReference;
  if (!jump) {
    parent.appendChild(document.createTextNode(text));
    return;
  }
  let offset = 0;
  for (const match of text.matchAll(/\[done\]|(?<![\w/#])#([1-9]\d*)(?![\w])/gi)) {
    parent.appendChild(document.createTextNode(text.slice(offset, match.index)));
    if (match[1]) {
      const ref = document.createElement("button");
      ref.type = "button";
      ref.className = "sw-post-ref";
      ref.textContent = match[0];
      ref.title = `跳到留言 ${match[0]}`;
      ref.onclick = () => jump(Number(match[1]), ref);
      parent.appendChild(ref);
    } else {
      const done = document.createElement("span");
      done.className = "sw-post-done";
      done.textContent = "[done]";
      parent.appendChild(done);
    }
    offset = match.index + match[0].length;
  }
  if (offset < text.length) parent.appendChild(document.createTextNode(text.slice(offset)));
}

function appendInlineMarkdown(parent: HTMLElement, text: string, ctx?: MarkdownRenderContext): void {
  const tokenRe = /(!?\[[^\]]+\]\([^)]+\)|`[^`]+`|\*\*[^*]+\*\*|\*[^*]+\*)/g;
  let lastIndex = 0;
  let match: RegExpExecArray | null;

  while ((match = tokenRe.exec(text)) !== null) {
    if (match.index > lastIndex) {
      appendMarkdownText(parent, text.slice(lastIndex, match.index), ctx);
    }
    const token = match[0];
    if (token.startsWith("`") && token.endsWith("`")) {
      const code = document.createElement("code");
      code.className = "md-inline-code";
      code.textContent = token.slice(1, -1);
      parent.appendChild(code);
    } else if (token.startsWith("**") && token.endsWith("**")) {
      const strong = document.createElement("strong");
      appendInlineMarkdown(strong, token.slice(2, -2), ctx);
      parent.appendChild(strong);
    } else if (token.startsWith("*") && token.endsWith("*")) {
      const em = document.createElement("em");
      appendInlineMarkdown(em, token.slice(1, -1), ctx);
      parent.appendChild(em);
    } else {
      const isImg = token.startsWith("!");
      const inner = token.slice(isImg ? 2 : 1, -1);
      const sep = inner.indexOf("](");
      if (sep !== -1) {
        const label = inner.slice(0, sep);
        const target = cleanLinkTarget(inner.slice(sep + 2));
        const looksImage = isImg || /\.(png|jpe?g|webp|gif|bmp)(?:[?#].*)?$/i.test(target);
        const isLocalImg = looksImage && !/^https?:\/\//i.test(target) && Boolean(toFileUri(target));

        const chip = document.createElement("a");
        chip.href = "#";
        chip.title = isLocalImg ? `${target}（点击展开/收起图片）` : target;

        if (isLocalImg && ctx) {
          const imgKey = `${ctx.scopeKey}::${target}`;
          const isOpen = expandedImages.has(imgKey);
          chip.className = isOpen ? "md-file-chip is-image expanded" : "md-file-chip is-image";
          chip.textContent = `🖼 ${label} ${isOpen ? "▾" : "▸"}`;
          const entry: MarkdownImageEntry = { label, target, imgKey, chipEl: chip };
          ctx.images.push(entry);
          chip.onclick = (ev) => {
            ev.preventDefault();
            ctx.onToggleImage(entry);
          };
        } else {
          const isLocalFile = !/^https?:\/\//i.test(target) && Boolean(toFileUri(target));
          chip.className = looksImage ? "md-file-chip is-image" : "md-file-chip";
          chip.textContent = looksImage ? `🖼 ${label}` : label;
          chip.onclick = (ev) => {
            ev.preventDefault();
            if (isLocalFile && !looksImage) {
              void openFileViewerModal(label, target);
            } else {
              openFileInEditor(target);
            }
          };
        }
        parent.appendChild(chip);
      } else {
        parent.appendChild(document.createTextNode(token));
      }
    }
    lastIndex = tokenRe.lastIndex;
  }
  if (lastIndex < text.length) {
    appendMarkdownText(parent, text.slice(lastIndex), ctx);
  }
}

function isTableSeparatorLine(line: string): boolean {
  const trimmed = line.trim();
  if (!trimmed.includes("|") || !trimmed.includes("-")) return false;
  const cells = trimmed.replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
  return cells.length >= 2 && cells.every((c) => /^:?-{2,}:?$/.test(c));
}

function splitTableRow(line: string): string[] {
  return line.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
}

const markdownRule = /^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/;
const markdownHeading = /^ {0,3}(#{1,6})[ \t]+(.+)$/;
const markdownQuote = /^\s*>[ \t]?/;

function startsMarkdownBlock(lines: string[], index: number): boolean {
  const line = lines[index];
  return line.trimStart().startsWith("```") || markdownHeading.test(line) || markdownQuote.test(line) ||
    markdownRule.test(line) || (line.includes("|") && index + 1 < lines.length && isTableSeparatorLine(lines[index + 1]));
}

function readMarkdownListMarker(line: string) {
  const match = /^([ \t]*)([-+*•]|\d+[.)])([ \t]+)(.*)$/.exec(line);
  if (!match) return null;
  const indent = match[1].replace(/\t/g, "    ").length;
  return {
    indent,
    contentColumn: indent + match[2].length + match[3].replace(/\t/g, "    ").length,
    ordinal: /^\d/.test(match[2]) ? Number.parseInt(match[2], 10) : null,
    text: match[4],
  };
}

function renderMarkdownList(
  lines: string[],
  start: number,
  first: NonNullable<ReturnType<typeof readMarkdownListMarker>>,
  ctx: MarkdownRenderContext,
): { list: HTMLElement; next: number } {
  type Marker = typeof first;
  const appendItem = (list: HTMLElement, marker: Marker): HTMLLIElement => {
    const item = document.createElement("li");
    const task = /^\[([ xX])\](?:[ \t]+|$)/.exec(marker.text);
    if (task && list.tagName === "UL") {
      item.className = "md-task-item";
      const check = document.createElement("input");
      check.type = "checkbox";
      check.disabled = true;
      check.checked = task[1].toLowerCase() === "x";
      check.setAttribute("aria-label", "任务完成状态");
      item.appendChild(check);
      appendInlineMarkdown(item, marker.text.slice(task[0].length), ctx);
    } else {
      appendInlineMarkdown(item, marker.text, ctx);
    }
    list.appendChild(item);
    return item;
  };
  const newLevel = (marker: Marker) => {
    const ordered = marker.ordinal !== null;
    const list = ordered ? document.createElement("ol") : document.createElement("ul");
    if (list instanceof HTMLOListElement && marker.ordinal !== null && marker.ordinal !== 1) {
      list.start = marker.ordinal;
    }
    return { list, ordered, indent: marker.indent, contentColumn: marker.contentColumn, item: appendItem(list, marker) };
  };

  const root = newLevel(first);
  const stack = [root];
  let blank = false;
  let next = start + 1;
  for (; next < lines.length; next++) {
    const line = lines[next];
    if (!line.trim()) {
      blank = true;
      continue;
    }
    if (startsMarkdownBlock(lines, next)) break;
    const marker = readMarkdownListMarker(line);
    let level = stack[stack.length - 1];
    if (marker) {
      const ordered = marker.ordinal !== null;
      while (stack.length > 1 && (marker.indent < level.indent ||
        (marker.indent === level.indent && ordered !== level.ordered))) {
        stack.pop();
        level = stack[stack.length - 1];
      }
      if (marker.indent === level.indent && ordered === level.ordered) {
        level.item = appendItem(level.list, marker);
        level.contentColumn = marker.contentColumn;
      } else if (marker.indent >= level.contentColumn) {
        const child = newLevel(marker);
        level.item.appendChild(child.list);
        stack.push(child);
      } else {
        break;
      }
    } else {
      const indent = (line.match(/^[ \t]*/)?.[0] || "").replace(/\t/g, "    ").length;
      let parentIndex = stack.length - 1;
      while (parentIndex >= 0 && indent < stack[parentIndex].contentColumn) parentIndex--;
      if (parentIndex >= 0) {
        stack.length = parentIndex + 1;
        level = stack[parentIndex];
      } else if (blank) {
        break;
      }
      level.item.appendChild(document.createElement("br"));
      appendInlineMarkdown(level.item, line.trimStart(), ctx);
    }
    blank = false;
  }
  return { list: root.list, next };
}

function renderMarkdown(
  text: string,
  scopeKey = "md",
  autoExpandImages = false,
  onBoardReference?: MarkdownRenderContext["onBoardReference"],
): { root: HTMLElement; bindFooterToggle: (slot: HTMLElement) => void } {
  const root = document.createElement("div");
  root.className = "md-body";
  const shelf = document.createElement("div");
  shelf.className = "md-img-shelf";
  const cardByKey = new Map<string, HTMLElement>();
  let footerToggleBtn: HTMLButtonElement | null = null;

  const updateFooterToggleLabel = () => {
    if (!footerToggleBtn) return;
    const uniqueEntries = dedupImages();
    if (uniqueEntries.length < 2) {
      footerToggleBtn.classList.add("hidden");
      return;
    }
    const allOpen = uniqueEntries.every((e) => expandedImages.has(e.imgKey));
    footerToggleBtn.classList.remove("hidden");
    footerToggleBtn.textContent = allOpen
      ? `🖼 收起全部图片 (${uniqueEntries.length})`
      : `🖼 展开全部图片 (${uniqueEntries.length})`;
  };

  const dedupImages = (): MarkdownImageEntry[] => {
    const seen = new Set<string>();
    const out: MarkdownImageEntry[] = [];
    for (const e of ctx.images) {
      if (seen.has(e.imgKey)) continue;
      seen.add(e.imgKey);
      out.push(e);
    }
    return out;
  };

  const syncChipState = (imgKey: string, open: boolean) => {
    for (const e of ctx.images) {
      if (e.imgKey === imgKey) {
        e.chipEl.classList.toggle("expanded", open);
        e.chipEl.textContent = `🖼 ${e.label} ${open ? "▾" : "▸"}`;
      }
    }
  };

  const mountImageCard = (entry: MarkdownImageEntry) => {
    if (cardByKey.has(entry.imgKey)) return;
    const card = document.createElement("div");
    card.className = "md-img-card";

    const head = document.createElement("div");
    head.className = "md-img-card-head";

    const titleWrap = document.createElement("div");
    titleWrap.className = "md-img-card-title";
    titleWrap.textContent = entry.label;
    titleWrap.title = entry.target;
    const metaSpan = document.createElement("span");
    metaSpan.className = "md-img-card-meta";
    titleWrap.appendChild(metaSpan);

    const actions = document.createElement("div");
    actions.className = "md-img-card-actions";

    const zoomBtn = document.createElement("button");
    zoomBtn.type = "button";
    zoomBtn.className = "md-img-btn";
    zoomBtn.textContent = "放大";
    zoomBtn.disabled = true;

    const openBtn = document.createElement("button");
    openBtn.type = "button";
    openBtn.className = "md-img-btn";
    openBtn.textContent = "原图";
    openBtn.onclick = () => openFileInEditor(entry.target);

    const hideBtn = document.createElement("button");
    hideBtn.type = "button";
    hideBtn.className = "md-img-btn";
    hideBtn.textContent = "收起";
    hideBtn.onclick = () => toggleImage(entry, false);

    actions.appendChild(zoomBtn);
    actions.appendChild(openBtn);
    actions.appendChild(hideBtn);
    head.appendChild(titleWrap);
    head.appendChild(actions);

    const body = document.createElement("div");
    body.className = "md-img-body";
    const statusEl = document.createElement("div");
    statusEl.className = "md-img-status";
    statusEl.textContent = "加载图片中...";
    body.appendChild(statusEl);

    card.appendChild(head);
    card.appendChild(body);
    cardByKey.set(entry.imgKey, card);
    shelf.appendChild(card);

    void fetchImagePreview(entry.target, 1600)
      .then((info) => {
        if (!card.isConnected) return;
        metaSpan.textContent = formatImageMeta(info);
        body.innerHTML = "";
        const img = document.createElement("img");
        img.className = "md-img-preview";
        img.src = info.dataUrl;
        img.alt = entry.label;
        img.title = "点击放大查看";
        img.onclick = () => openImageLightbox(entry.label, entry.target, info);
        zoomBtn.disabled = false;
        zoomBtn.onclick = () => openImageLightbox(entry.label, entry.target, info);
        body.appendChild(img);
      })
      .catch((err) => {
        if (!card.isConnected) return;
        statusEl.className = "md-img-status error";
        statusEl.textContent = `图片加载失败（如刚升级请先重载 MCP 服务）: ${String(err)}`;
      });
  };

  const toggleImage = (entry: MarkdownImageEntry, force?: boolean) => {
    const nextOpen = force !== undefined ? force : !expandedImages.has(entry.imgKey);
    if (nextOpen) {
      collapsedImages.delete(entry.imgKey);
      expandedImages.add(entry.imgKey);
      mountImageCard(entry);
    } else {
      expandedImages.delete(entry.imgKey);
      collapsedImages.add(entry.imgKey);
      const oldCard = cardByKey.get(entry.imgKey);
      if (oldCard) {
        oldCard.remove();
        cardByKey.delete(entry.imgKey);
      }
    }
    syncChipState(entry.imgKey, nextOpen);
    updateFooterToggleLabel();
  };

  const ctx: MarkdownRenderContext = {
    scopeKey,
    images: [],
    onToggleImage: (entry) => toggleImage(entry),
    onBoardReference,
  };

  const lines = text.replace(/\r\n/g, "\n").split("\n");
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    if (line.trimStart().startsWith("```")) {
      const rawLang = line.trimStart().slice(3).trim().toLowerCase();
      const codeLines: string[] = [];
      i++;
      while (i < lines.length && !lines[i].trimStart().startsWith("```")) {
        codeLines.push(lines[i]);
        i++;
      }
      if (i < lines.length) i++;
      const block = document.createElement("div");
      block.className = "md-code-block";
      const head = document.createElement("div");
      head.className = "md-code-head";
      const langSpan = document.createElement("span");
      langSpan.className = "md-code-lang";
      langSpan.textContent = rawLang;
      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "md-code-copy";
      const copyIconSvg =
        '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg>';
      const checkIconSvg =
        '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"></polyline></svg>';
      copyBtn.innerHTML = `${copyIconSvg}<span>复制</span>`;
      const codeStr = codeLines.join("\n");
      copyBtn.onclick = () => {
        void copyTextToClipboard(codeStr).then((ok) => {
          if (!ok) {
            showTransientHint("复制受限，请手动选中代码按 Ctrl+C", 2500);
            return;
          }
          copyBtn.classList.add("copied");
          copyBtn.innerHTML = `${checkIconSvg}<span>已复制</span>`;
          setTimeout(() => {
            copyBtn.classList.remove("copied");
            copyBtn.innerHTML = `${copyIconSvg}<span>复制</span>`;
          }, 1200);
        });
      };
      head.appendChild(langSpan);
      head.appendChild(copyBtn);
      const pre = document.createElement("pre");
      pre.textContent = codeStr;
      block.appendChild(head);
      block.appendChild(pre);
      root.appendChild(block);
      continue;
    }

    if (!line.trim()) {
      i++;
      continue;
    }

    // GFM Markdown Table
    if (line.includes("|") && i + 1 < lines.length && isTableSeparatorLine(lines[i + 1])) {
      const headers = splitTableRow(line);
      const sepCells = splitTableRow(lines[i + 1]);
      const aligns = sepCells.map((c) => {
        const left = c.startsWith(":");
        const right = c.endsWith(":");
        if (left && right) return "center";
        if (right) return "right";
        return "left";
      });
      i += 2;
      const bodyRows: string[][] = [];
      while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
        bodyRows.push(splitTableRow(lines[i]));
        i++;
      }
      const wrap = document.createElement("div");
      wrap.className = "md-table-wrap";
      const table = document.createElement("table");
      table.className = "md-table";
      const thead = document.createElement("thead");
      const htr = document.createElement("tr");
      headers.forEach((hc, colIdx) => {
        const th = document.createElement("th");
        if (aligns[colIdx] && aligns[colIdx] !== "left") th.style.textAlign = aligns[colIdx];
        appendInlineMarkdown(th, hc, ctx);
        htr.appendChild(th);
      });
      thead.appendChild(htr);
      table.appendChild(thead);

      const tbody = document.createElement("tbody");
      for (const rCells of bodyRows) {
        const tr = document.createElement("tr");
        headers.forEach((_, colIdx) => {
          const td = document.createElement("td");
          if (aligns[colIdx] && aligns[colIdx] !== "left") td.style.textAlign = aligns[colIdx];
          appendInlineMarkdown(td, rCells[colIdx] ?? "", ctx);
          tr.appendChild(td);
        });
        tbody.appendChild(tr);
      }
      table.appendChild(tbody);
      wrap.appendChild(table);
      root.appendChild(wrap);
      continue;
    }

    if (markdownRule.test(line)) {
      root.appendChild(document.createElement("hr"));
      i++;
      continue;
    }

    const headingMatch = markdownHeading.exec(line);
    if (headingMatch) {
      const level = headingMatch[1].length;
      const h = document.createElement(`h${level}`);
      appendInlineMarkdown(h, headingMatch[2], ctx);
      root.appendChild(h);
      i++;
      continue;
    }

    if (markdownQuote.test(line)) {
      const bq = document.createElement("blockquote");
      const quoteLines: string[] = [];
      while (i < lines.length && markdownQuote.test(lines[i])) {
        quoteLines.push(lines[i].replace(markdownQuote, ""));
        i++;
      }
      appendInlineMarkdown(bq, quoteLines.join("\n"), ctx);
      root.appendChild(bq);
      continue;
    }

    const marker = readMarkdownListMarker(line);
    if (marker) {
      const { list, next } = renderMarkdownList(lines, i, marker, ctx);
      root.appendChild(list);
      i = next;
      continue;
    }

    const paraLines: string[] = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !startsMarkdownBlock(lines, i) &&
      !readMarkdownListMarker(lines[i])
    ) {
      paraLines.push(lines[i]);
      i++;
    }
    const p = document.createElement("p");
    paraLines.forEach((pl, idx) => {
      if (idx > 0) p.appendChild(document.createElement("br"));
      appendInlineMarkdown(p, pl, ctx);
    });
    root.appendChild(p);
  }

  root.appendChild(shelf);
  // Restore any images the user already expanded before re-render (or auto-expand user bubble images)
  for (const entry of dedupImages()) {
    if (expandedImages.has(entry.imgKey) || (autoExpandImages && !collapsedImages.has(entry.imgKey))) {
      expandedImages.add(entry.imgKey);
      mountImageCard(entry);
      syncChipState(entry.imgKey, true);
    }
  }

  const bindFooterToggle = (slot: HTMLElement) => {
    const uniqueEntries = dedupImages();
    if (uniqueEntries.length < 2) return;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "wx-expand-imgs-btn";
    footerToggleBtn = btn;
    updateFooterToggleLabel();
    btn.onclick = () => {
      const list = dedupImages();
      const allOpen = list.every((e) => expandedImages.has(e.imgKey));
      for (const e of list) {
        toggleImage(e, !allOpen);
      }
    };
    slot.appendChild(btn);
  };

  return { root, bindFooterToggle };
}

function upsertItemInStore(
  list: FeedItem[],
  index: Map<string, number>,
  itemData: Omit<FeedItem, "text">,
  deltaText: string,
  replace = false
): void {
  const idx = index.get(itemData.key);
  if (idx === undefined) {
    index.set(itemData.key, list.length);
    list.push({ ...itemData, tsMs: normalizeTsMs(itemData.tsMs), text: deltaText });
  } else {
    const item = list[idx];
    item.sender = itemData.sender || item.sender;
    item.senderName = itemData.senderName || item.senderName;
    item.title = itemData.title || item.title;
    item.meta = itemData.meta || item.meta;
    if (itemData.taskId) item.taskId = itemData.taskId;
    if (itemData.turnId) item.turnId = itemData.turnId;
    if (itemData.tsMs && Number.isFinite(itemData.tsMs)) item.tsMs = itemData.tsMs;
    if (itemData.running !== undefined) item.running = itemData.running;
    if (itemData.fromHub !== undefined) item.fromHub = itemData.fromHub;
    if (itemData.turnUsage) item.turnUsage = itemData.turnUsage;
    item.text = replace ? deltaText : item.text + deltaText;
  }
}

function upsertBridgeItem(
  key: string,
  kind: FeedItem["kind"],
  sender: SenderKind,
  senderName: string,
  title: string,
  meta: string,
  deltaText: string,
  replace = false,
  tsMs?: number,
  running?: boolean,
  fromHub?: boolean,
  turnUsage?: TurnUsage
): void {
  upsertItemInStore(
    bridgeItems,
    bridgeItemIndex,
    { key, kind, sender, senderName, title, meta, tsMs: normalizeTsMs(tsMs), running, fromHub, turnUsage },
    deltaText,
    replace
  );
}

function extractCodexTurnId(raw?: string): string {
  if (!raw) return "";
  const m = /^(?:msg|cmd|file|reason|rsn|plan|mcp|summary|turnerr|clive:(?:msg|cmd|rsn)):([^:]+)(?::|$)/.exec(raw);
  return m ? m[1] : "";
}

function readFeedItemIds(raw: Record<string, unknown>): Pick<FeedItem, "taskId" | "turnId"> {
  return {
    taskId: typeof raw.taskId === "string" ? raw.taskId : undefined,
    turnId: typeof raw.turnId === "string" ? raw.turnId : undefined,
  };
}

function loadHistoryItems(items: Array<Record<string, unknown>>): void {
  bridgeItems = [];
  bridgeItemIndex.clear();
  turnUsageByTurnId.clear();
  for (const it of items) {
    const key = String(it.key || `hist:${bridgeItems.length}`);
    const kindRaw = String(it.kind || "assistant");
    const kind: FeedItem["kind"] =
      kindRaw === "user" || kindRaw === "reasoning" || kindRaw === "tool" || kindRaw === "error"
        ? kindRaw
        : "assistant";
    const sender = normalizeSender(it.sender, kind);
    const senderName =
      sender === "codex"
        ? "Codex"
        : String(it.senderName || (kind === "user" ? getDefaultUserSender().senderName : "Codex"));
    const tsMs = normalizeTsMs(it.tsMs);
    const fromHub = Boolean(it.fromHub);
    const turnUsage = parseTurnUsage(it.turnUsage);
    if (turnUsage) {
      const tid = extractCodexTurnId(key);
      if (tid) turnUsageByTurnId.set(tid, turnUsage);
    }
    upsertBridgeItem(
      key,
      kind,
      sender,
      senderName,
      String(it.title || senderName),
      String(it.meta || ""),
      String(it.text || ""),
      true,
      tsMs,
      false,
      fromHub,
      turnUsage
    );
  }
}

function extractUserInputText(content: unknown): string {
  if (!Array.isArray(content)) return "";
  const parts: string[] = [];
  for (const c of content) {
    if (!c || typeof c !== "object") continue;
    const obj = c as Record<string, unknown>;
    if (obj.type === "text" && typeof obj.text === "string") {
      parts.push(obj.text);
    } else if (obj.type === "image" || obj.type === "localImage") {
      parts.push(`[image: ${String(obj.path || obj.url || obj.fileId || "")}]`);
    } else if (obj.type === "skill" || obj.type === "mention") {
      parts.push(`[${String(obj.type)}: ${String(obj.name || obj.path || "")}]`);
    }
  }
  return parts.join("\n");
}

function handleStructuredItem(
  turnId: string,
  item: Record<string, unknown>,
  completed: boolean,
  fallbackTsMs?: number
): void {
  const itype = String(item.type || "");
  const id = String(item.id || "");
  const turnShort = turnId.slice(0, 8);
  const itemTsMs = normalizeTsMs(item.completedAtMs ?? item.startedAtMs, fallbackTsMs);

  if (itype === "userMessage") {
    const text = extractUserInputText(item.content);
    if (!text) return;
    const clientId = String(item.clientId || "");
    const localIdx = pendingLocalUsers.indexOf(text);
    if (localIdx !== -1) {
      pendingLocalUsers.splice(localIdx, 1);
      return;
    }
    if (clientId.startsWith("panel:")) {
      upsertBridgeItem(`user:${turnId}:${id}`, "user", "panel", "我", "我", turnShort, text, true, itemTsMs, false);
      return;
    }
    upsertBridgeItem(`user:${turnId}:${id}`, "user", "antigravity", "Antigravity", "Antigravity", turnShort, text, true, itemTsMs, false);
  } else if (itype === "commandExecution") {
    const cmd = Array.isArray(item.command) ? item.command.join(" ") : String(item.command || "");
    const exitCode =
      item.exitCode !== undefined && item.exitCode !== null ? `exit=${item.exitCode}` : completed ? "done" : "running";
    const output = typeof item.aggregatedOutput === "string" ? item.aggregatedOutput : "";
    upsertBridgeItem(`cmd:${turnId}:${id}`, "tool", "codex", "Codex", cmd ? `命令: ${cmd}` : `命令: ${id}`, exitCode, output, completed && Boolean(output), itemTsMs, !completed);
  } else if (itype === "fileChange") {
    const changes = Array.isArray(item.changes) ? item.changes : [];
    const lines = changes
      .slice(0, 15)
      .map((ch) => {
        if (!ch || typeof ch !== "object") return "";
        const c = ch as Record<string, unknown>;
        return `${String(c.kind || "")} ${String(c.path || "")}`.trim();
      })
      .filter(Boolean);
    upsertBridgeItem(`file:${turnId}:${id}`, "tool", "codex", "Codex", `文件变更 (${changes.length})`, String(item.status || (completed ? "done" : "running")), lines.join("\n"), completed && lines.length > 0, itemTsMs, !completed);
  } else if (itype === "agentMessage" && completed && typeof item.text === "string" && item.text) {
    upsertBridgeItem(`msg:${turnId}:${id}`, "assistant", "codex", "Codex", "Codex", turnShort, item.text, true, itemTsMs, false);
  } else if (itype === "reasoning" && completed) {
    const summary = Array.isArray(item.summary) ? item.summary.filter((s) => typeof s === "string").join("\n") : "";
    if (summary) {
      upsertBridgeItem(`reason:${turnId}:${id}`, "reasoning", "codex", "Codex", "思考过程", turnShort, summary, true, itemTsMs, false);
    }
  } else if (itype === "plan" && typeof item.text === "string" && item.text) {
    upsertBridgeItem(`plan:${turnId}:${id}`, "reasoning", "codex", "Codex", "计划", turnShort, item.text, completed, itemTsMs, !completed);
  } else if (itype === "mcpToolCall" || itype === "dynamicToolCall") {
    const label = [item.server || item.namespace, item.tool || item.name].filter(Boolean).join(".");
    upsertBridgeItem(`mcp:${turnId}:${id}`, "tool", "codex", "Codex", `工具: ${label || itype}`, String(item.status || (completed ? "done" : "running")), JSON.stringify(item.arguments ?? {}), completed, itemTsMs, !completed);
  }
}

function applyIncomingEvents(events: Array<Record<string, unknown>>): void {
  for (const ev of events) {
    const method = String(ev.method || "");
    const evThreadId = typeof ev.threadId === "string" ? ev.threadId : "";
    if (selectedThreadId && evThreadId && evThreadId !== selectedThreadId) {
      continue;
    }
    const turnId = String(ev.turnId || "");
    const params = (ev.params && typeof ev.params === "object" ? ev.params : {}) as Record<string, unknown>;
    const itemId = String(params.itemId || ev.seq || "");
    const evTsMs = typeof ev.ts === "number" ? Math.round(ev.ts * 1000) : Date.now();

    if (method === "turn/started") {
      activeTurnId = turnId || activeTurnId;
      if (!turnStartedAtMs) turnStartedAtMs = Date.now();
      codexBridgeError = false;
    } else if (method === "turn/completed") {
      activeTurnId = null;
      turnStartedAtMs = null;
      for (const item of bridgeItems) {
        if (item.running) item.running = false;
      }
      if (selectedThreadId) void loadThreadHistory(selectedThreadId);
    } else if (method === "item/agentMessage/delta") {
      upsertBridgeItem(`msg:${turnId}:${itemId}`, "assistant", "codex", "Codex", "Codex", turnId.slice(0, 8), String(params.delta || ""), false, evTsMs, true);
    } else if (method === "item/reasoning/summaryTextDelta" || method === "item/reasoning/textDelta") {
      upsertBridgeItem(`reason:${turnId}:${itemId}`, "reasoning", "codex", "Codex", "思考过程", turnId.slice(0, 8), String(params.delta || ""), false, evTsMs, true);
    } else if (method === "item/commandExecution/outputDelta") {
      upsertBridgeItem(`cmd:${turnId}:${itemId}`, "tool", "codex", "Codex", "命令输出", turnId.slice(0, 8), String(params.delta || ""), false, evTsMs, true);
    } else if (method === "item/fileChange/outputDelta") {
      upsertBridgeItem(`file:${turnId}:${itemId}`, "tool", "codex", "Codex", "文件变更", turnId.slice(0, 8), String(params.delta || ""), false, evTsMs, true);
    } else if (method === "item/plan/delta") {
      upsertBridgeItem(`plan:${turnId}:${itemId}`, "reasoning", "codex", "Codex", "计划", turnId.slice(0, 8), String(params.delta || ""), false, evTsMs, true);
    } else if (method === "item/started" && params.item && typeof params.item === "object") {
      handleStructuredItem(turnId, params.item as Record<string, unknown>, false, evTsMs);
    } else if (method === "item/completed" && params.item && typeof params.item === "object") {
      handleStructuredItem(turnId, params.item as Record<string, unknown>, true, evTsMs);
    } else if (method === "error" || method === "bridge/disconnected") {
      const errMsg = String(params.message || JSON.stringify(params));
      codexBridgeError = true;
      upsertBridgeItem(`err:${ev.seq}`, "error", "codex", "Codex", "错误", "", errMsg, true, evTsMs, false);
    }
  }
  updateTopBadges();
  updateProgressStrip();
}

function clearCollabLiveItems(): void {
  collabLiveCodexItems = [];
  collabLiveCodexIndex.clear();
}

function removeCollabLiveItem(turnId: string, itemId: string): void {
  if (!turnId || !itemId || !collabLiveCodexItems.length) return;
  const targets = new Set([
    `clive:msg:${turnId}:${itemId}`,
    `clive:cmd:${turnId}:${itemId}`,
    `clive:rsn:${turnId}:${itemId}`,
  ]);
  const next = collabLiveCodexItems.filter((it) => !targets.has(it.key));
  if (next.length !== collabLiveCodexItems.length) {
    collabLiveCodexItems = next;
    collabLiveCodexIndex.clear();
    collabLiveCodexItems.forEach((it, idx) => collabLiveCodexIndex.set(it.key, idx));
  }
}

function applyRoomStatuses(raw: unknown): void {
  if (!raw || typeof raw !== "object") return;
  const obj = raw as Record<string, unknown>;
  const next: Record<string, RoomLiveStatus> = {};
  for (const [rid, val] of Object.entries(obj)) {
    if (!val || typeof val !== "object") continue;
    const v = val as Record<string, unknown>;
    const latestSeq = Number(v.latestSeq || 0);
    if (rid !== collabRoomId && Array.isArray(v.swarmSignals)) cacheSwarmRoomSignal(rid, v.swarmSignals);
    next[rid] = {
      latestSeq,
      running: Boolean(v.running),
      pending: Boolean(v.pending),
      pendingApproval: Boolean(v.pendingApproval),
      pendingIdeWake: Boolean(v.pendingIdeWake),
      runningAgents: Array.isArray(v.runningAgents) ? (v.runningAgents as string[]) : [],
      activeStartedAtMs: typeof v.activeStartedAtMs === "number" && v.activeStartedAtMs > 0 ? v.activeStartedAtMs : null,
    };
    if (!seenSeqsInitialized || seenRoomSeqs[rid] === undefined) {
      seenRoomSeqs[rid] = latestSeq;
    }
  }
  seenSeqsInitialized = true;
  roomStatuses = next;
  markVisibleRoomsSeen();
}

function extractIdeStepIndex(key: string, meta: string): number {
  const km = /^ide:[^:]+:(\d+)$/.exec(key);
  if (km) return Number(km[1]);
  const mm = /^IDE #(\d+)$/.exec(meta);
  if (mm) return Number(mm[1]);
  return -1;
}

function parseIdeMessages(raw: unknown): FeedItem[] {
  if (!Array.isArray(raw)) return [];
  const out: FeedItem[] = [];
  const outSteps: number[] = [];
  for (const item of raw as Array<Record<string, unknown>>) {
    const key = String(item.key || `ide:${out.length}`);
    const meta = String(item.meta || "");
    const stepIdx = extractIdeStepIndex(key, meta);
    // Antigravity IDE transcript.jsonl is append-only: undoing/rewinding a message
    // appends a lower or equal step_index without deleting old lines above.
    // Rewind superseded branch entries (>= stepIdx) so the newest branch always wins.
    if (stepIdx >= 0) {
      let write = 0;
      for (let i = 0; i < out.length; i++) {
        if (outSteps[i] < 0 || outSteps[i] < stepIdx) {
          out[write] = out[i];
          outSteps[write] = outSteps[i];
          write++;
        }
      }
      out.length = write;
      outSteps.length = write;
    } else {
      const dupIdx = out.findIndex((existing) => existing.key === key);
      if (dupIdx !== -1) {
        out.splice(dupIdx, 1);
        outSteps.splice(dupIdx, 1);
      }
    }
    const kindRaw = String(item.kind || "assistant");
    const kind: FeedItem["kind"] = kindRaw === "user" ? "user" : "assistant";
    const sender = normalizeSender(item.sender, kind);
    const senderName = String(item.senderName || (kind === "user" ? "我 (IDE)" : "Antigravity"));
    const turnUsage = parseTurnUsage(item.turnUsage);
    const rawTs = normalizeTsMs(item.tsMs);
    // IDE transcript.jsonl stores second-precision ISO timestamps (.000); bump assistant replies
    // to .999 so post-dispatch replies sort cleanly after same-second hub dispatch messages.
    const adjTs = kind === "assistant" && rawTs > 0 && rawTs % 1000 === 0 ? rawTs + 999 : rawTs;
    out.push({
      key,
      kind,
      sender,
      senderName,
      title: String(item.title || senderName),
      meta,
      ...readFeedItemIds(item),
      tsMs: adjTs,
      text: String(item.text || ""),
      running: false,
      turnUsage,
    });
    outSteps.push(stepIdx);
  }
  return out;
}

async function copyTextToClipboard(text: string): Promise<boolean> {
  if (!text) return false;
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Sandboxed webview iframes often block navigator.clipboard via Permissions-Policy.
  }
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "-9999px";
    ta.style.left = "-9999px";
    ta.style.opacity = "0";
    const mountTarget =
      !els.settingsModal.classList.contains("hidden")
        ? els.settingsModal
        : !els.fileViewerModal.classList.contains("hidden")
          ? els.fileViewerModal
          : document.body;
    mountTarget.appendChild(ta);
    ta.focus();
    ta.select();
    ta.setSelectionRange(0, text.length);
    const ok = document.execCommand("copy");
    mountTarget.removeChild(ta);
    return Boolean(ok);
  } catch {
    return false;
  }
}

function getVerifiedOwnerIdeConvId(): string {
  return (hostContextIdeConvId ?? (verifiedOwnerIdeConvId || hostIdeConvId)).trim();
}

function getIdeConvTitle(cid: string): string {
  const clean = (cid || "").trim();
  if (!clean) return "";
  if (clean === verifiedOwnerIdeConvId && verifiedOwnerIdeTitle) {
    return verifiedOwnerIdeTitle;
  }
  const found = ideConversations.find((c) => c.conversationId === clean);
  return found?.title || `IDE ${clean.slice(0, 8)}`;
}

async function verifyOwnerIdeConvAfterDelivery(
  sentText: string,
  sinceMs: number,
  expectedTargetCid = "",
  wakeId = ""
): Promise<void> {
  const text = sentText.trim();
  if (!text) return;
  const contextId = hostContextIdeConvId;
  const context = hostContextGeneration;
  try {
    const det = await callTool("collab_set_pipeline", {
      action: "detect_ide_delivery",
      roomId: collabRoomId,
      sentText: text,
      sinceMs,
      targetIdeConversationId: expectedTargetCid,
      ...(wakeId ? { wakeId } : {}),
    });
    if (context !== hostContextGeneration || det.matched !== true || typeof det.conversationId !== "string") return;
    const actualCid = det.conversationId.trim();
    if (!actualCid || (expectedTargetCid && actualCid !== expectedTargetCid) || (contextId && actualCid !== contextId)) return;
    verifiedOwnerIdeConvId = actualCid;
    verifiedOwnerIdeTitle = String(det.title || "").trim() || getIdeConvTitle(actualCid);
    renderApprovals();
  } catch {
    // The next attempt still requires a known host conversation.
  }
}

async function sendPromptToIdeHost(prompt: string, roomId: string, boundCid: string): Promise<void> {
  if (!hostCanSendMessage) throw new Error("当前宿主未开放直发消息能力，请在左侧 IDE 输入或切至「内置 agy CLI」");
  const ownerCid = getVerifiedOwnerIdeConvId();
  if (roomId !== collabRoomId || (ownerCid && boundCid && ownerCid !== boundCid)) {
    throw new Error("防串台拦截，请先切到原频道及其绑定的 IDE 对话");
  }
  const sentAtMs = Date.now();
  const result = await app.sendMessage({ role: "user", content: [{ type: "text", text: prompt }] });
  if (result.isError) throw new Error("IDE 宿主拒绝了消息");
  if (!verifiedOwnerIdeConvId && collabRoomId === roomId) {
    void verifyOwnerIdeConvAfterDelivery(prompt, sentAtMs, boundCid);
  }
}

function isSafeToAutoDeliverIdeWake(w: PendingIdeWake): boolean {
  const targetCid = (w.targetIdeConversationId || "").trim();
  return hostCanSendMessage && Boolean(targetCid) && getVerifiedOwnerIdeConvId() === targetCid;
}

async function deliverIdeWakeViaHost(w: PendingIdeWake, manualConfirm = false): Promise<void> {
  if (!w.id || deliveredIdeWakeIds.has(w.id) || claimingIdeWakeIds.has(w.id)) return;
  if (!hostCanSendMessage) return;
  const targetCid = (w.targetIdeConversationId || "").trim();
  const ownerCid = getVerifiedOwnerIdeConvId();
  if (!manualConfirm) {
    if (!isSafeToAutoDeliverIdeWake(w)) return;
    if (w.prompt.split("\n", 1)[0].trim() !== `[hub-wake:${w.id}]`) return;
  } else if (ownerCid && targetCid && ownerCid !== targetCid) {
    showTransientHint("当前侧栏归属的 IDE 对话与目标不一致，已拦截发送", 3500);
    return;
  }
  const hostContext = hostContextGeneration;
  const wakeArgs = { action: "ack_ide_wake", roomId: w.roomId, wakeId: w.id,
    targetIdeConversationId: w.targetIdeConversationId };
  claimingIdeWakeIds.add(w.id);
  let claimToken = "";
  let sent = false;
  try {
    const result = await callTool("collab_set_pipeline", { ...wakeArgs, wakeStatus: "claimed" });
    const ack = result.ack as Record<string, unknown> | undefined;
    if (ack?.claimed !== true || typeof ack.claimToken !== "string" || !ack.claimToken) {
      if (manualConfirm) showTransientHint("该唤醒已被处理或状态已更新", 2600);
      return;
    }
    claimToken = ack.claimToken;
    if (hostContext !== hostContextGeneration) return;
    if (!manualConfirm && !isSafeToAutoDeliverIdeWake(w)) return;

    const sentAtMs = Date.now();
    const delivery = await app.sendMessage({
      role: "user",
      content: [{ type: "text", text: w.prompt }],
    });
    if (delivery.isError) throw new Error("IDE 宿主拒绝了投递");
    sent = true;
    rememberDeliveredWakeId(w.id);
    pendingIdeWakes = pendingIdeWakes.filter((item) => item.id !== w.id);
    if (hostContext === hostContextGeneration) {
      showTransientHint("✓ 已向左侧 IDE 对话发送唤醒", 2800);
      if (!verifiedOwnerIdeConvId) {
        void verifyOwnerIdeConvAfterDelivery(w.prompt, sentAtMs, w.targetIdeConversationId, w.id);
      }
    }
  } catch (err) {
    if (hostContext === hostContextGeneration) showTransientHint(`IDE 唤醒注入失败: ${String(err)}`, 4500);
  } finally {
    if (claimToken) {
      try {
        await callTool("collab_set_pipeline", {
          ...wakeArgs, wakeStatus: sent ? "dispatched" : "failed", wakeClaimToken: claimToken,
        });
      } catch {
        // The claim expires; the next poll reconciles the unique transcript marker before retrying.
      }
    }
    claimingIdeWakeIds.delete(w.id);
    renderApprovals();
    renderTabBar();
  }
}

function processPendingIdeWakes(): void {
  for (const wake of pendingIdeWakes) {
    if (isSafeToAutoDeliverIdeWake(wake)) void deliverIdeWakeViaHost(wake);
  }
}

// External IDE / CLI transcripts are independent of the local hub's message cursor.
function noteRewind(roomId: string, room: Record<string, unknown>): boolean {
  const cutoff = Number(room.rewindAtMs);
  if (!Number.isFinite(cutoff) || cutoff <= (rewoundRooms.get(roomId) || 0)) return false;
  rewoundRooms.set(roomId, cutoff);
  return true;
}

// Clients before merge receipts only persisted the worker status. Render the verified Git
// result as a local notice, without advancing the SQLite message cursor or rewriting chat.
function displayPriorMerge(bundle: Record<string, unknown>, roomId: string, items: FeedItem[], index: Map<string,number>) {
  const prior = bundle.priorMerge as Record<string, unknown> | undefined;
  if (!prior || bundle.roomId !== roomId || prior.roomId !== roomId || prior.phase !== "merged") return;
  const head = String(prior.targetHead || ""), branch = String(prior.targetBranch || "");
  const count = Number(prior.mergedCommits), tsMs = Number(prior.tsMs);
  const names = Array.isArray(prior.names) ? prior.names.map(String) : [];
  if (!/^(?:[a-f0-9]{40}|[a-f0-9]{64})$/.test(head) || !branch || !names.length ||
      !Number.isSafeInteger(tsMs) || tsMs <= 0 || !Number.isSafeInteger(count) || count < 1) return;
  const key = "local-merge:" + roomId + ":" + head;
  if (index.has(key) || items.some(item => item.meta === "swarm_merge:merged" &&
      item.text.startsWith(branch + " · " + head.slice(0,8)))) return;
  upsertItemInStore(items,index,{key,kind:"relay_notice",sender:"desktop",senderName:"协同台",
    title:"本地合入完成 · " + names.length + " 席 · " + count + " 笔提交",meta:"swarm_merge:merged",tsMs},
    branch + " · " + head.slice(0,8) + "\n" + names.join(" → "),true);
}

function applyCollabRoomState(
  data: Record<string, unknown>,
  reset = false,
  allowViewSwitch = false
): void {
  if (Array.isArray(data.rooms)) {
    rooms = data.rooms as RoomSummary[];
  }
  if (Array.isArray(data.agSessions)) {
    agSessions = data.agSessions as AgSessionSummary[];
  }
  if (Array.isArray(data.ideConversations)) {
    ideConversations = data.ideConversations as IdeConversationSummary[];
  }
  if (typeof data.hostIdeConvId === "string") hostIdeConvId = data.hostIdeConvId;
  if (Array.isArray(data.ideMessages)) {
    ideItems = parseIdeMessages(data.ideMessages);
  } else if (reset) {
    ideItems = [];
  }
  if (data.uiPrefs) {
    applyUiPrefs(data.uiPrefs);
  }
  if (Array.isArray(data.pendingIdeWakes)) {
    pendingIdeWakes = data.pendingIdeWakes as PendingIdeWake[];
  }
  const prevMode = mode;
  const room = (data.room && typeof data.room === "object" ? data.room : {}) as Record<string, unknown>;
  applyRoomFields(room, allowViewSwitch || !settingsHydrated);
  const rewound = noteRewind(collabRoomId, room);
  if (rewound) {
    reset = true;
    if (!collabCodexThreadId && mode !== "rollout") {
      explicitThreadArg = false;
      setSelectedThread("");
    }
    pendingApprovals = [];
    collabLiveCodexItems = [];
    collabLiveCodexIndex.clear();
    bridgeItems = collabCodexThreadId ? bridgeItems.filter(it => it.tsMs > Number(room.rewindAtMs)) : [];
    bridgeItemIndex = new Map(bridgeItems.map((it, index) => [it.key, index]));
    lastRenderedCount = 0;
  }
  settingsHydrated = true;
  if (mode !== prevMode) {
    updateModeChrome();
  }
  if (data.roomStatuses) {
    applyRoomStatuses(data.roomStatuses);
  }

  if (data.health) {
    applyHealthBundle(data.health);
  } else if (typeof data.claudeStandingBy === "boolean") {
    claudeHealth.standingBy = data.claudeStandingBy;
  }

  if (data.codexTurnModels && typeof data.codexTurnModels === "object") {
    const rawModels = data.codexTurnModels as Record<string, Record<string, unknown>>;
    for (const [k, v] of Object.entries(rawModels)) {
      if (!v || typeof v !== "object") continue;
      const m = typeof v.model === "string" ? v.model : "";
      const e = typeof v.effort === "string" ? v.effort : "";
      if (m || e) codexTurnModels[k] = { model: m || undefined, effort: e || undefined };
    }
  }

  if (data.taskTokenMap && typeof data.taskTokenMap === "object") {
    const rawMap = data.taskTokenMap as Record<string, unknown>;
    const nextMap: Record<string, TurnUsage> = {};
    for (const [k, v] of Object.entries(rawMap)) {
      const parsed = parseTurnUsage(v);
      if (parsed) nextMap[k] = parsed;
    }
    if (typeof data.taskTokenRevision === "string") tokenRevisions.set(nextMap, data.taskTokenRevision);
    taskTokenMap = nextMap;
  }

  if (data.threadPermissions) {
    applyThreadPermissions(data.threadPermissions);
  }

  if (data.telemetry) {
    applyTelemetryData(data.telemetry);
  }

  const tasks = Array.isArray(data.tasks) ? (data.tasks as Array<Record<string, unknown>>) : [];
  hasActiveClaudeTask = false;
  hasPendingClaudeTask = false;
  activeClaudeTaskKind = "";
  let activeClaudeStart: number | null = null;
  for (const t of tasks) {
    const tid = String(t.id || "");
    const hs = String(t.handoffStatus || "");
    if (tid && wasDispatched(hs)) {
      dispatchedTaskIds.add(tid);
    }
    if (t.target === "claude" && t.status === "in_progress") {
      hasActiveClaudeTask = true;
      activeClaudeTaskKind = String(t.kind || "");
      const cAt = Number(t.updatedAtMs || t.createdAtMs || 0);
      if (cAt > 0 && (activeClaudeStart === null || cAt < activeClaudeStart)) {
        activeClaudeStart = cAt;
      }
    } else if (t.target === "claude" && t.status === "pending") {
      hasPendingClaudeTask = true;
      if (!activeClaudeTaskKind) activeClaudeTaskKind = String(t.kind || "");
    }
  }
  claudeTaskStartedAtMs = hasActiveClaudeTask ? (activeClaudeStart ?? claudeTaskStartedAtMs ?? Date.now()) : null;

  if (reset) {
    collabItems = [];
    collabItemIndex.clear();
    collabLastSeq = 0;
  }

  const msgs = Array.isArray(data.messages) ? (data.messages as Array<Record<string, unknown>>) : [];
  for (const m of msgs) {
    const seq = Number(m.seq || 0);
    if (seq > collabLastSeq) collabLastSeq = seq;
    const kindRaw = String(m.kind || "assistant");
    const kind: FeedItem["kind"] =
      kindRaw === "user" ||
      kindRaw === "reasoning" ||
      kindRaw === "tool" ||
      kindRaw === "approval_gate" ||
      kindRaw === "relay_notice" ||
      kindRaw === "error"
        ? kindRaw
        : "assistant";
    const sender = normalizeSender(m.sender, kind);
    const senderName =
      sender === "codex"
        ? "Codex"
        : String(m.senderName || (sender === "claude" ? "Claude" : sender === "dot" ? "Dot" : sender));
    upsertItemInStore(
      collabItems,
      collabItemIndex,
      {
        key: `hub:${seq}`,
        seq,
        kind,
        sender,
        senderName,
        title: String(m.title || senderName),
        meta: String(m.meta || ""),
        ...readFeedItemIds(m),
        tsMs: normalizeTsMs(m.tsMs),
        running: false,
      },
      String(m.text || ""),
      true
    );
  }

  const evBundle = (collabCodexThreadId && data.codexEvents && typeof data.codexEvents === "object"
    ? data.codexEvents
    : {}) as Record<string, unknown>;
  if (typeof evBundle.nextCursor === "number") {
    collabCodexCursor = evBundle.nextCursor;
  }
  const activeCodexTurn = typeof evBundle.activeTurnId === "string" ? evBundle.activeTurnId : null;
  const serverStartedMs =
    (typeof evBundle.activeTurnStartedAtMs === "number" && evBundle.activeTurnStartedAtMs > 0
      ? evBundle.activeTurnStartedAtMs
      : 0) ||
    (activeCodexTurn && telemetryData?.liveTurn?.turnId === activeCodexTurn && telemetryData.liveTurn.startedAtMs
      ? telemetryData.liveTurn.startedAtMs
      : 0);
  if (activeCodexTurn) {
    activeTurnId = activeCodexTurn;
    if (serverStartedMs > 0) {
      turnStartedAtMs = serverStartedMs;
    } else if (!turnStartedAtMs) {
      turnStartedAtMs = Date.now();
    }
  } else if (mode === "collab" || mode === "bridge") {
    activeTurnId = null;
    turnStartedAtMs = null;
  }

  if (reset || !activeCodexTurn) {
    clearCollabLiveItems();
  }

  const evs = Array.isArray(evBundle.events) ? (evBundle.events as Array<Record<string, unknown>>) : [];
  let sawCollabTurnCompleted = false;
  for (const ev of evs) {
    const method = String(ev.method || "");
    const turnId = String(ev.turnId || "");
    const params = (ev.params && typeof ev.params === "object" ? ev.params : {}) as Record<string, unknown>;
    const itemId = String(params.itemId || ev.seq || "");
    const evTsMs = typeof ev.ts === "number" ? Math.round(ev.ts * 1000) : Date.now();

    if (method === "turn/completed") {
      clearCollabLiveItems();
      sawCollabTurnCompleted = true;
    } else if (method === "item/completed" && params.item && typeof params.item === "object") {
      const doneId = String((params.item as Record<string, unknown>).id || itemId);
      if (doneId) removeCollabLiveItem(turnId, doneId);
    } else if (method === "item/agentMessage/delta") {
      upsertItemInStore(
        collabLiveCodexItems,
        collabLiveCodexIndex,
        { key: `clive:msg:${turnId}:${itemId}`, kind: "assistant", sender: "codex", senderName: "Codex", title: "Codex", meta: "streaming", tsMs: evTsMs, running: true },
        String(params.delta || ""),
        false
      );
    } else if (method === "item/commandExecution/outputDelta") {
      upsertItemInStore(
        collabLiveCodexItems,
        collabLiveCodexIndex,
        { key: `clive:cmd:${turnId}:${itemId}`, kind: "tool", sender: "codex", senderName: "Codex", title: "命令输出 (实时)", meta: "running", tsMs: evTsMs, running: true },
        String(params.delta || ""),
        false
      );
    } else if (method === "item/reasoning/summaryTextDelta") {
      upsertItemInStore(
        collabLiveCodexItems,
        collabLiveCodexIndex,
        { key: `clive:rsn:${turnId}:${itemId}`, kind: "reasoning", sender: "codex", senderName: "Codex", title: "Codex 思考中", meta: "running", tsMs: evTsMs, running: true },
        String(params.delta || ""),
        false
      );
    }
  }

  const agEv = (data.agEvents && typeof data.agEvents === "object"
    ? data.agEvents
    : null) as Record<string, unknown> | null;
  agLiveTaskId = agEv?.running && typeof agEv.activeTaskId === "string" ? agEv.activeTaskId : "";
  agLiveTurnUsage = agLiveTaskId ? parseTurnUsage(agEv?.liveTurnUsage) || null : null;
  if (agEv && agEv.running && Array.isArray(agEv.liveItems)) {
    const parsedLive: FeedItem[] = [];
    for (const raw of agEv.liveItems as Array<Record<string, unknown>>) {
      const kRaw = String(raw.kind || "assistant");
      const k: FeedItem["kind"] =
        kRaw === "tool" || kRaw === "reasoning" || kRaw === "error" ? kRaw : "assistant";
      parsedLive.push({
        key: String(raw.key || `aglive:${parsedLive.length}`),
        kind: k,
        sender: "antigravity",
        senderName: "Antigravity",
        title: String(raw.title || "Antigravity"),
        meta: String(raw.meta || "streaming"),
        ...readFeedItemIds(raw),
        tsMs: normalizeTsMs(raw.tsMs),
        text: String(raw.text || ""),
        running: raw.running !== false,
      });
    }
    collabLiveAgItems = parsedLive;
  } else {
    collabLiveAgItems = [];
  }

  const claudeEv = (data.claudeEvents && typeof data.claudeEvents === "object"
    ? data.claudeEvents
    : null) as Record<string, unknown> | null;
  if (claudeEv && claudeEv.running && Array.isArray(claudeEv.liveItems)) {
    claudeLiveRunning = true;
    claudeLiveTaskId = typeof claudeEv.activeTaskId === "string" ? claudeEv.activeTaskId : "";
    claudeLiveStartedAtMs =
      typeof claudeEv.activeStartedAtMs === "number" && claudeEv.activeStartedAtMs > 0
        ? claudeEv.activeStartedAtMs
        : claudeHealth.activeStartedAtMs || 0;
    claudeLiveTurnUsage = parseTurnUsage(claudeEv.liveTurnUsage) || null;
    const parsedClaudeLive: FeedItem[] = [];
    for (const raw of claudeEv.liveItems as Array<Record<string, unknown>>) {
      const kRaw = String(raw.kind || "assistant");
      const k: FeedItem["kind"] =
        kRaw === "tool" || kRaw === "reasoning" || kRaw === "error" ? kRaw : "assistant";
      parsedClaudeLive.push({
        key: String(raw.key || `claudelive:${parsedClaudeLive.length}`),
        kind: k,
        sender: "claude",
        senderName: "Claude",
        title: String(raw.title || "Claude"),
        meta: String(raw.meta || "streaming"),
        ...readFeedItemIds(raw),
        tsMs: normalizeTsMs(raw.tsMs),
        text: String(raw.text || ""),
        running: raw.running !== false,
      });
    }
    collabLiveClaudeItems = parsedClaudeLive;
  } else {
    claudeLiveRunning = false;
    claudeLiveTaskId = "";
    claudeLiveStartedAtMs = 0;
    claudeLiveTurnUsage = null;
    collabLiveClaudeItems = [];
  }

  const codexCliEv = (data.codexCliEvents && typeof data.codexCliEvents === "object"
    ? data.codexCliEvents
    : null) as Record<string, unknown> | null;
  if (codexCliEv && codexCliEv.running) {
    codexCliRunning = true;
    codexCliStartedAtMs =
      typeof codexCliEv.activeStartedAtMs === "number" && codexCliEv.activeStartedAtMs > 0
        ? codexCliEv.activeStartedAtMs
        : codexCliStartedAtMs || 0;
    if (Array.isArray(codexCliEv.liveItems) && codexCliEv.liveItems.length > 0) {
      for (const raw of codexCliEv.liveItems as Array<Record<string, unknown>>) {
        const kRaw = String(raw.kind || "assistant");
        const k: FeedItem["kind"] =
          kRaw === "tool" || kRaw === "reasoning" || kRaw === "error" ? kRaw : "assistant";
        upsertItemInStore(
          collabLiveCodexItems,
          collabLiveCodexIndex,
          {
            key: String(raw.key || `cxcli:${collabLiveCodexItems.length}`),
            kind: k,
            sender: "codex",
            senderName: "Codex (CLI)",
            title: String(raw.title || "Codex (CLI)"),
            meta: String(raw.meta || "streaming"),
            ...readFeedItemIds(raw),
            tsMs: normalizeTsMs(raw.tsMs),
            running: raw.running !== false,
          },
          String(raw.text || ""),
          true
        );
      }
    }
  } else {
    codexCliRunning = false;
    codexCliStartedAtMs = 0;
  }

  const dotEv = (data.dotEvents && typeof data.dotEvents === "object"
    ? data.dotEvents
    : null) as Record<string, unknown> | null;
  if (dotEv && dotEv.running && Array.isArray(dotEv.liveItems)) {
    dotLiveRunning = true;
    dotLiveStartedAtMs =
      typeof dotEv.activeStartedAtMs === "number" && dotEv.activeStartedAtMs > 0
        ? dotEv.activeStartedAtMs
        : dotHealth.activeStartedAtMs || dotLiveStartedAtMs || Date.now();
    const parsedDotLive: FeedItem[] = [];
    for (const raw of dotEv.liveItems as Array<Record<string, unknown>>) {
      const kRaw = String(raw.kind || "reasoning");
      const k: FeedItem["kind"] =
        kRaw === "tool" || kRaw === "reasoning" || kRaw === "error" ? kRaw : "assistant";
      const rawSteps = Array.isArray(raw.steps)
        ? (raw.steps as Array<Record<string, unknown>>)
            .map((st) => ({
              seq: Number(st.seq || 0),
              tsMs: normalizeTsMs(st.tsMs),
              text: String(st.text || "").trim(),
            }))
            .filter((st) => Boolean(st.text))
        : [];
      parsedDotLive.push({
        key: String(raw.id || raw.key || `dotlive:${parsedDotLive.length}`),
        kind: k,
        sender: "dot",
        senderName: "Dot",
        title: String(raw.title || "Dot 处理中"),
        meta: String(raw.meta || "dot"),
        ...readFeedItemIds(raw),
        tsMs: normalizeTsMs(raw.tsMs),
        text: String(raw.text || ""),
        running: raw.running !== false,
        dotSteps: rawSteps.length ? rawSteps : undefined,
        radarCwd: typeof raw.radarCwd === "string" ? raw.radarCwd : (typeof dotEv.radarCwd === "string" ? dotEv.radarCwd : ""),
        radar: Array.isArray(raw.radar)
          ? (raw.radar as FeedItem["radar"])
          : Array.isArray(dotEv.radar)
            ? (dotEv.radar as FeedItem["radar"])
            : [],
      });
    }
    collabLiveDotItems = parsedDotLive;
  } else {
    dotLiveRunning = false;
    dotLiveStartedAtMs = 0;
    collabLiveDotItems = [];
  }

  const gemEv = (data.geminiEvents && typeof data.geminiEvents === "object"
    ? data.geminiEvents
    : null) as Record<string, unknown> | null;
  if (gemEv && gemEv.running && Array.isArray(gemEv.liveItems)) {
    geminiLiveRunning = true;
    geminiLiveStartedAtMs =
      typeof gemEv.activeStartedAtMs === "number" && gemEv.activeStartedAtMs > 0
        ? gemEv.activeStartedAtMs
        : geminiHealth.activeStartedAtMs || geminiLiveStartedAtMs || Date.now();
    const parsedGemLive: FeedItem[] = [];
    for (const raw of gemEv.liveItems as Array<Record<string, unknown>>) {
      parsedGemLive.push({
        key: String(raw.id || raw.key || `gemlive:${parsedGemLive.length}`),
        kind: "reasoning",
        sender: "gemini",
        senderName: "Gemini",
        title: String(raw.title || "Gemini · 网页端生成中"),
        meta: String(raw.meta || "gemini"),
        ...readFeedItemIds(raw),
        tsMs: normalizeTsMs(raw.tsMs),
        text: String(raw.text || ""),
        running: raw.running !== false,
      });
    }
    collabLiveGeminiItems = parsedGemLive;
  } else {
    geminiLiveRunning = false;
    geminiLiveStartedAtMs = 0;
    collabLiveGeminiItems = [];
  }

  pendingRemoteApprovals = Array.isArray(data.remoteApprovals)
    ? (data.remoteApprovals as RemoteApprovalItem[])
    : [];

  if (data.swarmStream && !rewound) swarmUi?.applyStream(data.swarmStream);
  if (data.swarm && typeof data.swarm === "object") {
    swarmUi?.applyState(data.swarm, rewound);
    const swObj = data.swarm as Record<string, unknown>;
    displayPriorMerge(swObj,collabRoomId,collabItems,collabItemIndex);
    if (swObj.roomId === collabRoomId) cacheSwarmRoomSignal(collabRoomId, swObj.members);
    if (swObj.roomId === collabRoomId && swObj.blueprint && typeof swObj.blueprint === "object") {
      applySwarmBlueprintBundle(swObj.blueprint as SwarmBlueprintBundle);
    }
  }

  pendingApprovals = Array.isArray(evBundle.pendingApprovalRequests)
    ? (evBundle.pendingApprovalRequests as PendingApproval[]).filter(
        (request) => request.roomId === collabRoomId && request.threadId === collabCodexThreadId
      )
    : [];
  processPendingIdeWakes();
  renderApprovals();
  updateModeChrome(true);
  if (sawCollabTurnCompleted && (collabCodexThreadId || selectedThreadId)) {
    void loadThreadHistory(collabCodexThreadId || selectedThreadId);
  }
}

function renderApprovals(): void {
  const manualIdeWakes = pendingIdeWakes.filter(
    (w) =>
      w.id &&
      w.roomId === collabRoomId &&
      !deliveredIdeWakeIds.has(w.id) &&
      !isSafeToAutoDeliverIdeWake(w)
  );
  if (!pendingApprovals.length && !manualIdeWakes.length && !pendingRemoteApprovals.length) {
    els.approvalsArea.classList.toggle("empty", true);
    if (els.approvalsArea.firstChild) els.approvalsArea.replaceChildren();
    updateTopBadges();
    return;
  }

  els.approvalsArea.classList.remove("empty");
  els.approvalsArea.innerHTML = "";
  updateTopBadges();

  for (const ra of pendingRemoteApprovals) {
    const card = document.createElement("div");
    card.className = "approval-card remote-approval-card";
    const title = document.createElement("div");
    title.className = "approval-title";
    title.textContent = `🛡 远程高风险操作审批 · ${ra.clientName} (${ra.toolName})`;
    const body = document.createElement("div");
    body.className = "approval-body";
    body.textContent = ra.summary || ra.toolName;
    const actions = document.createElement("div");
    actions.className = "approval-actions";
    const allowBtn = document.createElement("button");
    allowBtn.type = "button";
    allowBtn.className = "icon-btn primary compact-btn";
    allowBtn.textContent = "✓ 允许一次";
    const denyBtn = document.createElement("button");
    denyBtn.type = "button";
    denyBtn.className = "icon-btn compact-btn danger-outline";
    denyBtn.textContent = "✕ 拒绝";
    const resolveIt = async (allow: boolean) => {
      allowBtn.disabled = true;
      denyBtn.disabled = true;
      try {
        const res = await callTool("collab_set_pipeline", {
          action: "remote_mcp_resolve_approval",
          roomId: collabRoomId,
          approvalId: ra.approvalId,
          allow,
        });
        pendingRemoteApprovals = Array.isArray(res.remoteApprovals)
          ? (res.remoteApprovals as RemoteApprovalItem[])
          : pendingRemoteApprovals.filter((x) => x.approvalId !== ra.approvalId);
        renderApprovals();
        showTransientHint(allow ? "已放行该次远程操作" : "已拒绝该次远程操作", 2200);
      } catch (err) {
        showTransientHint(`审批提交失败：${String(err)}`, 3000);
        allowBtn.disabled = false;
        denyBtn.disabled = false;
      }
    };
    allowBtn.onclick = () => void resolveIt(true);
    denyBtn.onclick = () => void resolveIt(false);
    actions.append(allowBtn, denyBtn);
    card.append(title, body, actions);
    els.approvalsArea.appendChild(card);
  }

  for (const w of manualIdeWakes) {
    const card = document.createElement("div");
    card.className = "approval-card ide-wake-card";

    const targetCid = (w.targetIdeConversationId || "").trim();
    const boundConv = ideConversations.find((c) => c.conversationId === targetCid);
    const targetTitle = boundConv?.title || (targetCid ? `IDE ${targetCid.slice(0, 8)}` : w.roomName);
    const ownerCid = getVerifiedOwnerIdeConvId();
    const isOwnerMismatch = Boolean(ownerCid && targetCid && ownerCid !== targetCid);

    const title = document.createElement("div");
    title.className = "approval-title";
    title.textContent = isOwnerMismatch
      ? `🔒 跨对话唤醒已拦截 · [${w.roomName}]`
      : `⚡ 待唤醒 IDE 对话 · [${w.roomName}]`;
    card.appendChild(title);

    const sub = document.createElement("div");
    sub.className = "ide-wake-sub";
    sub.textContent = isOwnerMismatch
      ? `唤醒目标是「${targetTitle}」。请切到目标对话的侧栏接收。`
      : hostCanSendMessage
        ? `请确认左侧当前打开的是「${targetTitle}」，点击下方「一键发送」即可投递（成功一次后本窗口同对话将自动唤醒）。`
        : `当前侧栏不支持直发消息，请复制唤醒文本并在「${targetTitle}」中发送。`;
    card.appendChild(sub);

    const detail = document.createElement("pre");
    detail.className = "approval-detail";
    detail.textContent = w.prompt;
    card.appendChild(detail);

    const actions = document.createElement("div");
    actions.className = "approval-actions";

    if (hostCanSendMessage && !isOwnerMismatch) {
      const sendBtn = document.createElement("button");
      sendBtn.type = "button";
      sendBtn.className = "icon-btn primary";
      sendBtn.textContent = claimingIdeWakeIds.has(w.id) ? "发送中..." : "确认已切好，一键发送";
      sendBtn.disabled = claimingIdeWakeIds.has(w.id);
      sendBtn.onclick = async () => {
        sendBtn.disabled = true;
        sendBtn.textContent = "发送中...";
        await deliverIdeWakeViaHost(w, true);
      };
      actions.appendChild(sendBtn);
    }

    const copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "icon-btn";
    copyBtn.textContent = "复制唤醒文本";
    copyBtn.onclick = () => {
      void copyTextToClipboard(w.prompt).then((ok) => {
        if (ok) {
          copyBtn.textContent = "✓ 已复制";
          showTransientHint("✓ 已复制 IDE 唤醒文本", 2000);
          window.setTimeout(() => {
            if (copyBtn.isConnected) copyBtn.textContent = "复制唤醒文本";
          }, 1500);
        } else {
          showTransientHint("剪贴板受限，请直接选中上方文本框按 Ctrl+C 复制", 3500);
        }
      });
    };
    actions.appendChild(copyBtn);

    const dismissBtn = document.createElement("button");
    dismissBtn.type = "button";
    dismissBtn.className = "icon-btn";
    dismissBtn.textContent = "忽略";
    dismissBtn.onclick = async () => {
      dismissBtn.disabled = true;
      try {
        const res = await callTool("collab_set_pipeline", {
          action: "ack_ide_wake",
          roomId: w.roomId,
          wakeId: w.id,
          targetIdeConversationId: w.targetIdeConversationId || "",
          wakeStatus: "cancelled",
        });
        const ack = res.ack as Record<string, unknown> | undefined;
        if (ack?.changed !== true) throw new Error("唤醒已由其他面板领取或状态已改变");
        pendingIdeWakes = pendingIdeWakes.filter((item) => item.id !== w.id);
        if (res.roomStatuses) applyRoomStatuses(res.roomStatuses);
        renderApprovals();
        renderTabBar();
      } catch (err) {
        dismissBtn.disabled = false;
        showTransientHint(`忽略失败: ${String(err)}`, 3500);
      }
    };
    actions.appendChild(dismissBtn);

    card.appendChild(actions);
    els.approvalsArea.appendChild(card);
  }

  for (const req of pendingApprovals) {
    const card = document.createElement("div");
    card.className = "approval-card";
    const swarmApproval = req.method === "mcpServer/elicitation/request" && req.params?.serverName === "hub_swarm";

    const title = document.createElement("div");
    title.className = "approval-title";
    title.textContent = swarmApproval ? "确认本次蜂群工具调用" : `需要确认: ${req.method}`;
    title.title = title.textContent;
    card.appendChild(title);

    const detail = document.createElement("pre");
    detail.className = "approval-detail";
    detail.textContent = JSON.stringify(req.params ?? {}, null, 2);
    card.appendChild(detail);

    const actions = document.createElement("div");
    actions.className = "approval-actions";

    const makeActionBtn = (label: string, cls: string, decision: string) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `icon-btn ${cls}`;
      btn.textContent = label;
      btn.onclick = async () => {
        btn.disabled = true;
        try {
          await callTool("codex_respond_approval", {
            requestId: req.requestId, connGen: req.connGen, decision,
            ...(req.roomId ? { roomId: req.roomId } : {}),
            ...(req.threadId ? { threadId: req.threadId } : {}),
          });
          pendingApprovals = pendingApprovals.filter((p) => p.requestId !== req.requestId || p.connGen !== req.connGen);
          renderApprovals();
          await pollOnce();
        } catch (err) {
          showTransientHint(`审批失败: ${String(err)}`, 4000);
          btn.disabled = false;
        }
      };
      return btn;
    };

    if (swarmApproval) {
      actions.appendChild(makeActionBtn("允许本次", "success", "accept"));
      actions.appendChild(makeActionBtn("拒绝", "danger", "decline"));
      actions.appendChild(makeActionBtn("取消", "", "cancel"));
    } else if (req.method === "item/tool/requestUserInput") {
      const note = document.createElement("span");
      note.style.fontSize = "11.5px";
      note.textContent = "该请求需要回答问题，请在对话中告知 AI 处理。";
      actions.appendChild(note);
    } else {
      actions.appendChild(makeActionBtn("允许本次", "success", "accept"));
      actions.appendChild(makeActionBtn("本会话允许", "", "acceptForSession"));
      actions.appendChild(makeActionBtn("拒绝", "danger", "decline"));
    }

    card.appendChild(actions);
    els.approvalsArea.appendChild(card);
  }
}

function shouldInsertDivider(prevTs: number | undefined, currTs: number | undefined): boolean {
  if (!currTs || !Number.isFinite(currTs)) return false;
  if (!prevTs || !Number.isFinite(prevTs)) return true;
  if (currTs - prevTs >= 5 * 60 * 1000) return true;
  const a = getClockParts(prevTs);
  const b = getClockParts(currTs);
  if (!a || !b) return false;
  return a.y !== b.y || a.mo !== b.mo || a.da !== b.da;
}

function normalizeUserMsgForMatch(text: string): string {
  let clean = text || "";
  if (clean.startsWith("[多端协同台上下文 · 频道")) {
    const marker = "\n[用户指令]\n";
    const idx = clean.indexOf(marker);
    if (idx !== -1) clean = clean.slice(idx + marker.length);
  }
  return clean
    .replace(/^@(?:claude|codex|antigravity|ag)(?![a-zA-Z_])[:：\s]*/i, "")
    .replace(/!\[[^\]]*\]\([^)]+\)/g, "")
    .replace(/\[附带本地图片[^\]]*\][\s\S]*$/m, "")
    .replace(/\s+/g, " ")
    .trim();
}

function addOptimisticUserBubble(roomId: string, item: FeedItem): void {
  const rid = roomId || "default";
  const arr = optimisticUsersByRoom.get(rid) || [];
  arr.push(item);
  optimisticUsersByRoom.set(rid, arr);
}

function removeOptimisticUserBubble(roomId: string, key: string): void {
  const rid = roomId || "default";
  const arr = optimisticUsersByRoom.get(rid);
  if (!arr) return;
  const next = arr.filter((x) => x.key !== key);
  if (next.length) optimisticUsersByRoom.set(rid, next);
  else optimisticUsersByRoom.delete(rid);
}

function updateOptimisticUserBubble(
  roomId: string,
  key: string,
  patch: Partial<FeedItem>
): void {
  const rid = roomId || "default";
  const arr = optimisticUsersByRoom.get(rid);
  if (!arr) return;
  const found = arr.find((x) => x.key === key);
  if (found) Object.assign(found, patch);
}

interface DotParsedStep {
  tsMs: number;
  rawEntry: string;
}

function parseDotProgressSteps(item: FeedItem): DotParsedStep[] {
  if (Array.isArray(item.dotSteps) && item.dotSteps.length > 0) {
    return item.dotSteps
      .filter((s) => Boolean(s.text && s.text.trim()))
      .map((s) => {
        const ts = normalizeTsMs(s.tsMs || item.tsMs);
        const clock = formatTimeClock(ts);
        return { tsMs: ts, rawEntry: `[${clock}] ${s.text.trim()}` };
      })
      .sort((a, b) => a.tsMs - b.tsMs);
  }
  const chunks = (item.text || "")
    .split(/\n{2,}/)
    .map((s) => s.trim())
    .filter(Boolean);
  if (!chunks.length) return [];
  const parsed: Array<{ h: number; m: number; s: number; rawEntry: string } | null> = chunks.map((ch) => {
    const m = ch.match(/^\[(\d{2}):(\d{2}):(\d{2})\]\s*[\s\S]*$/);
    if (!m) return null;
    return { h: Number(m[1]), m: Number(m[2]), s: Number(m[3]), rawEntry: ch };
  });
  if (parsed.some((p) => p === null)) return [];
  let anchorMs = item.tsMs || Date.now();
  const resolved: DotParsedStep[] = new Array(parsed.length);
  for (let i = parsed.length - 1; i >= 0; i--) {
    const p = parsed[i]!;
    const d = new Date(anchorMs);
    d.setHours(p.h, p.m, p.s, 0);
    let cand = d.getTime();
    if (cand > anchorMs + 60_000) {
      cand -= 24 * 3600 * 1000;
    }
    resolved[i] = { tsMs: cand, rawEntry: p.rawEntry };
    anchorMs = cand;
  }
  return resolved;
}

function segmentDotProgressItem(
  item: FeedItem,
  convBreaks: Array<{ tsMs: number; sender: SenderKind }>,
  maxConvTs: number
): Array<{ item: FeedItem; sortTs: number }> {
  const steps = parseDotProgressSteps(item);
  if (!steps.length) {
    const sortTs = item.running ? Math.max(item.tsMs, maxConvTs + 1) : item.tsMs;
    return [{ item, sortTs }];
  }

  const hasBreakBetween = (prevTs: number, nextTs: number): boolean => {
    for (const b of convBreaks) {
      if (b.tsMs > prevTs + 1500 && b.tsMs < nextTs - 500) return true;
      if (b.sender !== "dot" && b.tsMs >= prevTs - 500 && b.tsMs <= nextTs) return true;
    }
    return false;
  };

  const segments: DotParsedStep[][] = [];
  let cur: DotParsedStep[] = [steps[0]];
  for (let i = 1; i < steps.length; i++) {
    if (hasBreakBetween(steps[i - 1].tsMs, steps[i].tsMs)) {
      segments.push(cur);
      cur = [steps[i]];
    } else {
      cur.push(steps[i]);
    }
  }
  segments.push(cur);

  const lastStepTs = steps[steps.length - 1].tsMs;
  const hasConvAfterLast = convBreaks.some(
    (b) => b.tsMs > lastStepTs + 1500 || (b.sender !== "dot" && b.tsMs > lastStepTs + 300)
  );
  const out: Array<{ item: FeedItem; sortTs: number }> = [];

  for (let i = 0; i < segments.length; i++) {
    const seg = segments[i];
    const firstTs = seg[0].tsMs;
    const endTs = seg[seg.length - 1].tsMs;
    const isActiveTail = Boolean(item.running) && i === segments.length - 1 && !hasConvAfterLast;
    const segKey = segments.length === 1 && !hasConvAfterLast ? item.key : `${item.key}:seg:${firstTs}`;
    const segItem: FeedItem = {
      ...item,
      key: segKey,
      tsMs: endTs,
      text: seg.map((s) => s.rawEntry).join("\n\n"),
      running: isActiveTail,
      radar: isActiveTail ? item.radar : [],
      radarCwd: isActiveTail ? item.radarCwd : "",
    };
    const sortTs = isActiveTail ? Math.max(endTs, maxConvTs + 1) : endTs;
    out.push({ item: segItem, sortTs });
  }

  if (item.running && hasConvAfterLast) {
    const tailTs = Math.max(maxConvTs + 1, lastStepTs + 1);
    out.push({
      item: {
        ...item,
        key: `${item.key}:live-tail`,
        tsMs: tailTs,
        text: "主任务仍在云端持续执行，等待下一条阶段进展…",
        running: true,
        radar: item.radar,
        radarCwd: item.radarCwd,
      },
      sortTs: tailTs,
    });
  }

  return out;
}

function buildMergedCollabItems(
  bridgeList: FeedItem[],
  bridgeIdx: Map<string, number>,
  collabList: FeedItem[],
  liveCodexList: FeedItem[],
  liveAgList: FeedItem[],
  ideList: FeedItem[] = [],
  liveClaudeList: FeedItem[] = [],
  roomId = "",
  liveDotList: FeedItem[] = [],
  liveGeminiList: FeedItem[] = []
): FeedItem[] {
  const merged: Array<{ item: FeedItem; order: number; ts: number }> = [];
  const archivedDotProgress: FeedItem[] = [];
  const seenKeys = new Set<string>();
  const completedAgTaskIds = new Set<string>();
  const completedClaudeTaskIds = new Set<string>();
  const completedDotTaskIds = new Set<string>();
  const completedGeminiTaskIds = new Set<string>();
  const cutoff = rewoundRooms.get(roomId) || 0;
  const beforeRewind = (item: FeedItem) => cutoff > 0 && !(item.tsMs > cutoff);
  let ord = 0;
  for (const bi of bridgeList) {
    if (bi.fromHub || beforeRewind(bi)) continue;
    seenKeys.add(bi.key);
    merged.push({ item: bi, order: ord++, ts: bi.tsMs });
  }
  for (const ii of ideList) {
    if (seenKeys.has(ii.key) || beforeRewind(ii)) continue;
    seenKeys.add(ii.key);
    merged.push({ item: ii, order: ord++, ts: ii.tsMs });
  }
  for (const ci of collabList) {
    if (ci.sender === "codex" && ci.taskId && bridgeIdx.has(ci.taskId) && seenKeys.has(ci.taskId)) {
      continue;
    }
    if (ci.taskId) {
      if (ci.sender === "codex") {
        seenKeys.add(ci.taskId);
        if (ci.taskId.startsWith("reason:")) {
          seenKeys.add(`rsn:${ci.taskId.slice(7)}`);
        }
      } else if (ci.sender === "antigravity" && ci.kind === "assistant") {
        completedAgTaskIds.add(ci.taskId);
      } else if (ci.sender === "claude" && ci.kind === "assistant") {
        completedClaudeTaskIds.add(ci.taskId);
      } else if (
        ci.sender === "dot" &&
        ci.kind === "assistant" &&
        !String(ci.meta || "").includes(":progress:") &&
        ci.title !== "Dot · 进度中请示"
      ) {
        completedDotTaskIds.add(ci.taskId);
      } else if (ci.sender === "gemini" && ci.kind === "assistant") {
        completedGeminiTaskIds.add(ci.taskId);
      }
    }
    if (ci.sender === "dot" && ci.kind === "reasoning") {
      archivedDotProgress.push(ci);
      continue;
    }
    merged.push({ item: ci, order: ord++, ts: ci.tsMs });
  }
  for (const li of liveCodexList) {
    if (beforeRewind(li)) continue;
    const bare = li.key.replace(/^clive:/, "");
    const alt = bare.startsWith("rsn:") ? `reason:${bare.slice(4)}` : bare;
    if (seenKeys.has(bare) || seenKeys.has(alt)) continue;
    merged.push({ item: li, order: ord++, ts: li.tsMs });
  }
  for (const ai of liveAgList) {
    if (beforeRewind(ai)) continue;
    if (ai.taskId && completedAgTaskIds.has(ai.taskId)) continue;
    merged.push({ item: ai, order: ord++, ts: ai.tsMs });
  }
  for (const cli of liveClaudeList) {
    if (beforeRewind(cli)) continue;
    if (cli.taskId && completedClaudeTaskIds.has(cli.taskId)) continue;
    merged.push({ item: cli, order: ord++, ts: cli.tsMs });
  }
  const convBreaks = merged
    .filter(
      (m) =>
        m.item.kind === "user" ||
        m.item.kind === "assistant" ||
        m.item.kind === "error" ||
        m.item.kind === "approval_gate"
    )
    .map((m) => ({ tsMs: m.ts, sender: m.item.sender }))
    .sort((a, b) => a.tsMs - b.tsMs);
  const maxConvTs = merged.reduce((mx, m) => Math.max(mx, m.ts || 0), 0);
  for (const ad of archivedDotProgress) {
    for (const seg of segmentDotProgressItem(ad, convBreaks, maxConvTs)) {
      merged.push({ item: seg.item, order: ord++, ts: seg.sortTs });
    }
  }
  for (const di of liveDotList) {
    if (beforeRewind(di)) continue;
    if (di.taskId && completedDotTaskIds.has(di.taskId)) continue;
    for (const seg of segmentDotProgressItem(di, convBreaks, maxConvTs)) {
      merged.push({ item: seg.item, order: ord++, ts: seg.sortTs });
    }
  }
  for (const gi of liveGeminiList) {
    if (beforeRewind(gi)) continue;
    if (gi.taskId && completedGeminiTaskIds.has(gi.taskId)) continue;
    merged.push({ item: gi, order: ord++, ts: gi.tsMs });
  }
  const optList = roomId ? optimisticUsersByRoom.get(roomId) : undefined;
  if (optList && optList.length) {
    const now = Date.now();
    const realUsers = merged
      .map((m) => m.item)
      .filter((it) => it.kind === "user");
    const keepOpts: FeedItem[] = [];
    for (const opt of optList) {
      if (beforeRewind(opt) || now - opt.tsMs > 120_000) continue;
      const optNorm = normalizeUserMsgForMatch(opt.optimisticRaw || opt.text);
      const matched = realUsers.some((ru) => {
        if (opt.taskId && ru.taskId && opt.taskId === ru.taskId) return true;
        if (ru.tsMs < opt.tsMs - 20_000) return false;
        const ruNorm = normalizeUserMsgForMatch(ru.text);
        if (!optNorm) return Boolean(ru.text.includes("![") || ru.text.includes("附带的图片"));
        return ruNorm === optNorm || (optNorm.length >= 12 && (ruNorm.includes(optNorm) || optNorm.includes(ruNorm)));
      });
      if (!matched) {
        keepOpts.push(opt);
        merged.push({ item: opt, order: ord++, ts: opt.tsMs });
      }
    }
    if (keepOpts.length !== optList.length) {
      if (keepOpts.length) optimisticUsersByRoom.set(roomId, keepOpts);
      else optimisticUsersByRoom.delete(roomId);
    }
  }
  merged.sort((a, b) => (a.ts !== b.ts ? a.ts - b.ts : a.order - b.order));
  return merged.map((m) => m.item);
}

function isVisibleInClaudeSolo(item: FeedItem): boolean {
  if (item.meta && item.meta.startsWith("swarm:")) return true;
  if (item.sender === "codex") return false;
  if (
    item.kind === "user" &&
    item.sender === "panel" &&
    /Codex/i.test(item.title) &&
    !/Claude|Antigravity/i.test(item.title)
  ) {
    return false;
  }
  if (item.kind === "relay_notice" && /Codex/i.test(item.title) && !/Claude/i.test(item.title)) {
    return false;
  }
  return true;
}

function isVisibleInCodexSolo(item: FeedItem): boolean {
  if (item.meta && item.meta.startsWith("swarm:")) return true;
  if (item.sender === "claude") return false;
  if (
    item.kind === "user" &&
    item.sender === "panel" &&
    /Claude/i.test(item.title) &&
    !/Codex|Antigravity/i.test(item.title)
  ) {
    return false;
  }
  if (item.kind === "relay_notice" && /Claude/i.test(item.title) && !/Codex/i.test(item.title)) {
    return false;
  }
  return true;
}

function activeFeedItems(): FeedItem[] {
  if (mode === "collab") {
    return buildMergedCollabItems(
      bridgeItems,
      bridgeItemIndex,
      collabItems,
      collabLiveCodexItems,
      collabLiveAgItems,
      agEngine === "ide_chat" ? ideItems : [],
      collabLiveClaudeItems,
      collabRoomId,
      collabLiveDotItems,
      collabLiveGeminiItems
    );
  }
  if (mode === "claude") {
    const visibleCollab = collabItems.filter(isVisibleInClaudeSolo);
    return buildMergedCollabItems(
      [],
      new Map(),
      visibleCollab,
      [],
      collabLiveAgItems,
      agEngine === "ide_chat" ? ideItems : [],
      collabLiveClaudeItems,
      collabRoomId,
      collabLiveDotItems,
      collabLiveGeminiItems
    );
  }
  if (mode === "bridge") {
    const visibleCollab = collabItems.filter(isVisibleInCodexSolo);
    return buildMergedCollabItems(
      bridgeItems,
      bridgeItemIndex,
      visibleCollab,
      collabLiveCodexItems,
      collabLiveAgItems,
      agEngine === "ide_chat" ? ideItems : [],
      [],
      collabRoomId,
      collabLiveDotItems,
      collabLiveGeminiItems
    );
  }
  return rolloutItems;
}

const feedTextHashes = new WeakMap<FeedItem, { text: string; hash: number }>();

function feedItemDigest(item: FeedItem): string {
  let content = feedTextHashes.get(item);
  if (content?.text !== item.text) {
    let hash = 2166136261;
    for (let i = 0; i < item.text.length; i++) {
      hash = Math.imul(hash ^ item.text.charCodeAt(i), 16777619);
    }
    content = { text: item.text, hash: hash >>> 0 };
    feedTextHashes.set(item, content);
  }
  return JSON.stringify([
    item.key, item.text.length, content.hash, item.meta, item.running, item.kind, item.sender, item.senderName,
    item.taskId, item.turnId, item.turnUsage,
  ]);
}

function feedUsageDigest(items: FeedItem[], tasks: Record<string, TurnUsage>, turns: Map<string, TurnUsage>): string {
  // Track only visible receipts. A later correction can change a value without changing the map size.
  const seen = new Set<TurnUsage>();
  for (const item of items) {
    const turn = item.sender === "codex" && getFeedItemTurnId(item);
    const usage = turn ? turns.get(turn) : tasks[getFeedItemTaskId(item)];
    if (usage) seen.add(usage);
  }
  return JSON.stringify([...seen]);
}

function computeDigest(items: FeedItem[]): string {
  const clActive = claudeHealth.running || claudeLiveRunning;
  const liveSig = JSON.stringify([
    activeTurnId, telemetryData?.liveTurn, codexCliRunning,
    agHealth.running, agLiveTaskId, agLiveTurnUsage || telemetryData?.agLiveTurn,
    clActive, claudeLiveTaskId, claudeLiveStartedAtMs, claudeLiveTurnUsage, dotHealth.running || dotLiveRunning,
  ]);
  const modelSig = `${agEngine}:${agExecutor}:${claudeEngine}:${claudePermMode}:${codexEngine}:${agIdeConversationId}:${Object.keys(codexTurnModels).length}:${configDefaults.model}:${configDefaults.effort}:${personaStyle}:${personaWatermark ? 1 : 0}`;
  return `${mode}:${collabRoomId}:${timeZoneMode}:${items.length}:${dispatchedTaskIds.size}:${approvedTaskIds.size}:${feedUsageDigest(items, taskTokenMap, turnUsageByTurnId)}:${liveSig}:${modelSig}:${items
    .map(feedItemDigest)
    .join("|")}`;
}

function updateScrollButtonUI(): void {
  const onBoard = els.appShell.dataset.swarmWide !== "true" &&
    (shellLayout === "landscape" || mode === "rollout" || !swarmUi || swarmUi.getTab() === "chat");
  if (autoScroll) hasUnreadBelow = false;
  const hidden = autoScroll || !onBoard || getEffectiveSplitCount() >= 2;
  const unread = !hidden && hasUnreadBelow;
  els.scrollBottomBtn.classList.toggle("hidden", hidden);
  els.scrollBottomBtn.classList.toggle("has-unread", unread);
  syncLabel(els.scrollBottomBtn, unread ? "↓ 有新消息" : "↓ 回到底部");
}

interface StepFileInfo {
  path: string;
  startLine?: number;
  endLine?: number;
  isImage: boolean;
  isRead: boolean;
}

interface CachedStepFileSlice {
  path: string;
  name: string;
  content: string;
  startLine: number;
  endLine: number;
  totalLines: number;
  sizeBytes: number;
  truncated: boolean;
  isDir: boolean;
}

const stepFilePreviewCache = new Map<string, CachedStepFileSlice>();

function unescapeJsonPath(raw: string): string {
  try {
    return JSON.parse(`"${raw}"`) as string;
  } catch {
    return raw.replace(/\\\\/g, "\\");
  }
}

function extractStepFileInfo(item: FeedItem): StepFileInfo | null {
  const title = item.title || "";
  const text = item.text || "";
  const isRead = title.startsWith("读取文件:");
  const isWriteOrEdit = title.startsWith("文件写入:") || title.startsWith("文件编辑:");
  if (!isRead && !isWriteOrEdit) return null;

  let path = "";
  const mPathLine = text.match(/^路径:\s*(.+)$/m);
  if (mPathLine && mPathLine[1]) {
    path = mPathLine[1].trim();
  }
  if (!path) {
    const mJson = text.match(/"(?:Path|AbsolutePath|file_path|TargetFile|path)"\s*:\s*"([^"]+)"/);
    if (mJson && mJson[1]) {
      path = unescapeJsonPath(mJson[1]).trim();
    }
  }
  if (!path) {
    const firstLine = text.split(/\r?\n/, 1)[0]?.trim() || "";
    if (/^(?:[a-zA-Z]:[\\/]|\/|\.{1,2}[\\/])/.test(firstLine) && !firstLine.includes("{")) {
      path = firstLine;
    }
  }
  if (!path) return null;

  let startLine: number | undefined;
  let endLine: number | undefined;
  const mTitleRange = title.match(/\(L(\d+)(?:-L(\d+)|\+)?\)/);
  if (mTitleRange) {
    startLine = Number(mTitleRange[1]);
    if (mTitleRange[2]) endLine = Number(mTitleRange[2]);
  }
  if (startLine === undefined) {
    const mLineHdr = text.match(/^行段:\s*L(\d+)(?:-L(\d+)|\+)?/m);
    if (mLineHdr) {
      startLine = Number(mLineHdr[1]);
      if (mLineHdr[2]) endLine = Number(mLineHdr[2]);
    }
  }
  if (startLine === undefined) {
    const mS = text.match(/"(?:StartLine|start_line|offset)"\s*:\s*(\d+)/);
    const mE = text.match(/"(?:EndLine|end_line)"\s*:\s*(\d+)/);
    const mLim = text.match(/"limit"\s*:\s*(\d+)/);
    if (mS) startLine = Number(mS[1]);
    if (mE) endLine = Number(mE[1]);
    else if (startLine !== undefined && mLim) endLine = startLine + Number(mLim[1]) - 1;
  }

  const clean = cleanLinkTarget(path);
  const isImage = /\.(png|jpe?g|webp|gif|bmp|svg|ico)$/i.test(clean);
  return {
    path: clean,
    startLine: startLine && Number.isFinite(startLine) && startLine >= 1 ? startLine : undefined,
    endLine: endLine && Number.isFinite(endLine) && endLine >= 1 ? endLine : undefined,
    isImage,
    isRead,
  };
}

function resolveStepDisplayTitle(item: FeedItem, isCmd: boolean): string {
  if (isCmd) return shortenCommandTitle(item.title);
  if (item.title === "工具: call_mcp_tool" && item.text) {
    const m = item.text.match(/"(?:ToolName|tool_name|tool)"\s*:\s*"([^"]+)"/);
    if (m && m[1]) return `MCP: ${m[1]}`;
  }
  return item.title;
}

function renderCodeLinesInto(container: HTMLElement, content: string, startLine: number): void {
  container.innerHTML = "";
  const lines = content.split(/\r?\n/);
  const frag = document.createDocumentFragment();
  for (let i = 0; i < lines.length; i++) {
    const row = document.createElement("div");
    row.className = "wx-code-row";
    const ln = document.createElement("span");
    ln.className = "wx-code-ln";
    ln.textContent = String(startLine + i);
    const txt = document.createElement("span");
    txt.className = "wx-code-txt";
    txt.textContent = lines[i] || " ";
    row.appendChild(ln);
    row.appendChild(txt);
    frag.appendChild(row);
  }
  container.appendChild(frag);
}

function buildStepItemEl(item: FeedItem): HTMLElement {
  const row = document.createElement("div");
  row.className = "wx-op-item";
  // STRICTLY collapsed by default — only expanded when user manually clicks!
  const isExpanded = expandedKeys.has(item.key);
  const fileInfo = extractStepFileInfo(item);

  const headerBtn = document.createElement("button");
  headerBtn.type = "button";
  headerBtn.className = "wx-op-header";

  const left = document.createElement("span");
  left.className = "wx-op-left";

  const isCmd = item.title.startsWith("命令");
  const displayTitle = resolveStepDisplayTitle(item, isCmd);
  const isMcp = displayTitle.startsWith("MCP:");
  const isFile = item.title.startsWith("文件");

  const tag = document.createElement("span");
  tag.className =
    "wx-op-tag" +
    (fileInfo?.isImage ? " is-img" : fileInfo?.isRead ? " is-read" : isMcp ? " is-mcp" : "");
  tag.textContent =
    item.kind === "reasoning"
      ? "进展"
      : isCmd
        ? "终端"
        : fileInfo?.isImage
          ? "图片"
          : fileInfo?.isRead
            ? "读档"
            : isFile
              ? "文件"
              : isMcp
                ? "MCP"
                : "操作";

  const titleSpan = document.createElement("span");
  titleSpan.className = "wx-op-title";
  titleSpan.textContent = displayTitle;

  left.appendChild(tag);
  left.appendChild(titleSpan);
  if (fileInfo && fileInfo.startLine && !displayTitle.includes("(L")) {
    const rBadge = document.createElement("span");
    rBadge.className = "wx-op-range";
    rBadge.textContent = fileInfo.endLine ? `L${fileInfo.startLine}-${fileInfo.endLine}` : `L${fileInfo.startLine}+`;
    left.appendChild(rBadge);
  }
  headerBtn.appendChild(left);

  const rightSpan = document.createElement("span");
  rightSpan.className = "wx-op-right";
  const timeStr = formatTimeClock(item.tsMs);
  const badgeText = item.meta && !/^[0-9a-f]{8}$/i.test(item.meta) && !item.meta.startsWith("task_") ? item.meta : "";
  if (badgeText) {
    const statusBadge = document.createElement("span");
    statusBadge.className =
      badgeText === "exit=0" || badgeText === "done" || badgeText === "completed"
        ? "badge-exit-ok"
        : badgeText.startsWith("exit=")
          ? "badge-exit-err"
          : badgeText === "running"
            ? "badge-exit-run"
            : "";
    statusBadge.textContent = badgeText === "exit=0" ? "✓ 0" : badgeText;
    rightSpan.appendChild(statusBadge);
  }
  if (timeStr) {
    const tSpan = document.createElement("span");
    tSpan.textContent = timeStr;
    tSpan.title = formatFullDateTime(item.tsMs);
    rightSpan.appendChild(tSpan);
  }
  const arrowSpan = document.createElement("span");
  arrowSpan.textContent = isExpanded ? "▾" : "▸";
  rightSpan.appendChild(arrowSpan);
  headerBtn.appendChild(rightSpan);

  const bodyWrap = document.createElement("div");
  bodyWrap.className = isExpanded ? "wx-op-body" : "wx-op-body hidden";

  let filePreviewLoaded = false;
  const loadInlineFilePreview = (overrideStart?: number, overrideMaxLines = 120) => {
    if (!fileInfo) return;
    filePreviewLoaded = true;
    bodyWrap.innerHTML = "";

    const box = document.createElement("div");
    box.className = "wx-file-preview";

    const bar = document.createElement("div");
    bar.className = "wx-file-bar";

    const pathBtn = document.createElement("button");
    pathBtn.type = "button";
    pathBtn.className = "wx-file-path";
    pathBtn.textContent = fileInfo.path;
    pathBtn.title = `${fileInfo.path}（点击复制路径）`;
    pathBtn.onclick = () => {
      void copyTextToClipboard(fileInfo.path).then((ok) => {
        showTransientHint(ok ? "✓ 已复制文件路径" : "复制受限", 1600);
      });
    };
    bar.appendChild(pathBtn);

    const actions = document.createElement("div");
    actions.className = "wx-file-actions";
    if (!fileInfo.isImage) {
      const modalBtn = document.createElement("button");
      modalBtn.type = "button";
      modalBtn.className = "wx-file-act-btn primary";
      modalBtn.textContent = "大窗全文";
      modalBtn.onclick = () => {
        const base = fileInfo.path.split(/[\\/]/).pop() || "文档预览";
        void openFileViewerModal(base, fileInfo.path);
      };
      actions.appendChild(modalBtn);
    }
    const ideBtn = document.createElement("button");
    ideBtn.type = "button";
    ideBtn.className = "wx-file-act-btn";
    ideBtn.textContent = "IDE 打开";
    ideBtn.onclick = () => openFileInEditor(fileInfo.path);
    actions.appendChild(ideBtn);
    bar.appendChild(actions);
    box.appendChild(bar);

    const contentArea = document.createElement("div");
    contentArea.className = "wx-file-content";
    contentArea.innerHTML = '<div class="wx-file-status">正在读取文件内容...</div>';
    box.appendChild(contentArea);
    bodyWrap.appendChild(box);

    if (fileInfo.isImage) {
      void fetchImagePreview(fileInfo.path, 1000)
        .then((info) => {
          if (!contentArea.isConnected) return;
          contentArea.innerHTML = "";
          const imgWrap = document.createElement("div");
          imgWrap.className = "wx-file-img-wrap";
          const img = document.createElement("img");
          img.className = "wx-file-img";
          img.src = info.dataUrl;
          img.alt = info.name || fileInfo.path;
          img.title = "点击放大查看原图";
          img.onclick = () =>
            openImageLightbox(info.name || fileInfo.path.split(/[\\/]/).pop() || "图片", fileInfo.path, info);
          imgWrap.appendChild(img);

          const foot = document.createElement("div");
          foot.className = "wx-file-foot";
          const metaTxt = document.createElement("span");
          metaTxt.textContent = formatImageMeta(info) || "图片预览";
          const zoomBtn = document.createElement("button");
          zoomBtn.type = "button";
          zoomBtn.className = "wx-file-act-btn";
          zoomBtn.textContent = "放大预览";
          zoomBtn.onclick = () =>
            openImageLightbox(info.name || fileInfo.path.split(/[\\/]/).pop() || "图片", fileInfo.path, info);
          foot.appendChild(metaTxt);
          foot.appendChild(zoomBtn);
          contentArea.appendChild(imgWrap);
          contentArea.appendChild(foot);
        })
        .catch((err) => {
          if (!contentArea.isConnected) return;
          contentArea.innerHTML = "";
          const errEl = document.createElement("div");
          errEl.className = "wx-file-status error";
          errEl.textContent = `图片读取失败：${String(err)}`;
          contentArea.appendChild(errEl);
        });
      return;
    }

    const reqStart = overrideStart ?? fileInfo.startLine ?? 1;
    const reqEnd = overrideStart !== undefined ? undefined : fileInfo.endLine;
    const reqMax = overrideMaxLines;
    const cacheKey = `${fileInfo.path}::${reqStart}::${reqEnd || 0}::${reqMax}`;

    const renderSlice = (slice: CachedStepFileSlice) => {
      if (!contentArea.isConnected) return;
      contentArea.innerHTML = "";
      if (slice.isDir) {
        const md = renderMarkdown(slice.content, `stepdir:${fileInfo.path}`);
        md.root.classList.add("wx-file-md");
        contentArea.appendChild(md.root);
      } else {
        const codeEl = document.createElement("div");
        codeEl.className = "wx-code-view";
        renderCodeLinesInto(codeEl, slice.content || "(空文件)", slice.startLine);
        contentArea.appendChild(codeEl);
      }
      const foot = document.createElement("div");
      foot.className = "wx-file-foot";
      const kb = slice.sizeBytes >= 1024 ? `${(slice.sizeBytes / 1024).toFixed(1)} KB` : `${slice.sizeBytes} B`;
      const stat = document.createElement("span");
      stat.textContent = slice.isDir
        ? `目录 · ${slice.totalLines} 项`
        : `显示 L${slice.startLine}-${slice.endLine} / 共 ${slice.totalLines} 行 · ${kb}`;
      foot.appendChild(stat);

      const footBtns = document.createElement("div");
      footBtns.className = "wx-file-actions";
      if (!slice.isDir && slice.totalLines > slice.endLine) {
        const moreBtn = document.createElement("button");
        moreBtn.type = "button";
        moreBtn.className = "wx-file-act-btn";
        moreBtn.textContent = `展开更多 (+120 行)`;
        moreBtn.onclick = () => loadInlineFilePreview(reqStart, Math.min(600, reqMax + 120));
        footBtns.appendChild(moreBtn);
      }
      if (!slice.isDir && slice.truncated) {
        const fullBtn = document.createElement("button");
        fullBtn.type = "button";
        fullBtn.className = "wx-file-act-btn primary";
        fullBtn.textContent = "大窗查看全文";
        fullBtn.onclick = () => void openFileViewerModal(slice.name || "文档预览", fileInfo.path);
        footBtns.appendChild(fullBtn);
      }
      foot.appendChild(footBtns);
      contentArea.appendChild(foot);
    };

    const cached = stepFilePreviewCache.get(cacheKey);
    if (cached) {
      renderSlice(cached);
      return;
    }

    const reqArgs: Record<string, unknown> = {
      path: fileInfo.path,
      startLine: reqStart,
      maxLines: reqMax,
      maxBytes: 120000,
    };
    if (reqEnd && reqEnd >= reqStart) reqArgs.endLine = reqEnd;

    void callTool("codex_read_local_file", reqArgs)
      .then((res) => {
        const slice: CachedStepFileSlice = {
          path: String(res.path || fileInfo.path),
          name: String(res.name || fileInfo.path.split(/[\\/]/).pop() || ""),
          content: String(res.content || ""),
          startLine: Number(res.startLine || reqStart),
          endLine: Number(res.endLine || reqStart),
          totalLines: Number(res.totalLines || 0),
          sizeBytes: Number(res.sizeBytes || 0),
          truncated: Boolean(res.truncated),
          isDir: Boolean(res.isDir),
        };
        if (stepFilePreviewCache.size > 120) {
          const firstKey = stepFilePreviewCache.keys().next().value;
          if (firstKey) stepFilePreviewCache.delete(firstKey);
        }
        stepFilePreviewCache.set(cacheKey, slice);
        renderSlice(slice);
      })
      .catch((err) => {
        if (!contentArea.isConnected) return;
        contentArea.innerHTML = "";
        const errEl = document.createElement("div");
        errEl.className = "wx-file-status error";
        errEl.textContent = `本地文件不可读：${String(err)}`;
        contentArea.appendChild(errEl);
        if (item.text) {
          const rawPre = document.createElement("pre");
          rawPre.className = "msg-body mono";
          rawPre.textContent = item.text;
          contentArea.appendChild(rawPre);
        }
      });
  };

  if (fileInfo) {
    if (isExpanded) {
      loadInlineFilePreview();
    }
  } else {
    const body = document.createElement("pre");
    body.className = "msg-body mono";
    body.textContent = item.title.startsWith("命令:") ? `$ ${item.title.replace(/^命令:\s*/, "")}\n\n${item.text}` : item.text || "(等待输出...)";
    bodyWrap.appendChild(body);
  }

  headerBtn.onclick = () => {
    const open = !bodyWrap.classList.contains("hidden");
    if (open) {
      expandedKeys.delete(item.key);
      bodyWrap.classList.add("hidden");
      arrowSpan.textContent = "▸";
    } else {
      expandedKeys.add(item.key);
      bodyWrap.classList.remove("hidden");
      arrowSpan.textContent = "▾";
      if (fileInfo && !filePreviewLoaded) {
        loadInlineFilePreview();
      }
    }
  };

  row.appendChild(headerBtn);
  row.appendChild(bodyWrap);
  return row;
}

function buildStepGroupEl(steps: FeedItem[]): HTMLElement {
  if (steps.length === 1) {
    const box = document.createElement("div");
    box.className = "wx-step-group";
    box.appendChild(buildStepItemEl(steps[0]));
    return box;
  }

  const groupKey = `grp:${steps[0].key}`;
  const hasRunning = steps.some((s) => s.running);
  // STRICTLY collapsed by default — only expanded when user manually clicks!
  const isOpen = expandedKeys.has(groupKey);
  const cmdCount = steps.filter((s) => s.kind === "tool").length;
  const reasonCount = steps.filter((s) => s.kind === "reasoning").length;
  const parts: string[] = [];
  if (cmdCount) parts.push(`${cmdCount} 项操作`);
  if (reasonCount) parts.push(`${reasonCount} 条进展`);

  const latestStepTs = steps[steps.length - 1]?.tsMs ?? steps[0].tsMs;

  const box = document.createElement("div");
  box.className = "wx-step-group";

  const head = document.createElement("button");
  head.type = "button";
  head.className = "wx-step-group-head";

  const left = document.createElement("span");
  left.className = "wx-step-group-left";
  const title = document.createElement("span");
  title.className = "wx-step-group-title";
  title.textContent = hasRunning ? `正在执行 (${parts.join(" · ")})...` : `已完成 ${steps.length} 个步骤 (${parts.join(" · ")})`;
  left.appendChild(title);

  const right = document.createElement("span");
  right.className = "wx-step-group-right";
  const clk = document.createElement("span");
  clk.textContent = formatTimeClock(latestStepTs);
  clk.title = formatFullDateTime(latestStepTs);
  right.appendChild(clk);
  const arrow = document.createElement("span");
  arrow.textContent = isOpen ? "收起 ▾" : "展开 ▸";
  right.appendChild(arrow);

  head.appendChild(left);
  head.appendChild(right);

  const list = document.createElement("div");
  list.className = isOpen ? "wx-step-list" : "wx-step-list hidden";
  for (const s of steps) {
    list.appendChild(buildStepItemEl(s));
  }

  head.onclick = () => {
    const open = !list.classList.contains("hidden");
    if (open) {
      expandedKeys.delete(groupKey);
      list.classList.add("hidden");
      arrow.textContent = "展开 ▸";
    } else {
      expandedKeys.add(groupKey);
      list.classList.remove("hidden");
      arrow.textContent = "收起 ▾";
    }
  };

  box.appendChild(head);
  box.appendChild(list);
  return box;
}

function wasDispatched(status: string): boolean {
  return status === "completed" || /^(?:queued_for_|dispatched_to_)(?:ag|antigravity|codex|claude|claude_cli|dot|gemini)$/.test(status);
}

function dispatchTargetName(target: string): string {
  switch (target) {
    case "antigravity": return "Antigravity";
    case "claude": return "Claude";
    case "codex": return "Codex";
    case "dot": return "Dot";
    case "gemini": return "Gemini";
    default: return target || "未知目标";
  }
}

function buildApprovalGateCard(item: FeedItem, roomId: string): HTMLElement {
  const isRelayPause = item.meta.startsWith("relay_pause:");
  const isDirectorDispatch = item.meta.startsWith("dispatch:");
  const isAgHandoff = item.meta.startsWith("ag_handoff:");
  const metaParts = item.meta.split(":");
  const relayWakeId = isRelayPause ? metaParts[1] || item.taskId || "" : "";
  const relayTarget = isRelayPause ? metaParts[2] || "antigravity" : "";
  const relayTargetName = dispatchTargetName(relayTarget);
  const dispatchTarget = isDirectorDispatch ? metaParts[1] : isAgHandoff ? "antigravity" : "codex";
  const targetName = dispatchTargetName(dispatchTarget);

  const card = document.createElement("div");
  card.className = isRelayPause
    ? "wx-gate-card relay-pause"
    : isDirectorDispatch || isAgHandoff
      ? "wx-gate-card ag-gate"
      : "wx-gate-card";

  const title = document.createElement("div");
  title.className = "wx-gate-title";
  title.textContent =
    (isDirectorDispatch ? `拆单待确认 · 派发给 ${targetName}` : item.title) ||
    (isRelayPause
      ? `已达自动接力上限 · 暂停唤醒 @${relayTargetName}`
      : `计划已就绪 · 等待确认交给 ${targetName} 实施`);
  card.appendChild(title);

  const gateMd = renderMarkdown(item.text || "", `gate:${item.key}`);
  card.appendChild(gateMd.root);

  const taskId = item.taskId || (isDirectorDispatch ? metaParts[2] || "" : isAgHandoff ? metaParts[1] || "" : item.meta);
  const alreadyDone = isRelayPause
    ? Boolean(relayWakeId && resumedWakeIds.has(relayWakeId))
    : Boolean(taskId && (approvedTaskIds.has(taskId) || dispatchedTaskIds.has(taskId)));

  const actions = document.createElement("div");
  actions.className = "wx-gate-actions";
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = alreadyDone ? "icon-btn success" : "icon-btn primary";
  btn.textContent = isRelayPause
    ? alreadyDone
      ? `✓ 已恢复唤醒 @${relayTargetName}`
      : `↻ 重置计数并继续唤醒 @${relayTargetName}`
    : alreadyDone
      ? `✓ 已派发给 ${targetName}`
      : isDirectorDispatch
        ? `✓ 批准并派发给 ${targetName}`
        : isAgHandoff
          ? "✓ 批准计划并交给 Antigravity 实施"
          : "✓ 批准计划并交给 Codex 实施";
  btn.disabled = alreadyDone || (isRelayPause ? !relayWakeId : !taskId);
  btn.onclick = async () => {
    if (isRelayPause) {
      if (!relayWakeId) return;
      btn.disabled = true;
      btn.textContent = `正在唤醒 @${relayTargetName}...`;
      try {
        const resumed = await callTool("collab_set_pipeline", {
          action: "resume_relay",
          roomId,
          wakeId: relayWakeId,
        });
        if (resumed.ok === false) throw new Error(String(resumed.error || "任务未唤醒"));
        resumedWakeIds.add(relayWakeId);
        btn.className = "icon-btn success";
        btn.textContent = `✓ 已恢复唤醒 @${relayTargetName}`;
        await pollOnce();
      } catch (err) {
        btn.disabled = false;
        btn.textContent = `重试唤醒 @${relayTargetName}`;
        showTransientHint(`恢复唤醒失败: ${String(err)}`, 4000);
      }
      return;
    }
    if (!taskId) return;
    btn.disabled = true;
    btn.textContent = `正在派发给 ${targetName}...`;
    try {
      const result = await callTool(isDirectorDispatch ? "collab_approve_dispatch" : "collab_approve_handoff", { taskId, roomId });
      if (result.ok !== true || result.status === "failed") throw new Error(String(result.error || "当前任务已经处理或无法继续交接"));
      approvedTaskIds.add(taskId);
      btn.className = "icon-btn success";
      btn.textContent = `✓ 已派发给 ${targetName}`;
      await pollOnce();
    } catch (err) {
      btn.disabled = false;
      btn.textContent = `重试派发给 ${targetName}`;
      showTransientHint(`派发失败: ${String(err)}`, 4000);
    }
  };
  actions.appendChild(btn);

  const timeSpan = document.createElement("span");
  timeSpan.className = "wx-item-time";
  timeSpan.textContent = formatTimeClock(item.tsMs);
  timeSpan.title = formatFullDateTime(item.tsMs);
  actions.appendChild(timeSpan);

  card.appendChild(actions);
  return card;
}

interface SenderGroup {
  sender: SenderKind;
  senderName: string;
  taskId: string;
  turnId: string;
  firstTs: number;
  lastTs: number;
  items: FeedItem[];
}

function normalizeAgentTaskId(raw?: string): string {
  if (!raw) return "";
  const m = /^(?:agmsg|agstep|agint):([^:]+)(?::|$)/.exec(raw);
  return m ? m[1] : raw;
}

function getFeedItemTurnId(item: FeedItem): string {
  return item.turnId || item.turnUsage?.turnId || extractCodexTurnId(item.key) || extractCodexTurnId(item.taskId);
}

function getFeedItemTaskId(item: FeedItem): string {
  // Codex hub messages can store the structured item key in taskId.
  if (item.taskId && !extractCodexTurnId(item.taskId)) return normalizeAgentTaskId(item.taskId);
  const metaTaskId = normalizeAgentTaskId(item.meta);
  return metaTaskId.startsWith("task_") ? metaTaskId : "";
}

interface FeedRenderContext {
  roomId: string;
  isActiveRoom: boolean;
  taskTokens: Record<string, TurnUsage>;
  turnUsages: Map<string, TurnUsage>;
  codexTurnModels: Record<string, { model?: string; effort?: string }>;
  roomModelHints?: {
    agModel?: string;
    agEffort?: string;
    codexModel?: string;
    codexEffort?: string;
  codexServiceTier?: string;
    claudeModel?: string;
    claudeEffort?: string;
  };
}

function resolveGroupUsage(
  grp: SenderGroup,
  grpIdx: number,
  lastIdxByCodexTurn: Map<string, number>,
  lastIdxByTask: Map<string, number>,
  ctx?: FeedRenderContext
): { usage: TurnUsage; isLive: boolean } | null {
  const { sender, taskId, turnId } = grp;
  if (sender !== "codex" && sender !== "claude" && sender !== "antigravity") return null;
  if (grp.items[0]?.kind === "relay_notice") return null;
  const codexTurn = sender === "codex" ? turnId : "";
  const last = codexTurn ? lastIdxByCodexTurn.get(codexTurn)
    : taskId ? lastIdxByTask.get(`${sender}:${taskId}`) : undefined;
  if (last !== undefined && last !== grpIdx) return null;

  // App Server usage is keyed by turn. CLI replies and AG/Claude ledgers use task IDs.
  const execution = codexTurn || taskId;
  const matches = (u: TurnUsage | null | undefined): u is TurnUsage =>
    !!u && (!u.provider || u.provider === sender) && (!u.turnId || !execution || u.turnId === execution);
  const candidates: TurnUsage[] = [];
  const mapped = codexTurn ? (ctx?.turnUsages ?? turnUsageByTurnId).get(codexTurn) ?? (ctx?.taskTokens ?? taskTokenMap)[codexTurn] :
    taskId ? (ctx?.taskTokens ?? taskTokenMap)[taskId] : undefined;
  if (matches(mapped)) candidates.push(mapped);
  for (let i = grp.items.length - 1; i >= 0; i--) {
    const u = grp.items[i].turnUsage;
    if (matches(u)) candidates.push(u);
  }
  // A final receipt outranks stale live snapshots, even before the next summary refresh.
  const completed = candidates.filter(u => !u.running && (u.totalTokens > 0 || u.tokPerSec > 0 || u.durationMs));
  const final = completed.find(u => !u.estimated && u.totalTokens > 0)
    || completed.find(u => u.totalTokens > 0 || u.tokPerSec > 0) || completed[0];
  if (final) return { usage: final, isLive: false };

  if (ctx && !ctx.isActiveRoom) return null;
  const running = grp.items.some(item => item.running);
  if (codexTurn && (activeTurnId ? codexTurn === activeTurnId : running)) {
    const live = telemetryData?.liveTurn;
    if (matches(live) && live.turnId === codexTurn && live.running) return { usage: live, isLive: true };
  }
  if (sender === "antigravity" && taskId && taskId === agLiveTaskId) {
    const live = agLiveTurnUsage || telemetryData?.agLiveTurn;
    if (matches(live) && live.turnId === taskId && live.running) return { usage: live, isLive: true };
  }
  if (sender === "claude" && taskId && claudeLiveRunning && taskId === claudeLiveTaskId) {
    const live = matches(claudeLiveTurnUsage) ? claudeLiveTurnUsage : undefined;
    const startedAtMs = live?.startedAtMs || claudeLiveStartedAtMs || grp.firstTs;
    return {
      usage: {
        ...live, provider: "claude", turnId: taskId, running: true, startedAtMs,
        model: live?.model || effectiveClaudeModelLabel(),
        effort: live?.effort || claudeEffort || claudeHealth.activeEffort || undefined,
        totalTokens: live?.totalTokens ?? 0, tokPerSec: live?.tokPerSec ?? 0,
      },
      isLive: true,
    };
  }
  const liveItem = candidates.find(u => u.running && (running || (codexTurn && codexTurn === activeTurnId)));
  return liveItem ? { usage: liveItem, isLive: true } : null;
}

function resolveGroupModelInfo(
  grp: SenderGroup,
  grpUsage: { usage: TurnUsage; isLive: boolean } | null,
  ctx?: FeedRenderContext
): { model?: string; effort?: string } {
  const activeTaskTokens = ctx ? ctx.taskTokens : taskTokenMap;
  const activeTurnUsages = ctx ? ctx.turnUsages : turnUsageByTurnId;
  const activeTurnModels = ctx ? ctx.codexTurnModels : codexTurnModels;

  if (grpUsage?.usage?.model) {
    return { model: grpUsage.usage.model, effort: grpUsage.usage.effort };
  }
  for (let i = grp.items.length - 1; i >= 0; i--) {
    const u = grp.items[i].turnUsage;
    if (u?.model) {
      return { model: u.model, effort: u.effort };
    }
  }
  if (grp.sender === "codex") {
    const tid = grp.turnId;
    if (tid) {
      const tu = activeTurnUsages.get(tid);
      if (tu?.model) return { model: tu.model, effort: tu.effort };
      const tm = activeTurnModels[tid];
      if (tm?.model) return { model: tm.model, effort: tm.effort };
      const lt = !ctx || ctx.isActiveRoom ? telemetryData?.liveTurn : undefined;
      if (lt && lt.turnId === tid && lt.model) {
        return { model: lt.model, effort: lt.effort };
      }
    }
  }
  if (grp.sender === "antigravity" || grp.sender === "claude" || (grp.sender === "codex" && !grp.turnId)) {
    const taskId = grp.taskId;
    if (taskId && activeTaskTokens[taskId]?.model && (!activeTaskTokens[taskId].provider || activeTaskTokens[taskId].provider === grp.sender)) {
      const tk = activeTaskTokens[taskId];
      return { model: tk.model, effort: tk.effort };
    }
  }
  return {};
}

function resolveSenderModelTag(
  sender: SenderKind,
  modelInfo: { model?: string; effort?: string },
  isLiveGroup: boolean,
  ctx?: FeedRenderContext
): string {
  const hints = ctx?.roomModelHints;
  if (sender === "codex") {
    if (modelInfo.model) {
      const matched = codexModels.find((m) => m.id === modelInfo.model);
      const modelLbl = matched ? matched.displayName : modelInfo.model;
      return [modelLbl, modelInfo.effort || ""].filter(Boolean).join(" · ");
    }
    if (isLiveGroup) {
      const rawModel = (ctx && !ctx.isActiveRoom ? hints?.codexModel : codexModel) || configDefaults.model || String(currentThreadMeta.model || "");
      const matched = rawModel ? codexModels.find((m) => m.id === rawModel) : undefined;
      const modelLbl = matched ? matched.displayName : rawModel;
      const effort = (ctx && !ctx.isActiveRoom ? hints?.codexEffort : codexEffort) || configDefaults.effort || "";
      return [modelLbl, effort].filter(Boolean).join(" · ");
    }
    const fallbackId = String(currentThreadMeta.model || configDefaults.model || "");
    if (!fallbackId) return "";
    const matched = codexModels.find((m) => m.id === fallbackId);
    return matched ? matched.displayName : fallbackId;
  }
  if (sender === "antigravity") {
    const rawId = modelInfo.model || (isLiveGroup ? (ctx && !ctx.isActiveRoom ? hints?.agModel : agModel) || DEFAULT_AG_MODEL : "");
    if (!rawId) return "";
    const found = agModels.find((m) => m.id === rawId);
    const fullName = found ? found.displayName : rawId;
    const shortName = fullName.replace(/^Gemini 4\s+/i, "").replace(/^Claude\s+/i, "");
    const eff = modelInfo.model ? modelInfo.effort || "" : isLiveGroup ? (ctx && !ctx.isActiveRoom ? hints?.agEffort || "" : agEffort) : "";
    const hasEffortInName = eff && shortName.toLowerCase().includes(`(${eff.toLowerCase()})`);
    return eff && !hasEffortInName ? `${shortName} · ${eff}` : shortName;
  }
  if (sender === "claude") {
    const rawM = modelInfo.model || (isLiveGroup ? (ctx && !ctx.isActiveRoom ? hints?.claudeModel : claudeModel) || claudeHealth.activeModel || "Sonnet 5.5" : "");
    if (!rawM) return "";
    const cleanM = rawM.replace(/^Claude\s+/i, "").trim();
    const eff = modelInfo.model ? modelInfo.effort || "" : isLiveGroup ? (ctx && !ctx.isActiveRoom ? hints?.claudeEffort : claudeEffort) || claudeHealth.activeEffort || "" : "";
    return [cleanM, eff].filter(Boolean).join(" · ");
  }
  return "";
}

function groupFeedItems(items: FeedItem[]): SenderGroup[] {
  const groups: SenderGroup[] = [];
  for (const item of items) {
    const taskId = getFeedItemTaskId(item);
    const turnId = getFeedItemTurnId(item);
    const prevGroup = groups[groups.length - 1];
    if (
      prevGroup &&
      item.kind !== "relay_notice" &&
      prevGroup.items[0].kind !== "relay_notice" &&
      prevGroup.sender === item.sender &&
      prevGroup.senderName === item.senderName
    ) {
      const taskChanged = taskId && prevGroup.taskId && taskId !== prevGroup.taskId;
      const turnChanged = turnId && prevGroup.turnId && turnId !== prevGroup.turnId;
      const sameExecution = isPersonaSender(item.sender) &&
        ((taskId && taskId === prevGroup.taskId) || (turnId && turnId === prevGroup.turnId));
      const nearby = Math.abs(item.tsMs - prevGroup.lastTs) < 2 * 60 * 1000 &&
        !shouldInsertDivider(prevGroup.lastTs, item.tsMs);
      if (!taskChanged && !turnChanged && (sameExecution || nearby)) {
        prevGroup.items.push(item);
        prevGroup.lastTs = item.tsMs;
        prevGroup.taskId ||= taskId;
        prevGroup.turnId ||= turnId;
        continue;
      }
    }
    groups.push({
      sender: item.sender,
      senderName: item.senderName,
      taskId,
      turnId,
      firstTs: item.tsMs,
      lastTs: item.tsMs,
      items: [item],
    });
  }
  return groups;
}

const feedDomSlotCache = new WeakMap<HTMLElement, Map<string, { sig: string; node: HTMLElement }>>();

function renderFeedItemsToEl(
  containerEl: HTMLElement,
  items: FeedItem[],
  ctx: FeedRenderContext
): void {
  const prevSlots = feedDomSlotCache.get(containerEl) || new Map<string, { sig: string; node: HTMLElement }>();
  const nextSlots = new Map<string, { sig: string; node: HTMLElement }>();
  const desiredNodes: HTMLElement[] = [];
  const desiredSet = new Set<Node>();
  const roomSlotPrefix = `${ctx.roomId || collabRoomId}:`;

  const groups = groupFeedItems(items);
  const firstIdxByCodexTurn = new Map<string, number>();
  const lastIdxByCodexTurn = new Map<string, number>();
  const lastIdxByTask = new Map<string, number>();
  const turnSegmentsByKey = new Map<string, number[]>();
  const getGroupTurnKey = (g: SenderGroup): string => {
    if (g.items.length === 1 && g.items[0].kind === "relay_notice") return "";
    if (g.sender === "codex") {
      const tid = g.turnId;
      return tid ? `codex:${tid}` : g.taskId ? `codex-cli:${g.taskId}` : "";
    }
    if (g.sender === "antigravity" || g.sender === "claude") {
      const tid = g.taskId;
      return tid ? `${g.sender}:${tid}` : "";
    }
    return "";
  };
  groups.forEach((g, idx) => {
    if (g.sender === "codex" && g.turnId) {
      const tid = g.turnId;
      if (tid) {
        if (!firstIdxByCodexTurn.has(tid)) firstIdxByCodexTurn.set(tid, idx);
        lastIdxByCodexTurn.set(tid, idx);
      }
    } else if (g.taskId && (g.sender === "antigravity" || g.sender === "claude" || g.sender === "codex") &&
        g.items[0]?.kind !== "relay_notice") {
      lastIdxByTask.set(`${g.sender}:${g.taskId}`, idx);
    }
    const tk = getGroupTurnKey(g);
    if (tk) {
      let arr = turnSegmentsByKey.get(tk);
      if (!arr) {
        arr = [];
        turnSegmentsByKey.set(tk, arr);
      }
      arr.push(idx);
    }
  });

  const getTurnOriginSnippet = (originGrpIdx: number): string => {
    const og = groups[originGrpIdx];
    if (!og) return "";
    const textItem = og.items.find((it) => it.kind === "assistant" && it.text.trim()) || og.items.find((it) => it.text.trim());
    if (textItem && textItem.text.trim()) {
      const clean = textItem.text.replace(/[#*`>\n\r]+/g, " ").replace(/\s+/g, " ").trim();
      return clean.length > 46 ? `${clean.slice(0, 46)}…` : clean;
    }
    const prevGrp = originGrpIdx > 0 ? groups[originGrpIdx - 1] : undefined;
    if (prevGrp) {
      const pTxt = prevGrp.items.find((it) => it.text.trim())?.text || "";
      const clean = pTxt.replace(/[#*`>\n\r]+/g, " ").replace(/\s+/g, " ").trim();
      if (clean) return clean.length > 46 ? `${clean.slice(0, 46)}…` : clean;
    }
    const firstTool = og.items.find((it) => it.title)?.title || "";
    return firstTool.slice(0, 46);
  };

  const setTurnHoverHighlight = (turnKey: string, active: boolean) => {
    const escaped = turnKey.replace(/["\\]/g, "\\$&");
    const rows = containerEl.querySelectorAll<HTMLElement>(`.wx-row[data-turn-key="${escaped}"]`);
    for (const r of rows) {
      r.classList.toggle("turn-hover-linked", active);
    }
  };

  const jumpToTurnSegment = (turnKey: string, targetSegNum: number) => {
    const escaped = turnKey.replace(/["\\]/g, "\\$&");
    const targetRow = containerEl.querySelector<HTMLElement>(
      `.wx-row[data-turn-key="${escaped}"][data-seg-idx="${targetSegNum}"]`
    );
    if (!targetRow) return;
    if (containerEl === els.feed) {
      autoScroll = false;
      updateScrollButtonUI();
    }
    targetRow.scrollIntoView({ behavior: "smooth", block: "center" });
    targetRow.classList.remove("turn-jump-flash");
    void targetRow.offsetWidth;
    targetRow.classList.add("turn-jump-flash");
    window.setTimeout(() => {
      targetRow.classList.remove("turn-jump-flash");
    }, 1500);
  };

  let prevDividerTs: number | undefined;

  for (let grpIdx = 0; grpIdx < groups.length; grpIdx++) {
    const grp = groups[grpIdx];
    const grpAnchorKey = grp.items[0]?.key || `idx:${grpIdx}`;
    if (shouldInsertDivider(prevDividerTs, grp.firstTs)) {
      const divKey = `${roomSlotPrefix}div:${grpAnchorKey}`;
      const divText = formatDividerTime(grp.firstTs);
      const divTitle = formatFullDateTime(grp.firstTs);
      const divSig = `${timeZoneMode}|${divText}|${divTitle}`;
      const cachedDiv = prevSlots.get(divKey);
      let divider: HTMLElement;
      if (cachedDiv && cachedDiv.sig === divSig) {
        divider = cachedDiv.node;
      } else {
        divider = document.createElement("div");
        divider.className = "wx-time-divider";
        divider.textContent = divText;
        divider.title = divTitle;
      }
      nextSlots.set(divKey, { sig: divSig, node: divider });
      desiredNodes.push(divider);
      desiredSet.add(divider);
    }
    prevDividerTs = grp.lastTs;

    if (grp.items.length === 1 && grp.items[0].kind === "relay_notice") {
      const noticeItem = grp.items[0];
      const pillKey = `${roomSlotPrefix}notice:${noticeItem.key}`;
      const pillSig = `${timeZoneMode}|${noticeItem.title || ""}|${noticeItem.text || ""}|${noticeItem.meta || ""}|${noticeItem.tsMs || 0}`;
      const cachedPill = prevSlots.get(pillKey);
      let pill: HTMLElement;
      if (cachedPill && cachedPill.sig === pillSig) {
        pill = cachedPill.node;
      } else {
        pill = document.createElement("div");
        pill.className = "wx-relay-notice";
        const lbl = document.createElement("span");
        lbl.textContent = `⚡ ${noticeItem.title || noticeItem.text || "已自动 @ 唤醒"}`;
        pill.appendChild(lbl);
        if (noticeItem.meta.startsWith("swarm_merge:")) {
          const success = noticeItem.meta === "swarm_merge:merged";
          pill.classList.add("sw-merge-receipt",success ? "is-success" : "is-stopped");
          pill.setAttribute("role","status");
          lbl.textContent = (success ? "✓ " : "· ") + noticeItem.title;
          const detail = document.createElement("span");
          detail.className = "sw-merge-receipt-detail";
          detail.textContent = noticeItem.text;
          pill.appendChild(detail);
        } else if (noticeItem.meta === "checkpoint_failed") {
          const reason = String(noticeItem.text || "");
          const details = document.createElement("button");
          details.className = "wx-relay-notice-meta";
          details.textContent = /identity unknown|auto-detect email|user\.email/i.test(reason) ? "当时缺少 Git 提交身份" :
            /index\.lock|permission denied/i.test(reason) ? "Git 索引写入受阻" : "查看原因";
          details.title = reason;
          details.type = "button";
          details.style.cursor = "pointer";
          details.onclick = () => window.alert(reason || "当时未能创建快照。");
          pill.appendChild(details);
        } else if (noticeItem.meta) {
          const metaTag = document.createElement("span");
          metaTag.className = "wx-relay-notice-meta";
          metaTag.textContent = noticeItem.meta;
          pill.appendChild(metaTag);
        }
        const tm = document.createElement("span");
        tm.className = "wx-relay-notice-time";
        tm.textContent = formatTimeClock(noticeItem.tsMs);
        tm.title = formatFullDateTime(noticeItem.tsMs);
        pill.appendChild(tm);
      }
      nextSlots.set(pillKey, { sig: pillSig, node: pill });
      desiredNodes.push(pill);
      desiredSet.add(pill);
      continue;
    }

    const isRight = grp.sender === "panel";
    const personaKey = personaStyle === "anime" && isPersonaSender(grp.sender) ? grp.sender : null;
    const grpHasLive =
      grp.items.some((x) => Boolean(x.running)) ||
      (grpIdx === groups.length - 1 &&
        ((grp.sender === "antigravity" && agHealth.running) ||
          (grp.sender === "claude" && (claudeHealth.running || hasActiveClaudeTask)) ||
          (grp.sender === "codex" && Boolean(activeTurnId))));
    const grpUsage = resolveGroupUsage(grp, grpIdx, lastIdxByCodexTurn, lastIdxByTask, ctx);
    const codexTid = grp.sender === "codex" ? grp.turnId : "";
    const firstCodexIdx = codexTid ? firstIdxByCodexTurn.get(codexTid) : undefined;
    const lastCodexIdx = codexTid ? lastIdxByCodexTurn.get(codexTid) : undefined;
    const isCodexSplitTurn = Boolean(
      codexTid && firstCodexIdx !== undefined && lastCodexIdx !== undefined && firstCodexIdx !== lastCodexIdx
    );
    const turnKey = getGroupTurnKey(grp);
    const turnSegs = turnKey ? turnSegmentsByKey.get(turnKey) : undefined;
    const isSplitTurn = Boolean(turnSegs && turnSegs.length >= 2);
    const segPos = isSplitTurn && turnSegs ? turnSegs.indexOf(grpIdx) + 1 : 0;
    const segTotal = isSplitTurn && turnSegs ? turnSegs.length : 0;
    const originGrpIdx = isSplitTurn && turnSegs ? turnSegs[0] : grpIdx;
    const finalGrpIdx = isSplitTurn && turnSegs ? turnSegs[turnSegs.length - 1] : grpIdx;
    const activeTurnUsages = ctx ? ctx.turnUsages : turnUsageByTurnId;
    const codexOriginMs = codexTid
      ? (grpUsage?.usage.startedAtMs && grpUsage.usage.startedAtMs > 0 ? grpUsage.usage.startedAtMs : 0) ||
        (activeTurnUsages.get(codexTid)?.startedAtMs || 0) ||
        (ctx.isActiveRoom && telemetryData?.liveTurn?.turnId === codexTid && telemetryData.liveTurn.startedAtMs
          ? telemetryData.liveTurn.startedAtMs
          : 0) ||
        (firstCodexIdx !== undefined ? groups[firstCodexIdx]?.firstTs || grp.firstTs : grp.firstTs)
      : 0;
    const splitOriginMs = codexOriginMs || groups[originGrpIdx]?.firstTs || grp.firstTs;
    const modelInfo = resolveGroupModelInfo(grp, grpUsage, ctx);
    const isLiveGroup = Boolean(grpUsage?.isLive || grp.items.some((i) => i.running));
    const modelTag = resolveSenderModelTag(grp.sender, modelInfo, isLiveGroup, ctx);
    const segDurSec = (isCodexSplitTurn || isSplitTurn) && finalGrpIdx !== grpIdx
      ? Math.floor(Math.max(0, grp.lastTs - grp.firstTs) / 1000)
      : 0;
    const usageSig = grpUsage ? JSON.stringify(grpUsage) : "";
    const rowSlotKey = `${roomSlotPrefix}grp:${grpAnchorKey}`;
    const itemsSig = grp.items
      .map((it) => {
        const tid = it.taskId || "";
        return `${feedItemDigest(it)}:${it.title || ""}:${it.optimistic ? 1 : 0}:${it.localImages?.length || 0}:${tid && dispatchedTaskIds.has(tid) ? 1 : 0}:${tid && approvedTaskIds.has(tid) ? 1 : 0}`;
      })
      .join(";");
    const handoffSig = (grp.sender === "dot" || grp.sender === "gemini") ? `${collabTarget}:${collabPipelineMode}` : "";
    const rowSlotSig = `${mode}|${timeZoneMode}|${personaStyle}|${personaWatermark ? 1 : 0}|${grp.sender}|${grp.senderName}|${grp.firstTs}|${grp.lastTs}|${grpHasLive ? 1 : 0}|${modelTag}|${modelInfo.model || ""}|${modelInfo.effort || ""}|${isSplitTurn ? `${turnKey}:${segPos}/${segTotal}:${splitOriginMs}` : ""}|${usageSig}|${segDurSec}|${handoffSig}|${itemsSig}`;

    const cachedRow = prevSlots.get(rowSlotKey);
    if (cachedRow && cachedRow.sig === rowSlotSig) {
      nextSlots.set(rowSlotKey, cachedRow);
      desiredNodes.push(cachedRow.node);
      desiredSet.add(cachedRow.node);
      continue;
    }

    const row = document.createElement("div");
    row.className = `wx-row ${isRight ? "right" : "left"}`;

    const avatar = document.createElement(personaKey ? "button" : "div");
    const baseTip =
      grp.sender === "codex"
        ? effectiveCodexTooltip()
        : grp.sender === "antigravity"
          ? effectiveAgTooltip()
          : grp.sender === "claude"
            ? effectiveClaudeTooltip()
            : grp.senderName;
    if (personaKey && avatar instanceof HTMLButtonElement) {
      avatar.type = "button";
      avatar.dataset.dialogTrigger = JSON.stringify([ctx.roomId, "feed", grp.items[0].key]);
      avatar.setAttribute("aria-haspopup", "dialog");
      avatar.className = `wx-avatar persona-img ${personaKey}${grpHasLive ? " is-live" : ""}`;
      const img = document.createElement("img");
      img.src = PERSONA_ASSETS[personaKey].avatar;
      img.alt = PERSONA_ASSETS[personaKey].name;
      avatar.appendChild(img);
      avatar.title = `${baseTip} · 点击查看角色立绘与三视图设定图`;
      avatar.onclick = () => openPersonaModal(personaKey, avatar);
    } else if (grp.sender === "dot") {
      avatar.className = `wx-avatar dot${grpHasLive ? " is-live" : ""}`;
      avatar.appendChild(createDotCloudSvg());
      avatar.title = "OpenAI Dot · 云端常驻智能体 (MCP Events)";
    } else if (grp.sender === "gemini") {
      avatar.className = `wx-avatar gemini${grpHasLive ? " is-live" : ""}`;
      avatar.appendChild(createGeminiStarSvg());
      avatar.title = "Gemini · 网页端直连 (CDP)";
    } else {
      avatar.className = `wx-avatar ${grp.sender}`;
      avatar.textContent = avatarLabel(grp.sender);
      avatar.title = baseTip;
    }
    row.appendChild(avatar);

    const col = document.createElement("div");
    col.className = "wx-col";

    const metaRow = document.createElement("div");
    metaRow.className = "wx-meta";
    if (personaStyle === "anime" && isPersonaSender(grp.sender)) {
      const motif = document.createElement("span");
      motif.className = `wx-motif ${grp.sender}`;
      motif.textContent = grp.sender === "antigravity" ? "✦" : grp.sender === "claude" ? "✳" : "❖";
      motif.setAttribute("aria-hidden", "true");
      metaRow.appendChild(motif);
    } else if (grp.sender === "dot") {
      const motif = document.createElement("span");
      motif.className = "wx-motif dot";
      motif.textContent = "☁";
      motif.setAttribute("aria-hidden", "true");
      metaRow.appendChild(motif);
    }
    const nameSpan = document.createElement("span");
    nameSpan.className = "wx-name";
    nameSpan.textContent = grp.senderName;
    if (grp.sender === "codex") nameSpan.title = effectiveCodexTooltip();
    else if (grp.sender === "antigravity") nameSpan.title = effectiveAgTooltip();
    else if (grp.sender === "claude") nameSpan.title = effectiveClaudeTooltip();
    else if (grp.sender === "dot") nameSpan.title = "OpenAI Dot · 云端常驻智能体";
    metaRow.appendChild(nameSpan);
    if (grp.sender === "dot") {
      const isPush = grp.items.some((i) => i.meta === "push" || /主动推送/.test(i.title || ""));
      const dotBadge = document.createElement("span");
      dotBadge.className = `wx-model-badge dot${isPush ? " is-push" : ""}`;
      dotBadge.textContent = isPush ? "主动推送" : "云端常驻";
      metaRow.appendChild(dotBadge);
    }

    if (isSplitTurn && turnKey) {
      row.dataset.turnKey = turnKey;
      row.dataset.segIdx = String(segPos);
      row.dataset.turnSender = grp.sender;
    }

    if (modelTag) {
      const mBadge = document.createElement("span");
      mBadge.className = `wx-model-badge ${grp.sender}`;
      mBadge.textContent = modelTag;
      mBadge.title = modelInfo.model
        ? `本轮实际模型: ${modelInfo.model}${modelInfo.effort ? ` · 推理强度: ${modelInfo.effort}` : ""}`
        : grp.sender === "codex"
          ? effectiveCodexTooltip()
          : grp.sender === "antigravity"
            ? effectiveAgTooltip()
            : effectiveClaudeTooltip();
      metaRow.appendChild(mBadge);
    }

    if (isSplitTurn && turnKey && segPos >= 1) {
      const isOriginSeg = segPos === 1;
      const contBtn = document.createElement("button");
      contBtn.type = "button";
      contBtn.className = `wx-cont-badge ${grp.sender}${isOriginSeg ? " is-origin" : ""}`;
      contBtn.textContent = isOriginSeg ? `第 1/${segTotal} 段 ↓` : `↳ 第 ${segPos}/${segTotal} 段 ↑`;
      const originSnippet = getTurnOriginSnippet(originGrpIdx);
      const originTimeStr = formatFullDateTime(splitOriginMs);
      contBtn.title = isOriginSeg
        ? `同一轮 ${grp.senderName} 任务（${originTimeStr} 启动，共 ${segTotal} 段）${originSnippet ? `\n起点摘要：${originSnippet}` : ""}\n点击跳转至最终段（第 ${segTotal}/${segTotal} 段），悬停联动高亮整轮`
        : `续自 ${originTimeStr} 启动的同一轮 ${grp.senderName} 任务（第 ${segPos}/${segTotal} 段）${originSnippet ? `\n起点摘要：${originSnippet}` : ""}\n点击跳回第 1 段起点，悬停联动高亮整轮`;
      contBtn.onmouseenter = () => setTurnHoverHighlight(turnKey, true);
      contBtn.onmouseleave = () => setTurnHoverHighlight(turnKey, false);
      contBtn.onclick = (ev) => {
        ev.stopPropagation();
        jumpToTurnSegment(turnKey, isOriginSeg ? segTotal : 1);
      };
      metaRow.appendChild(contBtn);
    }

    if (grpUsage) {
      const { usage, isLive } = grpUsage;
      const prefix = usage.estimated ? "~" : "";
      const staticParts: string[] = [];
      if (usage.totalTokens > 0) {
        staticParts.push(`${prefix}${formatCompactTokens(usage.totalTokens)} tok`);
      }
      if (usage.tokPerSec > 0) {
        staticParts.push(`${prefix}${usage.tokPerSec.toFixed(1)} tok/s`);
      }
      const liveStartMs = isLive ? (usage.startedAtMs && usage.startedAtMs > 0 ? usage.startedAtMs : grp.firstTs) : 0;
      const doneDurText = !isLive && usage.durationMs && usage.durationMs > 0 ? formatDurationMs(usage.durationMs) : "";

      if (staticParts.length > 0 || liveStartMs > 0 || doneDurText) {
        const tokBadge = document.createElement("span");
        tokBadge.className = isLive ? "wx-tok-badge live" : "wx-tok-badge";
        const splitTip = isSplitTurn && splitOriginMs > 0
          ? ` · 注：该轮共拆分为 ${segTotal} 段，此项为自 ${formatTimeClock(splitOriginMs)} 起的整轮累计用量与总耗时`
          : "";
        tokBadge.title = `${formatTurnUsageTooltip(usage)}${splitTip}`;

        if (isSplitTurn) {
          tokBadge.appendChild(document.createTextNode("整轮 "));
        }
        if (staticParts.length > 0) {
          tokBadge.appendChild(document.createTextNode(staticParts.join(" · ")));
        }
        if (liveStartMs > 0) {
          if (staticParts.length > 0) {
            tokBadge.appendChild(document.createTextNode(" · "));
          }
          const durSpan = document.createElement("span");
          durSpan.className = "wx-live-dur";
          durSpan.dataset.liveStartMs = String(liveStartMs);
          durSpan.textContent = formatElapsedDuration(Math.max(0, (Date.now() - liveStartMs) / 1000));
          tokBadge.appendChild(durSpan);
        } else if (doneDurText) {
          tokBadge.appendChild(document.createTextNode(staticParts.length > 0 ? ` · ${doneDurText}` : doneDurText));
        }
        metaRow.appendChild(tokBadge);
      }
    } else if ((isCodexSplitTurn || isSplitTurn) && finalGrpIdx !== grpIdx) {
      const segDurMs = Math.max(0, grp.lastTs - grp.firstTs);
      if (segDurMs >= 1000) {
        const segBadge = document.createElement("span");
        segBadge.className = "wx-tok-badge";
        segBadge.textContent = `本段 ${formatDurationMs(segDurMs)}`;
        segBadge.title = `该轮 ${grp.senderName} 任务在此期间被穿插分段，整轮累计 Token 与总耗时汇总在下方第 ${segTotal}/${segTotal} 段`;
        metaRow.appendChild(segBadge);
      }
    }

    const timeSpan = document.createElement("span");
    timeSpan.className = "wx-time";
    timeSpan.textContent = formatTimeClock(grp.firstTs);
    timeSpan.title = formatFullDateTime(grp.firstTs);
    metaRow.appendChild(timeSpan);

    col.appendChild(metaRow);

    let stepBuffer: FeedItem[] = [];
    const flushSteps = () => {
      if (!stepBuffer.length) return;
      col.appendChild(buildStepGroupEl(stepBuffer));
      stepBuffer = [];
    };

    for (const item of grp.items) {
      if (item.sender === "dot" && item.kind === "reasoning") {
        flushSteps();
        col.appendChild(buildDotProgressCard(item, ctx.roomId || collabRoomId));
      } else if (item.kind === "tool" || item.kind === "reasoning") {
        stepBuffer.push(item);
      } else if (item.kind === "approval_gate") {
        flushSteps();
        col.appendChild(buildApprovalGateCard(item, ctx.roomId || collabRoomId));
      } else {
        flushSteps();
        const bubble = document.createElement("div");
        bubble.className = `wx-bubble ${item.kind === "error" ? "error" : item.sender}${item.optimistic ? " is-optimistic" : ""}`;
        if (
          personaStyle === "anime" &&
          personaWatermark &&
          item.kind !== "error" &&
          isPersonaSender(item.sender) &&
          (item.text || "").length >= 18
        ) {
          const wmImg = document.createElement("img");
          wmImg.className = "wx-bubble-watermark";
          wmImg.src = PERSONA_ASSETS[item.sender].stand;
          wmImg.alt = "";
          wmImg.setAttribute("aria-hidden", "true");
          bubble.appendChild(wmImg);
        }
        const mdRes = renderMarkdown(item.text || "(等待输出...)", `${ctx.roomId}:${item.key}`, item.kind === "user");
        if (item.localImages && item.localImages.length) {
          const localShelf = document.createElement("div");
          localShelf.className = "md-img-shelf";
          for (const li of item.localImages) {
            const card = document.createElement("div");
            card.className = "md-img-card";
            const body = document.createElement("div");
            body.className = "md-img-body";
            const img = document.createElement("img");
            img.className = "md-img-preview";
            img.src = li.dataUrl;
            img.alt = li.name;
            img.title = `${li.name}（点击放大查看）`;
            img.onclick = () =>
              openImageLightbox(li.name, "", {
                dataUrl: li.dataUrl,
                width: li.width,
                height: li.height,
                sizeBytes: li.sizeBytes,
                name: li.name,
              });
            body.appendChild(img);
            card.appendChild(body);
            localShelf.appendChild(card);
          }
          mdRes.root.appendChild(localShelf);
        }
        bubble.appendChild(mdRes.root);
        const foot = document.createElement("div");
        foot.className = "wx-bubble-foot";
        const footLeft = document.createElement("div");
        footLeft.className = "wx-bubble-foot-left";
        mdRes.bindFooterToggle(footLeft);
        if (item.kind === "assistant" && (item.sender === "dot" || item.sender === "gemini") && mode !== "rollout") {
          const handoffBtn = document.createElement("button");
          handoffBtn.type = "button";
          handoffBtn.className = "wx-bubble-handoff-btn";
          const srcLabel = item.sender === "dot" ? "Dot" : "Gemini";
          handoffBtn.textContent = "⚡ 交给总指挥审阅";
          handoffBtn.title = `将 ${srcLabel} 的这条回复一键转交给当前频道指挥端审阅/拍板`;
          handoffBtn.onclick = async () => {
            handoffBtn.disabled = true;
            handoffBtn.textContent = "转交中…";
            const snippet = (item.text || "").trim().slice(0, 3600);
            const handoffPrompt = `请审阅并拍板 ${srcLabel} 刚刚在频道中的回复：\n\n${snippet}`;
            try {
              await requestCommanderReview(ctx.roomId || collabRoomId, handoffPrompt);
              showTransientHint(`已将 ${srcLabel} 回复交给指挥端审阅`, 2400);
              handoffBtn.textContent = "✓ 已转交";
              void pollCollabOnce(false);
            } catch (err) {
              showTransientHint(`转交失败：${String(err)}`, 3200);
              handoffBtn.disabled = false;
              handoffBtn.textContent = "⚡ 交给总指挥审阅";
            }
          };
          footLeft.appendChild(handoffBtn);
        }
        if (
          typeof item.seq === "number" &&
          item.seq > 0 &&
          mode !== "rollout" &&
          (item.kind === "user" || item.kind === "assistant")
        ) {
          const rewindBtn = document.createElement("button");
          rewindBtn.type = "button";
          rewindBtn.className = "wx-bubble-rewind-btn";
          rewindBtn.textContent = "↩ 回退";
          rewindBtn.title = "仅回退对话记录到这条消息（保留磁盘文件；如需还原文件请打开右侧「变更」时光机）";
          rewindBtn.onclick = async () => {
            const roomId = ctx.roomId || collabRoomId;
            const generation = roomSelectionGeneration;
            if (roomId !== collabRoomId) {
              showTransientHint("请先切换到此频道后再回退对话", 3000);
              return;
            }
            const ok = window.confirm(`回退当前频道到消息 #${item.seq}，删除之后的协同记录？\n当前文件会保留。回退会取消待派任务并断开旧模型会话，外部 IDE 和 CLI 仍保留各自的原始记录。\n任务运行时会拦截回退。如需同时还原文件，请使用「变更」里的时光机快照。`);
            if (!ok) return;
            rewindBtn.disabled = true;
            try {
              const res = await callTool("collab_set_pipeline", {
                action: "checkpoint_rollback",
                roomId,
                toSeq: item.seq,
                restoreFiles: false,
              });
              if (!isCurrentRoom(roomId, generation)) return;
              if (res.ok !== true) {
                showTransientHint(`回退失败：${String(res.error || "")}`, 3000);
              } else {
                showTransientHint("✓ 已回退对话至此节点（文件已保留）", 2400);
                await pollCollabOnce(true);
              }
            } catch (err) {
              if (isCurrentRoom(roomId, generation)) showTransientHint(`回退失败：${String(err)}`, 3000);
            } finally {
              rewindBtn.disabled = false;
            }
          };
          footLeft.appendChild(rewindBtn);
        }
        foot.appendChild(footLeft);
        if (item.optimistic) {
          const optTag = document.createElement("span");
          optTag.className = "wx-optimistic-tag";
          optTag.textContent = "发送中…";
          foot.appendChild(optTag);
        }
        const itemTime = document.createElement("span");
        itemTime.className = "wx-item-time";
        itemTime.textContent = formatTimeClock(item.tsMs);
        itemTime.title = formatFullDateTime(item.tsMs);
        foot.appendChild(itemTime);
        bubble.appendChild(foot);
        col.appendChild(bubble);
      }
    }
    flushSteps();

    row.appendChild(col);
    nextSlots.set(rowSlotKey, { sig: rowSlotSig, node: row });
    desiredNodes.push(row);
    desiredSet.add(row);
  }

  // Reconcile containerEl children in-place: zero DOM mutations for unchanged historical rows!
  // Classify each new row once. Retain an exact tail for the initial scroll
  // to bottom. Never change a mounted row's layout mode as new replies arrive.
  let recent = 0;
  for (let i = desiredNodes.length - 1; i >= 0; i--) {
    const node = desiredNodes[i];
    if (!node.classList.contains("wx-row")) continue;
    if (++recent > 11 && !node.parentNode) node.classList.add("wx-history-row");
  }
  feedDomSlotCache.set(containerEl, nextSlots);
  let child = containerEl.firstChild;
  while (child) {
    const next = child.nextSibling;
    if (!desiredSet.has(child)) {
      containerEl.removeChild(child);
    }
    child = next;
  }
  for (let i = 0; i < desiredNodes.length; i++) {
    const node = desiredNodes[i];
    const current = containerEl.children[i];
    if (current !== node) {
      containerEl.insertBefore(node, current || null);
    }
  }
}

// ===== Multi-Conversation Tab Bar & Wide Split-Screen Engine (v2.1.0) =====

function getOrCreatePaneCache(roomId: string): RoomPaneCache {
  let c = paneCaches.get(roomId);
  if (!c) {
    const r = rooms.find((x) => x.id === roomId);
    c = {
      roomId,
      roomMeta: r ? { ...r } : { id: roomId },
      codexThreadId: r?.codexThreadId || "",
      bindingGeneration: 0,
      historyLoadedThreadId: "",
      collabItems: [],
      collabItemIndex: new Map<string, number>(),
      collabLastSeq: 0,
      ideItems: [],
      bridgeItems: [],
      bridgeItemIndex: new Map<string, number>(),
      liveCodexItems: [],
      liveCodexIndex: new Map<string, number>(),
      liveAgItems: [],
      liveClaudeItems: [],
      liveDotItems: [],
      liveGeminiItems: [],
      taskTokenMap: {},
      turnUsageByTurnId: new Map<string, TurnUsage>(),
      codexTurnModels: {},
      threadMeta: {},
      lastDigest: "",
      autoScroll: true,
    };
    paneCaches.set(roomId, c);
  }
  return c;
}

function syncActiveRoomToCache(): void {
  if (!collabRoomId) return;
  const c = getOrCreatePaneCache(collabRoomId);
  setPaneThread(c, collabCodexThreadId);
  if (collabCodexThreadId && bridgeItems.length > 0) {
    c.historyLoadedThreadId = collabCodexThreadId;
  }
  c.collabItems = collabItems;
  c.collabItemIndex = collabItemIndex;
  c.collabLastSeq = collabLastSeq;
  c.ideItems = ideItems;
  c.bridgeItems = bridgeItems;
  c.bridgeItemIndex = bridgeItemIndex;
  c.liveCodexItems = collabLiveCodexItems;
  c.liveCodexIndex = collabLiveCodexIndex;
  c.liveAgItems = collabLiveAgItems;
  c.liveClaudeItems = collabLiveClaudeItems;
  c.liveDotItems = collabLiveDotItems;
  c.liveGeminiItems = collabLiveGeminiItems;
  c.taskTokenMap = taskTokenMap;
  c.turnUsageByTurnId = turnUsageByTurnId;
  c.codexTurnModels = codexTurnModels;
  c.threadMeta = currentThreadMeta;
  c.roomMeta = {
    ...(c.roomMeta || {}),
    id: collabRoomId,
    agEngine,
    agIdeConversationId,
    agModel,
    agEffort,
    codexModel,
    codexEffort,
    claudeModel,
    claudeEffort,
    codexThreadId: collabCodexThreadId,
  };
}

function restoreRoomFromCache(roomId: string): boolean {
  const c = paneCaches.get(roomId);
  if (!c) {
    collabItems = [];
    collabItemIndex = new Map<string, number>();
    collabLastSeq = 0;
    ideItems = [];
    bridgeItems = [];
    bridgeItemIndex = new Map<string, number>();
    collabLiveCodexItems = [];
    collabLiveCodexIndex = new Map<string, number>();
    collabLiveAgItems = [];
    collabLiveClaudeItems = [];
    collabLiveDotItems = [];
    collabLiveGeminiItems = [];
    taskTokenMap = {};
    turnUsageByTurnId = new Map<string, TurnUsage>();
    codexTurnModels = {};
    currentThreadMeta = {};
    return false;
  }
  collabItems = c.collabItems;
  collabItemIndex = c.collabItemIndex;
  // Never trust a non-zero cursor when cached collabItems is empty (prevents missing history on tab switch)
  collabLastSeq = c.collabItems.length > 0 ? c.collabLastSeq : 0;
  ideItems = c.ideItems;
  bridgeItems = c.bridgeItems;
  bridgeItemIndex = c.bridgeItemIndex;
  collabLiveCodexItems = c.liveCodexItems;
  collabLiveCodexIndex = c.liveCodexIndex;
  collabLiveAgItems = c.liveAgItems;
  collabLiveClaudeItems = c.liveClaudeItems;
  collabLiveDotItems = c.liveDotItems || [];
  collabLiveGeminiItems = c.liveGeminiItems || [];
  taskTokenMap = c.taskTokenMap;
  turnUsageByTurnId = c.turnUsageByTurnId;
  codexTurnModels = c.codexTurnModels;
  currentThreadMeta = c.threadMeta;
  setBoundCodexThread(c.codexThreadId);
  setSelectedThread(c.codexThreadId);
  return c.collabItems.length > 0 && c.collabLastSeq > 0;
}

function getOpenRooms(): RoomSummary[] {
  const open = rooms.filter((r) => r.tabOpen !== false);
  if (open.length) return open;
  if (rooms.length) return [rooms[0]];
  return [{ id: collabRoomId || "default", name: "默认协同频道", tabOpen: true }];
}

function getEffectiveSplitCount(requested = desiredSplitCount): 1 | 2 | 3 {
  if (mode === "rollout") return 1;
  if (requested === 1) return 1;
  if (shellLayout === "landscape") {
    const rail = isRailCollapsed() ? railCollapsedWidth : shellWidths[shellTier].rail;
    const centerAvail = paneWidthPx - rail - dockCollapsedWidth;
    if (centerAvail < 800) return 1;
    return requested === 3 && centerAvail >= 1140 ? 3 : 2;
  }
  if (paneWidthPx <= 720) return 1;
  if (shellLayout === "short" || paneWidthPx <= 960) return 2;
  return requested;
}

function getVisibleRoomIds(): string[] {
  const eff = getEffectiveSplitCount();
  if (eff >= 2) {
    ensureSplitRoomIds(eff);
    return splitRoomIds.slice(0, eff).filter((id) => id && id !== "__empty__");
  }
  return [collabRoomId];
}

function markVisibleRoomsSeen(): void {
  const visible = getVisibleRoomIds();
  for (const rid of visible) {
    const st = roomStatuses[rid];
    if (st && st.latestSeq > (seenRoomSeqs[rid] || 0)) {
      seenRoomSeqs[rid] = st.latestSeq;
    }
  }
}

function ensureSplitRoomIds(count: number): void {
  const validRoomIds = new Set(rooms.map((r) => r.id));
  const openRooms = getOpenRooms();
  // Filter out deleted rooms and deduplicate
  const cleaned: string[] = [];
  for (const id of splitRoomIds) {
    if (id === "__empty__") continue;
    if (validRoomIds.size && !validRoomIds.has(id)) continue;
    if (!cleaned.includes(id)) cleaned.push(id);
  }
  // Ensure active collabRoomId is present
  if (collabRoomId && !cleaned.includes(collabRoomId)) {
    cleaned.unshift(collabRoomId);
  }
  // Fill remaining slots from other open rooms first, then hidden rooms
  for (const r of openRooms) {
    if (cleaned.length >= count) break;
    if (!cleaned.includes(r.id)) cleaned.push(r.id);
  }
  for (const r of rooms) {
    if (cleaned.length >= count) break;
    if (!cleaned.includes(r.id)) cleaned.push(r.id);
  }
  while (cleaned.length < count) {
    cleaned.push("__empty__");
  }
  setSplitRoomIds(cleaned.slice(0, count));
}

function getRoomDotState(rid: string): { cls: string; tip: string } {
  const st = roomStatuses[rid];
  const swarm = swarmRoomSignals.get(rid);
  const tips: string[] = [];
  if (st?.pendingApproval) tips.push("有待确认审批");
  if (st?.pendingIdeWake) tips.push("有待唤醒的 IDE 对话（防串台保护，点击查看）");
  if (st?.running) {
    const who = st.runningAgents.length ? st.runningAgents.join(" / ") : "AI";
    tips.push(`运行中 (${who})`);
  }
  if (swarm?.working.length) tips.push("蜂群运行中 · " + swarm.working.map(m => "@" + m.name).join("、"));
  if (swarm?.warnings.length) tips.push("蜂群告警 · " + swarm.warnings.map(m => "@" + m.name).join("、"));
  if (st?.pending) tips.push("有任务排队待领取");
  if (tips.length) {
    const cls = st?.pendingApproval ? "approval" : st?.running || swarm?.working.length ? "running"
      : st?.pendingIdeWake || swarm?.warnings.length ? "warn" : "pending";
    return { cls, tip: tips.join("\n") };
  }
  const visible = getVisibleRoomIds();
  if (st && !visible.includes(rid) && st.latestSeq > (seenRoomSeqs[rid] || 0)) {
    return { cls: "unread", tip: "有未读新消息" };
  }
  return { cls: "idle", tip: "空闲" };
}

function renderTabBar(): void {
  if (mode === "rollout") {
    toggleTabAddPopover(false);
    els.tabStrip.classList.add("hidden");
    return;
  }
  els.tabStrip.classList.toggle("hidden", false);
  const openRooms = getOpenRooms();
  const effSplit = getEffectiveSplitCount();
  const visibleSet = new Set(getVisibleRoomIds());

  // Update split toggle button state
  els.splitToggleBtn.classList.toggle("active", desiredSplitCount > 1);
  syncLabel(els.splitToggleLabel, effSplit >= 2 ? `${effSplit} 栏` : desiredSplitCount > 1 ? "分屏 (窄)" : "分屏");
  syncTooltip(els.splitToggleBtn, getEffectiveSplitCount(2) === 1
    ? "中间列空间不足，拉宽窗口即可展开预设分屏"
    : `切换多栏分屏视图（当前 ${effSplit} 栏，最多 ${getEffectiveSplitCount(3)} 栏）`);
  updateTabAddPopoverHeight();

  // Skip rebuilding DOM if inline rename input is active inside tabList
  if (renamingTabRoomId && els.tabList.querySelector(".tab-rename-input")) {
    return;
  }

  const tabs = openRooms.map((r) => {
    const isActive = r.id === collabRoomId;
    const status = roomStatuses[r.id];
    const swarm = swarmRoomSignals.get(r.id);
    return {
      id: r.id,
      name: r.name || r.id,
      isActive,
      isInSplit: effSplit >= 2 && visibleSet.has(r.id) && !isActive,
      dotState: getRoomDotState(r.id),
      swarmRunning: Boolean(swarm?.working.length),
      startedAtMs: swarm?.start || (status?.running ? status.activeStartedAtMs : null),
    };
  });
  const allowRename = shellLayout !== "landscape" || !isRailCollapsed();
  const key = JSON.stringify([timeZoneMode, allowRename, renamingTabRoomId, tabs]);
  if (key === renderedTabBarKey) return;
  renderedTabBarKey = key;

  const focused = document.activeElement;
  const focusedRoomId = els.tabList.contains(focused)
    ? focused?.closest<HTMLElement>(".room-tab")?.dataset.roomId
    : undefined;
  const prevScrollLeft = els.tabList.scrollLeft;
  const prevScrollTop = els.tabList.scrollTop;
  els.tabList.innerHTML = "";
  const canCloseTab = tabs.length > 1;

  for (const r of tabs) {
    const { isActive, isInSplit, dotState, startedAtMs } = r;
    const tab = document.createElement("div");
    tab.className = `room-tab${isActive ? " active" : ""}${isInSplit ? " in-split" : ""}`;
    tab.dataset.roomId = r.id;
    tab.classList.toggle("swarm-running", r.swarmRunning);
    const dot = document.createElement("span");
    dot.className = `tab-dot ${dotState.cls}`;
    dot.setAttribute("aria-hidden", "true");

    let tabContent: HTMLElement = tab;
    if (renamingTabRoomId === r.id) {
      tab.appendChild(dot);
      const inp = document.createElement("input");
      inp.type = "text";
      inp.className = "tab-rename-input";
      inp.value = r.name;
      inp.setAttribute("aria-label", "标签页名称");
      let committed = false;
      const finishRename = async (save: boolean) => {
        if (committed) return;
        committed = true;
        const val = inp.value.trim();
        renamingTabRoomId = "";
        if (save && val && val !== r.name) {
          try {
            const res = await callTool("collab_set_pipeline", {
              action: "rename_room",
              roomId: r.id,
              roomName: val,
            });
            if (Array.isArray(res.rooms)) rooms = res.rooms as RoomSummary[];
            populateRoomSelect();
            updateRouteChip();
            showTransientHint("已重命名对话标签", 1800);
          } catch (err) {
            showTransientHint(`重命名失败: ${String(err)}`, 3500);
          }
        }
        renderTabBar();
        if (getEffectiveSplitCount() >= 2) renderSplitPanes(true);
      };
      inp.onclick = (ev) => ev.stopPropagation();
      inp.onkeydown = (ev) => {
        if (ev.key === "Enter") {
          ev.preventDefault();
          void finishRename(true);
        } else if (ev.key === "Escape") {
          ev.preventDefault();
          void finishRename(false);
        }
      };
      inp.onblur = () => void finishRename(true);
      tab.appendChild(inp);
      window.setTimeout(() => {
        inp.focus();
        inp.select();
      }, 0);
    } else {
      const select = document.createElement("button");
      select.type = "button";
      select.className = "tab-select";
      select.setAttribute("role", "tab");
      select.setAttribute("aria-selected", String(isActive));
      select.setAttribute("aria-label", r.name);
      select.title = `${r.name} · ${dotState.tip}${allowRename ? "（双击改名）" : ""}`;
      select.appendChild(dot);
      select.onkeydown = (ev) => {
        if (!["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End"].includes(ev.key)) return;
        if ((ev.key === "ArrowUp" || ev.key === "ArrowDown") && shellLayout !== "landscape") return;
        const buttons = [...els.tabList.querySelectorAll<HTMLButtonElement>(".tab-select")];
        const index = buttons.indexOf(select);
        const offset = ev.key === "ArrowLeft" || ev.key === "ArrowUp" ? -1 : 1;
        const next = ev.key === "Home" ? 0 : ev.key === "End" ? buttons.length - 1
          : (index + offset + buttons.length) % buttons.length;
        ev.preventDefault();
        buttons[next]?.focus();
      };
      const title = document.createElement("span");
      title.className = "tab-title";
      title.textContent = r.name;
      const startRename = (ev: MouseEvent) => {
        ev.stopPropagation();
        if (shellLayout === "landscape" && isRailCollapsed()) return;
        renamingTabRoomId = r.id;
        renderTabBar();
      };
      title.ondblclick = startRename;
      const shortTitle = document.createElement("span");
      shortTitle.className = "tab-short-title";
      shortTitle.textContent = Array.from(r.name).slice(0, 2).join("");
      shortTitle.setAttribute("aria-hidden", "true");
      select.append(title, shortTitle);
      tab.appendChild(select);
      tabContent = select;
    }

    if (startedAtMs && startedAtMs > 0) {
      const tSpan = document.createElement("span");
      tSpan.className = `tab-timer wx-live-dur${r.swarmRunning ? " sw-mem-time" : ""}`;
      tSpan.dataset.liveStartMs = String(startedAtMs);
      tSpan.textContent = r.swarmRunning ? swarmElapsed(Date.now() - startedAtMs)
        : formatElapsedDuration(Math.max(0, (Date.now() - startedAtMs) / 1000));
      tSpan.title = `${r.swarmRunning ? "蜂群" : "对话"}运行时间（起始于 ${formatFullDateTime(startedAtMs)}）`;
      tabContent.appendChild(tSpan);
    }

    if (isInSplit) {
      const sp = document.createElement("span");
      sp.className = "tab-split-tag";
      sp.textContent = "分屏";
      tabContent.appendChild(sp);
    }

    if (canCloseTab) {
      const closeBtn = document.createElement("button");
      closeBtn.type = "button";
      closeBtn.className = "tab-close-btn";
      closeBtn.textContent = "×";
      closeBtn.setAttribute("aria-label", `收起标签页 ${r.name}`);
      closeBtn.title = "收起此标签页（保留历史记录，点 + 可重新打开）";
      closeBtn.onclick = (ev) => {
        ev.stopPropagation();
        void hideRoomTab(r.id);
      };
      tab.appendChild(closeBtn);
    }

    tab.onclick = () => {
      if (renamingTabRoomId === r.id) return;
      if (getEffectiveSplitCount() >= 2 && !splitRoomIds.includes(r.id)) {
        const curIdx = splitRoomIds.indexOf(collabRoomId);
        if (curIdx !== -1) {
          setSplitSlot(curIdx, r.id);
        } else if (splitRoomIds.length) {
          setSplitSlot(0, r.id);
        }
      }
      void switchRoom(r.id);
    };

    els.tabList.appendChild(tab);
  }

  if (focusedRoomId && !renamingTabRoomId) {
    const replacement = els.tabList.querySelector(`.room-tab[data-room-id="${CSS.escape(focusedRoomId)}"]`);
    const control = focused?.classList.contains("tab-close-btn") ? ".tab-close-btn" : ".tab-select";
    const restored = replacement?.querySelector<HTMLElement>(control) ||
      els.tabList.querySelector<HTMLElement>('.tab-select[aria-selected="true"]') || els.tabAddBtn;
    restored.focus({ preventScroll: true });
  }
  window.requestAnimationFrame(() => {
    if (key !== renderedTabBarKey) return;
    if (prevScrollLeft) els.tabList.scrollLeft = prevScrollLeft;
    if (prevScrollTop) els.tabList.scrollTop = prevScrollTop;
    const activeTabEl = els.tabList.querySelector<HTMLElement>(".room-tab.active");
    if (activeTabEl && activeTabEl.dataset.roomId !== lastScrolledTabRoomId) {
      lastScrolledTabRoomId = activeTabEl.dataset.roomId || "";
      activeTabEl.scrollIntoView({ inline: "nearest", block: "nearest" });
    }
    updateTabScrollControls();
  });
}

let lastScrolledTabRoomId = "";

function updateTabScrollControls(): void {
  const list = els.tabList;
  const overflow = shellLayout !== "landscape" && list.scrollWidth > list.clientWidth + 2;
  els.tabScrollLeftBtn.classList.toggle("hidden", !overflow);
  els.tabScrollRightBtn.classList.toggle("hidden", !overflow);
  if (!overflow) return;
  const atLeft = list.scrollLeft <= 1;
  const atRight = list.scrollLeft + list.clientWidth >= list.scrollWidth - 2;
  els.tabScrollLeftBtn.disabled = atLeft;
  els.tabScrollRightBtn.disabled = atRight;
}

function initTabStripScroll(): void {
  const list = els.tabList;
  const scrollByStep = (dir: -1 | 1) => {
    const step = Math.max(140, Math.round(list.clientWidth * 0.65));
    list.scrollBy({ left: dir * step, behavior: "smooth" });
  };
  els.tabScrollLeftBtn.onclick = () => scrollByStep(-1);
  els.tabScrollRightBtn.onclick = () => scrollByStep(1);

  list.addEventListener(
    "wheel",
    (ev: WheelEvent) => {
      if (shellLayout === "landscape") return;
      if (list.scrollWidth <= list.clientWidth + 2) return;
      const delta = Math.abs(ev.deltaY) >= Math.abs(ev.deltaX) ? ev.deltaY : ev.deltaX;
      if (delta === 0) return;
      ev.preventDefault();
      list.scrollLeft += delta;
      updateTabScrollControls();
    },
    { passive: false }
  );

  list.addEventListener("scroll", () => updateTabScrollControls(), { passive: true });
  if (typeof ResizeObserver !== "undefined") {
    const ro = new ResizeObserver(() => updateTabScrollControls());
    ro.observe(list);
    ro.observe(els.tabStrip);
  }
  window.addEventListener("resize", () => updateTabScrollControls());
}

function updateTabAddPopoverHeight(): void {
  if (els.tabAddPopover.classList.contains("hidden")) return;
  const shell = els.appShell.getBoundingClientRect();
  const left = Math.max(0, shell.left) + 8;
  const right = Math.min(window.innerWidth, shell.right) - 8;
  els.tabAddPopover.style.translate = "";
  const rect = els.tabAddPopover.getBoundingClientRect();
  const shift = Math.max(left, Math.min(rect.left, right - rect.width)) - rect.left;
  if (shift) els.tabAddPopover.style.translate = `${shift}px`;
  const bottom = Math.min(window.innerHeight, shell.bottom);
  const available = bottom - rect.top - 8;
  els.tabAddPopover.style.maxHeight = `${Math.max(0, Math.min(360, Math.floor(available)))}px`;
}

function toggleTabAddPopover(force?: boolean): void {
  const isHidden = els.tabAddPopover.classList.contains("hidden");
  const nextOpen = force !== undefined ? force : isHidden;
  const restoreFocus = !nextOpen && els.tabAddPopover.contains(document.activeElement);
  els.tabAddPopover.classList.toggle("hidden", !nextOpen);
  els.tabAddBtn.classList.toggle("active", nextOpen);
  els.tabAddBtn.setAttribute("aria-expanded", String(nextOpen));
  if (nextOpen) {
    renderTabAddPopover();
    updateTabAddPopoverHeight();
  } else if (restoreFocus) {
    els.tabAddBtn.focus();
  }
}

function renderTabAddPopover(): void {
  els.tabAddPopover.innerHTML = "";

  // 1. Create blank room
  const newBtn = document.createElement("button");
  newBtn.type = "button";
  newBtn.className = "tab-add-item primary-item";
  const newTabTitle =
    mode === "bridge"
      ? "+ 新建空白频道标签"
      : mode === "claude"
        ? "+ 新建空白频道标签"
        : "+ 新建空白协同频道";
  const newTabSub =
    mode === "bridge"
      ? "开启独立的 AG ↔ Codex 协同频道（自动新建空白会话）"
      : mode === "claude"
        ? "开启独立的 AG ↔ Claude 协同频道"
        : "开启独立的 AG + Claude + Codex 三端频道";
  newBtn.innerHTML = `<span class="tab-add-item-main"><span class="tab-add-item-title">${newTabTitle}</span><span class="tab-add-item-sub">${newTabSub}</span></span>`;
  newBtn.onclick = () => {
    toggleTabAddPopover(false);
    void quickCreateRoomTab();
  };
  els.tabAddPopover.appendChild(newBtn);

  // 1b. Create isolated Git Worktree room tab
  const wtBtn = document.createElement("button");
  wtBtn.type = "button";
  wtBtn.className = "tab-add-item";
  wtBtn.innerHTML = `<span class="tab-add-item-main"><span class="tab-add-item-title">🌿 新建独立 Worktree 频道</span><span class="tab-add-item-sub">自动创建隔离 Git 分支与工作目录，多标签并行改代码互不踩踏</span></span>`;
  wtBtn.onclick = async () => {
    toggleTabAddPopover(false);
    const label = window.prompt("输入独立 Worktree 频道名（留空自动生成）：", "");
    if (label === null) return;
    const targetRoom = collabRoomId, generation = roomSelectionGeneration;
    showTransientHint("正在创建独立 Git Worktree 分支与工作区…", 5000);
    try {
      const res = await callTool("collab_set_pipeline", {
        action: "create_worktree_room",
        roomId: targetRoom,
        roomName: label.trim(),
      });
      if (!isCurrentRoom(targetRoom, generation)) return;
      if (res.ok !== true) {
        showTransientHint(`创建失败：${String(res.error || "")}`, 4000);
        return;
      }
      if (Array.isArray(res.rooms)) rooms = res.rooms as RoomSummary[];
      const newRm = res.room as RoomSummary | undefined;
      if (newRm?.id) {
        await switchRoom(newRm.id);
        showTransientHint(`✓ 已进入独立 Worktree 分支 ${(res.worktree as { branch?: string })?.branch || ""}`, 3200);
      }
    } catch (err) {
      if (isCurrentRoom(targetRoom, generation)) showTransientHint(`创建独立 Worktree 失败：${String(err)}`, 4000);
    }
  };
  els.tabAddPopover.appendChild(wtBtn);

  // 2. Hidden rooms to reopen
  const hiddenRooms = rooms.filter((r) => r.tabOpen === false);
  if (hiddenRooms.length) {
    const div1 = document.createElement("div");
    div1.className = "tab-add-divider";
    els.tabAddPopover.appendChild(div1);

    const sec1 = document.createElement("div");
    sec1.className = "tab-add-section";
    sec1.textContent = `重新打开已收起的频道 (${hiddenRooms.length})`;
    els.tabAddPopover.appendChild(sec1);

    for (const hr of hiddenRooms) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "tab-add-item";
      const main = document.createElement("span");
      main.className = "tab-add-item-main";
      const t = document.createElement("span");
      t.className = "tab-add-item-title";
      t.textContent = hr.name || hr.id;
      const sub = document.createElement("span");
      sub.className = "tab-add-item-sub";
      sub.textContent = hr.cwd || "协同频道";
      main.appendChild(t);
      main.appendChild(sub);
      btn.appendChild(main);
      btn.onclick = () => {
        toggleTabAddPopover(false);
        void reopenRoomTab(hr.id);
      };
      els.tabAddPopover.appendChild(btn);
    }
  }

  // 3. Pull existing local Antigravity IDE conversation into a tab (all active room modes)
  if (mode !== "rollout") {
    const openBoundIdeConvs = new Set(
      getOpenRooms()
        .map((r) => r.agIdeConversationId || "")
        .filter(Boolean)
    );
    const availIdeConvs = ideConversations
      .filter((c) => c.conversationId && !openBoundIdeConvs.has(c.conversationId))
      .slice(0, 8);
    if (availIdeConvs.length) {
      const divIde = document.createElement("div");
      divIde.className = "tab-add-divider";
      els.tabAddPopover.appendChild(divIde);

      const secIde = document.createElement("div");
      secIde.className = "tab-add-section";
      secIde.textContent = "从本地 Antigravity IDE 对话拉成标签页";
      els.tabAddPopover.appendChild(secIde);

      for (const ic of availIdeConvs) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "tab-add-item";
        const main = document.createElement("span");
        main.className = "tab-add-item-main";
        const t = document.createElement("span");
        t.className = "tab-add-item-title";
        t.textContent = `${ic.running ? "● " : ""}${(ic.title || ic.conversationId.slice(0, 12)).slice(0, 32)}`;
        const sub = document.createElement("span");
        sub.className = "tab-add-item-sub";
        sub.textContent = `IDE 本地对话 · ${ic.conversationId.slice(0, 8)}`;
        main.appendChild(t);
        main.appendChild(sub);
        btn.appendChild(main);
        btn.onclick = () => {
          toggleTabAddPopover(false);
          void openIdeConvAsTab(ic.conversationId);
        };
        els.tabAddPopover.appendChild(btn);
      }
    }
  }

  // 4. Pull existing local Codex thread into a tab (collab & Codex solo)
  if (mode === "collab" || mode === "bridge") {
    const openBoundThreads = new Set(
      getOpenRooms()
        .map((r) => r.codexThreadId || "")
        .filter(Boolean)
    );
    const availThreads = threads.filter((t) => t.id && !openBoundThreads.has(t.id)).slice(0, 10);
    const div2 = document.createElement("div");
    div2.className = "tab-add-divider";
    els.tabAddPopover.appendChild(div2);

    const sec2 = document.createElement("div");
    sec2.className = "tab-add-section";
    sec2.textContent = "从已有 Codex 会话拉成标签页";
    els.tabAddPopover.appendChild(sec2);

    if (!availThreads.length) {
      const emp = document.createElement("div");
      emp.className = "tab-add-empty";
      emp.textContent = "当前所有近期 Codex 会话均已打开";
      els.tabAddPopover.appendChild(emp);
    } else {
      for (const th of availThreads) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "tab-add-item";
        const main = document.createElement("span");
        main.className = "tab-add-item-main";
        const t = document.createElement("span");
        t.className = "tab-add-item-title";
        t.textContent = th.name || (th.preview || "").replace(/\s+/g, " ").slice(0, 32) || th.id.slice(0, 12);
        const sub = document.createElement("span");
        sub.className = "tab-add-item-sub";
        const cwdShort = th.cwd ? th.cwd.split(/[\\/]/).filter(Boolean).pop() : "";
        sub.textContent = [cwdShort, th.id.slice(0, 8)].filter(Boolean).join(" · ");
        main.appendChild(t);
        main.appendChild(sub);
        btn.appendChild(main);
        btn.onclick = () => {
          toggleTabAddPopover(false);
          void openThreadAsTab(th.id);
        };
        els.tabAddPopover.appendChild(btn);
      }
    }
  }
}

async function quickCreateRoomTab(placeInSlot?: number): Promise<void> {
  try {
    const originMode = mode;
    const context = viewGeneration;
    const layout = splitLayoutGeneration;
    showTransientHint("正在新建协同对话标签...", 3000);
    const res = await callTool("collab_set_pipeline", {
      action: "create_room",
      roomId: collabRoomId,
      roomName: "",
      newAgSession: true,
      newCodexThread: originMode !== "claude",
      newClaudeChat: false,
      viewMode: originMode,
      cwd: roomCwd,
    });
    if (context !== viewGeneration || layout !== splitLayoutGeneration) return;
    if (Array.isArray(res.rooms)) rooms = res.rooms as RoomSummary[];
    if (Array.isArray(res.agSessions)) agSessions = res.agSessions as AgSessionSummary[];
    const newRoom = (res.room && typeof res.room === "object" ? res.room : null) as Record<string, unknown> | null;
    const newId = newRoom && typeof newRoom.id === "string" ? newRoom.id : "";
    const newTid = newRoom && typeof newRoom.codexThreadId === "string" ? newRoom.codexThreadId : "";
    if (newTid) {
      rememberLocalStartedThread(newTid, undefined, roomCwd);
    }
    if (newId) {
      if (placeInSlot !== undefined && placeInSlot >= 0) {
        setSplitSlot(placeInSlot, newId);
      } else if (getEffectiveSplitCount() >= 2) {
        const emptyIdx = splitRoomIds.indexOf("__empty__");
        if (emptyIdx !== -1) setSplitSlot(emptyIdx, newId);
        else setSplitSlot(0, newId);
      }
      await switchRoom(newId);
      if (collabRoomId === newId) showTransientHint("✓ 已新建对话标签页", 2000);
    }
  } catch (err) {
    showTransientHint(`新建标签失败: ${String(err)}`, 4000);
  }
}

async function openIdeConvAsTab(ideConversationId: string, placeInSlot?: number): Promise<void> {
  if (!ideConversationId) return;
  const context = viewGeneration;
  const layout = splitLayoutGeneration;
  try {
    showTransientHint("正在将本地 IDE 对话打开为标签页...", 2500);
    const res = await callTool("collab_set_pipeline", {
      action: "open_ide_conv_as_room",
      roomId: collabRoomId,
      ideConversationId,
    });
    if (context !== viewGeneration || layout !== splitLayoutGeneration) return;
    if (Array.isArray(res.rooms)) rooms = res.rooms as RoomSummary[];
    if (Array.isArray(res.ideConversations)) ideConversations = res.ideConversations as IdeConversationSummary[];
    if (res.roomStatuses) applyRoomStatuses(res.roomStatuses);
    const rm = (res.room && typeof res.room === "object" ? res.room : null) as Record<string, unknown> | null;
    const rid = rm && typeof rm.id === "string" ? rm.id : "";
    if (rid) {
      if (placeInSlot !== undefined && placeInSlot >= 0) {
        setSplitSlot(placeInSlot, rid);
      } else if (getEffectiveSplitCount() >= 2 && !splitRoomIds.includes(rid)) {
        const emptyIdx = splitRoomIds.indexOf("__empty__");
        if (emptyIdx !== -1) setSplitSlot(emptyIdx, rid);
        else {
          const curIdx = splitRoomIds.indexOf(collabRoomId);
          setSplitSlot(curIdx !== -1 ? curIdx : 0, rid);
        }
      }
      await switchRoom(rid);
      showTransientHint("✓ 已在新标签页同步该 IDE 对话", 2200);
    }
  } catch (err) {
    showTransientHint(`打开 IDE 对话标签失败: ${String(err)}`, 4000);
  }
}

async function openThreadAsTab(threadId: string, placeInSlot?: number): Promise<void> {
  if (!threadId) return;
  const context = viewGeneration;
  const layout = splitLayoutGeneration;
  try {
    showTransientHint("正在将 Codex 会话打开为标签页...", 2500);
    const res = await callTool("collab_set_pipeline", {
      action: "open_thread_as_room",
      roomId: collabRoomId,
      threadId,
    });
    if (context !== viewGeneration || layout !== splitLayoutGeneration) return;
    if (Array.isArray(res.rooms)) rooms = res.rooms as RoomSummary[];
    if (Array.isArray(res.ideConversations)) ideConversations = res.ideConversations as IdeConversationSummary[];
    if (Array.isArray(res.pendingIdeWakes)) {
      pendingIdeWakes = res.pendingIdeWakes as PendingIdeWake[];
      processPendingIdeWakes();
      renderApprovals();
    }
    if (res.roomStatuses) applyRoomStatuses(res.roomStatuses);
    const rm = (res.room && typeof res.room === "object" ? res.room : null) as Record<string, unknown> | null;
    const rid = rm && typeof rm.id === "string" ? rm.id : "";
    if (rid) {
      if (placeInSlot !== undefined && placeInSlot >= 0) {
        setSplitSlot(placeInSlot, rid);
      } else if (getEffectiveSplitCount() >= 2 && !splitRoomIds.includes(rid)) {
        const emptyIdx = splitRoomIds.indexOf("__empty__");
        if (emptyIdx !== -1) setSplitSlot(emptyIdx, rid);
        else {
          const curIdx = splitRoomIds.indexOf(collabRoomId);
          setSplitSlot(curIdx !== -1 ? curIdx : 0, rid);
        }
      }
      await switchRoom(rid);
      showTransientHint("✓ 已在新标签页打开该 Codex 会话", 2200);
    }
  } catch (err) {
    showTransientHint(`打开会话标签失败: ${String(err)}`, 4000);
  }
}

async function reopenRoomTab(roomId: string): Promise<void> {
  const context = viewGeneration;
  const layout = splitLayoutGeneration;
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "set_tab_open",
      roomId,
      tabOpen: true,
    });
    if (context !== viewGeneration || layout !== splitLayoutGeneration) return;
    if (Array.isArray(res.rooms)) rooms = res.rooms as RoomSummary[];
    if (Array.isArray(res.ideConversations)) ideConversations = res.ideConversations as IdeConversationSummary[];
    if (Array.isArray(res.pendingIdeWakes)) {
      pendingIdeWakes = res.pendingIdeWakes as PendingIdeWake[];
      processPendingIdeWakes();
      renderApprovals();
    }
    if (res.roomStatuses) applyRoomStatuses(res.roomStatuses);
    if (getEffectiveSplitCount() >= 2 && !splitRoomIds.includes(roomId)) {
      const emptyIdx = splitRoomIds.indexOf("__empty__");
      if (emptyIdx !== -1) setSplitSlot(emptyIdx, roomId);
    }
    await switchRoom(roomId);
  } catch (err) {
    showTransientHint(`重新打开失败: ${String(err)}`, 4000);
  }
}

async function hideRoomTab(roomId: string): Promise<void> {
  const openRooms = getOpenRooms();
  if (openRooms.length <= 1) {
    showTransientHint("至少保留一个对话标签页", 2000);
    return;
  }
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "set_tab_open",
      roomId,
      tabOpen: false,
    });
    if (Array.isArray(res.rooms)) rooms = res.rooms as RoomSummary[];
    if (Array.isArray(res.ideConversations)) ideConversations = res.ideConversations as IdeConversationSummary[];
    if (Array.isArray(res.pendingIdeWakes)) {
      pendingIdeWakes = res.pendingIdeWakes as PendingIdeWake[];
      processPendingIdeWakes();
      renderApprovals();
    }
    if (res.roomStatuses) applyRoomStatuses(res.roomStatuses);
    setSplitRoomIds(splitRoomIds.filter((id) => id !== roomId));
    if (collabRoomId === roomId) {
      const nextOpen = getOpenRooms()[0];
      if (nextOpen && nextOpen.id !== roomId) {
        await switchRoom(nextOpen.id);
      }
    } else {
      renderTabBar();
      syncSplitLayout(true);
    }
    showTransientHint("已收起标签页（点 + 可随时重新打开）", 2200);
  } catch (err) {
    showTransientHint(`收起失败: ${String(err)}`, 4000);
  }
}

function getPaneFeedItems(roomId: string): FeedItem[] {
  if (roomId === collabRoomId) {
    return activeFeedItems();
  }
  const c = getOrCreatePaneCache(roomId);
  const rmSummary = rooms.find((x) => x.id === roomId);
  const paneMode = String(c.roomMeta?.viewMode || rmSummary?.viewMode || mode);
  const paneEngine = String(c.roomMeta?.agEngine || "ide_chat");
  if (paneMode === "bridge") {
    const visibleCollab = c.collabItems.filter(isVisibleInCodexSolo);
    return buildMergedCollabItems(
      c.bridgeItems,
      c.bridgeItemIndex,
      visibleCollab,
      c.liveCodexItems,
      c.liveAgItems,
      paneEngine === "ide_chat" ? c.ideItems : [],
      [],
      roomId
    );
  }
  if (paneMode === "claude") {
    const visibleCollab = c.collabItems.filter(isVisibleInClaudeSolo);
    return buildMergedCollabItems(
      [],
      new Map(),
      visibleCollab,
      [],
      c.liveAgItems,
      paneEngine === "ide_chat" ? c.ideItems : [],
      c.liveClaudeItems,
      roomId
    );
  }
  return buildMergedCollabItems(
    c.bridgeItems,
    c.bridgeItemIndex,
    c.collabItems,
    c.liveCodexItems,
    c.liveAgItems,
    paneEngine === "ide_chat" ? c.ideItems : [],
    c.liveClaudeItems,
    roomId
  );
}

function getPaneRenderContext(roomId: string): FeedRenderContext {
  if (roomId === collabRoomId) {
    return {
      roomId,
      isActiveRoom: true,
      taskTokens: taskTokenMap,
      turnUsages: turnUsageByTurnId,
      codexTurnModels,
    };
  }
  const c = getOrCreatePaneCache(roomId);
  const r = rooms.find((x) => x.id === roomId);
  const rm = c.roomMeta || {};
  return {
    roomId,
    isActiveRoom: false,
    taskTokens: c.taskTokenMap,
    turnUsages: c.turnUsageByTurnId,
    codexTurnModels: c.codexTurnModels,
    roomModelHints: {
      agModel: String(rm.agModel || r?.agModel || DEFAULT_AG_MODEL),
      agEffort: String(rm.agEffort || r?.agEffort || ""),
      codexModel: String(rm.codexModel || r?.codexModel || ""),
      codexEffort: String(rm.codexEffort || r?.codexEffort || ""),
      claudeModel: String(rm.claudeModel || r?.claudeModel || ""),
      claudeEffort: String(rm.claudeEffort || r?.claudeEffort || ""),
    },
  };
}

function computePaneDigest(roomId: string, items: FeedItem[]): string {
  if (roomId === collabRoomId) {
    return computeDigest(items);
  }
  const c = getOrCreatePaneCache(roomId);
  const st = roomStatuses[roomId];
  return `pane:${roomId}:${timeZoneMode}:${personaStyle}:${personaWatermark ? 1 : 0}:${items.length}:${feedUsageDigest(items, c.taskTokenMap, c.turnUsageByTurnId)}:${Object.keys(c.codexTurnModels).length}:${st?.running ? 1 : 0}:${items
    .map(feedItemDigest)
    .join("|")}`;
}

function buildSplitPaneStructure(effCount: 2 | 3): void {
  ensureSplitRoomIds(effCount);
  els.splitGrid.className = `split-grid cols-${effCount}`;
  els.splitGrid.innerHTML = "";

  for (let slotIdx = 0; slotIdx < effCount; slotIdx++) {
    const rid = splitRoomIds[slotIdx] || "__empty__";
    const isFocused = rid === collabRoomId;
    const pane = document.createElement("section");
    pane.className = `split-pane${isFocused ? " focused" : ""}`;
    pane.dataset.slot = String(slotIdx);
    pane.dataset.roomId = rid;

    const head = document.createElement("div");
    head.className = "split-pane-head";

    const dot = document.createElement("span");
    const dState = rid === "__empty__" ? { cls: "idle", tip: "空栏" } : getRoomDotState(rid);
    dot.className = `tab-dot ${dState.cls}`;
    dot.title = dState.tip;
    head.appendChild(dot);

    const sel = document.createElement("select");
    sel.className = "split-pane-select";
    sel.title = "切换此分屏栏显示的对话频道";
    if (rid === "__empty__") {
      const optEmpty = document.createElement("option");
      optEmpty.value = "__empty__";
      optEmpty.textContent = "选择频道或新建...";
      sel.appendChild(optEmpty);
    }
    for (const r of rooms) {
      const opt = document.createElement("option");
      opt.value = r.id;
      opt.textContent = r.tabOpen === false ? `${r.name || r.id} (已收起)` : r.name || r.id;
      sel.appendChild(opt);
    }
    const optNew = document.createElement("option");
    optNew.value = "__new__";
    optNew.textContent = "+ 新建空白协同频道...";
    sel.appendChild(optNew);
    sel.value = rid;

    sel.onclick = (ev) => ev.stopPropagation();
    sel.onchange = () => {
      const chosen = sel.value;
      if (chosen === "__new__") {
        void quickCreateRoomTab(slotIdx);
        return;
      }
      if (!chosen || chosen === "__empty__") return;
      const existingIdx = splitRoomIds.indexOf(chosen);
      if (existingIdx !== -1 && existingIdx !== slotIdx) {
        // Swap columns cleanly so no duplicate room panes appear
        const prev = splitRoomIds[slotIdx];
        setSplitSlot(slotIdx, chosen);
        setSplitSlot(existingIdx, prev);
      } else {
        setSplitSlot(slotIdx, chosen);
      }
      renderedSplitKey = "";
      void switchRoom(chosen);
    };
    head.appendChild(sel);

    const badge = document.createElement("span");
    badge.className = "split-pane-badge hidden";
    head.appendChild(badge);

    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "split-pane-close";
    closeBtn.textContent = "×";
    closeBtn.title = "关闭此分屏栏";
    closeBtn.onclick = (ev) => {
      ev.stopPropagation();
      const nextCount = (effCount - 1) as 1 | 2;
      splitRoomIds.splice(slotIdx, 1);
      setDesiredSplitCount(nextCount);
      if (rid === collabRoomId && splitRoomIds[0] && splitRoomIds[0] !== "__empty__") {
        renderedSplitKey = "";
        void switchRoom(splitRoomIds[0]);
      } else {
        renderedSplitKey = "";
        syncSplitLayout(true);
        renderTabBar();
        updateRouteChip();
      }
    };
    head.appendChild(closeBtn);
    pane.appendChild(head);

    const feedEl = document.createElement("div");
    feedEl.className = "split-pane-feed";
    feedEl.addEventListener("scroll", () => {
      if (rid === "__empty__") return;
      const dist = feedEl.scrollHeight - feedEl.scrollTop - feedEl.clientHeight;
      const c = getOrCreatePaneCache(rid);
      c.autoScroll = dist < 90;
    });
    pane.appendChild(feedEl);

    pane.addEventListener("mousedown", () => {
      if (rid && rid !== "__empty__" && rid !== collabRoomId) {
        void switchRoom(rid);
      }
    });

    els.splitGrid.appendChild(pane);
  }
}

function renderSplitPanes(force = false): void {
  const eff = getEffectiveSplitCount();
  if (eff < 2) return;
  ensureSplitRoomIds(eff);

  const structKey = `${eff}:${splitRoomIds.join(",")}:${rooms.map((r) => `${r.id}=${r.name}`).join("|")}`;
  if (structKey !== renderedSplitKey) {
    renderedSplitKey = structKey;
    buildSplitPaneStructure(eff as 2 | 3);
    force = true;
  }

  const paneNodes = Array.from(els.splitGrid.querySelectorAll(".split-pane")) as HTMLElement[];
  for (let i = 0; i < paneNodes.length; i++) {
    const pane = paneNodes[i];
    const rid = pane.dataset.roomId || "__empty__";
    const isFocused = rid === collabRoomId;
    pane.classList.toggle("focused", isFocused);

    // Refresh header status dot & badge
    const dot = pane.querySelector(".split-pane-head .tab-dot") as HTMLElement | null;
    const badge = pane.querySelector(".split-pane-badge") as HTMLElement | null;
    if (dot) {
      const ds = rid === "__empty__" ? { cls: "idle", tip: "空栏" } : getRoomDotState(rid);
      dot.className = `tab-dot ${ds.cls}`;
      dot.title = ds.tip;
    }
    if (badge) {
      const st = rid !== "__empty__" ? roomStatuses[rid] : undefined;
      if (st?.pendingApproval) {
        badge.className = "split-pane-badge approval";
        badge.textContent = "待审批";
      } else if (st?.pendingIdeWake) {
        badge.className = "split-pane-badge warn";
        badge.textContent = "待唤醒";
      } else if (st?.running) {
        badge.className = "split-pane-badge running";
        const who = st.runningAgents.length
          ? st.runningAgents
              .map((a) => (a === "antigravity" ? "AG" : a === "codex" ? "Codex" : a === "claude" ? "Claude" : a))
              .join("/")
          : "AI";
        badge.innerHTML = "";
        if (st.activeStartedAtMs && st.activeStartedAtMs > 0) {
          badge.appendChild(document.createTextNode(`${who} `));
          const durEl = document.createElement("span");
          durEl.className = "wx-live-dur";
          durEl.dataset.liveStartMs = String(st.activeStartedAtMs);
          durEl.textContent = formatElapsedDuration(Math.max(0, (Date.now() - st.activeStartedAtMs) / 1000));
          badge.appendChild(durEl);
        } else {
          badge.textContent = `${who} 运行中`;
        }
      } else if (st?.pending) {
        badge.className = "split-pane-badge warn";
        badge.textContent = "待领取";
      } else if (isFocused) {
        badge.className = "split-pane-badge focused-tag";
        badge.textContent = "当前输入";
      } else {
        badge.className = "split-pane-badge hidden";
        badge.textContent = "";
      }
    }

    const feedEl = pane.querySelector(".split-pane-feed") as HTMLElement | null;
    if (!feedEl) continue;

    if (rid === "__empty__") {
      if (!feedEl.querySelector(".empty-state")) {
        feedEl.innerHTML = "";
        const emptyDiv = document.createElement("div");
        emptyDiv.className = "empty-state";
        emptyDiv.textContent = "当前只有 1 个对话频道，可新建空白对话或从顶部 + 拉入 Codex 会话。";
        const createBtn = document.createElement("button");
        createBtn.type = "button";
        createBtn.className = "icon-btn primary";
        createBtn.style.marginTop = "10px";
        createBtn.textContent = "+ 新建对话放入此栏";
        createBtn.onclick = (ev) => {
          ev.stopPropagation();
          void quickCreateRoomTab(i);
        };
        emptyDiv.appendChild(document.createElement("br"));
        emptyDiv.appendChild(createBtn);
        feedEl.appendChild(emptyDiv);
      }
      continue;
    }

    const items = getPaneFeedItems(rid);
    const cache = getOrCreatePaneCache(rid);
    const digest = computePaneDigest(rid, items);
    if (!force && cache.lastDigest === digest && feedEl.childElementCount > 0) {
      continue;
    }
    const prevDist = feedEl.scrollHeight - feedEl.scrollTop - feedEl.clientHeight;
    const shouldStickBottom = feedEl.childElementCount === 0 || prevDist < 90 || cache.autoScroll;
    cache.lastDigest = digest;

    if (!items.length) {
      feedEl.innerHTML = '<div class="empty-state">暂无消息，点击此栏后在下方输入即可开始协作。</div>';
    } else {
      renderFeedItemsToEl(feedEl, items, getPaneRenderContext(rid));
    }
    if (shouldStickBottom) {
      feedEl.scrollTop = feedEl.scrollHeight;
    }
  }
}

function syncSplitLayout(force = false): void {
  const eff = getEffectiveSplitCount();
  const inSplit = eff >= 2;
  const onSwarmSubpane = mode !== "rollout" && (shellLayout !== "landscape" || els.appShell.dataset.swarmWide === "true") &&
    Boolean(swarmUi && swarmUi.getTab() !== "chat");
  syncShellDock();
  els.appShell.classList.toggle("is-split", inSplit && !onSwarmSubpane);
  els.feed.classList.toggle("hidden", inSplit || onSwarmSubpane);
  els.splitGrid.classList.toggle("hidden", !inSplit || onSwarmSubpane);
  if (onSwarmSubpane) {
    els.scrollBottomBtn.classList.add("hidden");
    return;
  }
  if (inSplit) {
    els.scrollBottomBtn.classList.add("hidden");
    renderSplitPanes(force);
  } else {
    renderedSplitKey = "";
    if (force) {
      lastRenderDigest = "";
      renderFeed(true);
    }
  }
}

async function loadSecondaryPaneHistory(roomId: string, threadId: string, force = false): Promise<void> {
  if (!roomId || !threadId) return;
  const cache = getOrCreatePaneCache(roomId);
  const context = viewGeneration;
  const layout = splitLayoutGeneration;
  const binding = cache.bindingGeneration;
  const loadKey = JSON.stringify([context, layout, roomId, threadId, binding]);
  if (!force && paneHistoryLoading.has(loadKey)) return;
  const request = ++paneHistoryRequestGeneration;
  const current = () => context === viewGeneration && layout === splitLayoutGeneration
    && binding === cache.bindingGeneration && cache.codexThreadId === threadId
    && paneCaches.get(roomId) === cache && paneHistoryLoading.get(loadKey) === request;
  paneHistoryLoading.set(loadKey, request);
  try {
    const data = await callTool("codex_thread_history", { threadId, limit: 8 });
    if (!current() || (typeof data.threadId === "string" && data.threadId !== threadId)) return;
    cache.historyLoadedThreadId = threadId;
    if (data.threadMeta && typeof data.threadMeta === "object") {
      cache.threadMeta = data.threadMeta as Record<string, unknown>;
    }
    const items = Array.isArray(data.historyItems) ? (data.historyItems as Array<Record<string, unknown>>) : [];
    cache.bridgeItems = [];
    cache.bridgeItemIndex.clear();
    cache.turnUsageByTurnId.clear();
    for (const it of items) {
      const key = String(it.key || `hist:${cache.bridgeItems.length}`);
      const kindRaw = String(it.kind || "assistant");
      const kind: FeedItem["kind"] =
        kindRaw === "user" || kindRaw === "reasoning" || kindRaw === "tool" || kindRaw === "error"
          ? kindRaw
          : "assistant";
      const sender = normalizeSender(it.sender, kind);
      const senderName = sender === "codex" ? "Codex" : String(it.senderName || "用户");
      const turnUsage = parseTurnUsage(it.turnUsage);
      if (turnUsage) {
        const tid = extractCodexTurnId(key);
        if (tid) cache.turnUsageByTurnId.set(tid, turnUsage);
      }
      upsertItemInStore(
        cache.bridgeItems,
        cache.bridgeItemIndex,
        {
          key,
          kind,
          sender,
          senderName,
          title: String(it.title || senderName),
          meta: String(it.meta || ""),
          tsMs: normalizeTsMs(it.tsMs),
          running: false,
          fromHub: Boolean(it.fromHub),
          turnUsage,
        },
        String(it.text || ""),
        true
      );
    }
    cache.lastDigest = "";
    if (getEffectiveSplitCount() >= 2) {
      renderSplitPanes();
    }
  } catch {
    // Ignore transient secondary history error
  } finally {
    if (paneHistoryLoading.get(loadKey) === request) paneHistoryLoading.delete(loadKey);
  }
}

async function pollSecondarySplitRooms(): Promise<void> {
  const eff = getEffectiveSplitCount();
  if (eff < 2) return;
  ensureSplitRoomIds(eff);
  const secondaryIds = splitRoomIds
    .slice(0, eff)
    .filter((id) => id && id !== "__empty__" && id !== collabRoomId);
  if (!secondaryIds.length) return;
  const context = viewGeneration;
  const layout = splitLayoutGeneration;
  const primaryPoll = collabPollGeneration;
  const request = ++splitPollGeneration;
  const bindings = secondaryIds.map((rid) => [rid, getOrCreatePaneCache(rid).bindingGeneration] as const);

  const afterSeqs: Record<string, number> = {};
  for (const rid of secondaryIds) {
    afterSeqs[rid] = getOrCreatePaneCache(rid).collabLastSeq;
  }

  try {
    const res = await callTool("collab_read_multi_rooms", {
      roomIds: secondaryIds,
      afterSeqs,
      codexCursor: multiCodexCursor,
    });
    if (context !== viewGeneration || layout !== splitLayoutGeneration || request !== splitPollGeneration
        || primaryPoll !== collabPollGeneration
        || bindings.some(([rid, gen]) => paneCaches.get(rid)?.bindingGeneration !== gen)) return;
    if (Array.isArray(res.rooms)) rooms = res.rooms as RoomSummary[];
    if (Array.isArray(res.ideConversations)) ideConversations = res.ideConversations as IdeConversationSummary[];
    if (Array.isArray(res.pendingIdeWakes)) {
      pendingIdeWakes = res.pendingIdeWakes as PendingIdeWake[];
      processPendingIdeWakes();
      renderApprovals();
    }
    if (res.roomStatuses) applyRoomStatuses(res.roomStatuses);

    const panesObj = (res.panes && typeof res.panes === "object" ? res.panes : {}) as Record<string, Record<string, unknown>>;
    const secondaryCaches = new Map<string, RoomPaneCache>();

    for (const rid of secondaryIds) {
      const p = panesObj[rid];
      if (!p) continue;
      const cache = getOrCreatePaneCache(rid);
      if (p.room && typeof p.room === "object") {
        cache.roomMeta = p.room as Record<string, unknown>;
        if (noteRewind(rid, cache.roomMeta)) {
          cache.collabItems = [];
          cache.collabItemIndex.clear();
          cache.collabLastSeq = 0;
          cache.ideItems = [];
          if (afterSeqs[rid]) p.messages = []; // Fetch from zero on the next poll.
        }
        const nextTid = typeof cache.roomMeta.codexThreadId === "string" ? cache.roomMeta.codexThreadId : "";
        if (cache.codexThreadId !== nextTid) {
          setPaneThread(cache, nextTid);
          cache.historyLoadedThreadId = "";
          cache.bridgeItems = [];
          cache.bridgeItemIndex.clear();
          cache.liveCodexItems = [];
          cache.liveCodexIndex.clear();
        }
        if (nextTid && cache.historyLoadedThreadId !== nextTid) {
          void loadSecondaryPaneHistory(rid, nextTid);
        }
      }
      secondaryCaches.set(rid, cache);
      if (Array.isArray(p.ideMessages)) {
        cache.ideItems = parseIdeMessages(p.ideMessages);
      }
      if (p.codexTurnModels && typeof p.codexTurnModels === "object") {
        const rawModels = p.codexTurnModels as Record<string, Record<string, unknown>>;
        for (const [k, v] of Object.entries(rawModels)) {
          if (!v || typeof v !== "object") continue;
          const m = typeof v.model === "string" ? v.model : "";
          const e = typeof v.effort === "string" ? v.effort : "";
          if (m || e) cache.codexTurnModels[k] = { model: m || undefined, effort: e || undefined };
        }
      }
      if (p.taskTokenMap && typeof p.taskTokenMap === "object") {
        const nextMap: Record<string, TurnUsage> = {};
        for (const [k, v] of Object.entries(p.taskTokenMap as Record<string, unknown>)) {
          const parsed = parseTurnUsage(v);
          if (parsed) nextMap[k] = parsed;
        }
        cache.taskTokenMap = nextMap;
      }
      const pTasks = Array.isArray(p.tasks) ? (p.tasks as Array<Record<string, unknown>>) : [];
      for (const t of pTasks) {
        const tid = String(t.id || "");
        const hs = String(t.handoffStatus || "");
        if (tid && wasDispatched(hs)) {
          dispatchedTaskIds.add(tid);
        }
      }
      const msgs = Array.isArray(p.messages) ? (p.messages as Array<Record<string, unknown>>) : [];
      for (const m of msgs) {
        const seq = Number(m.seq || 0);
        if (seq > cache.collabLastSeq) cache.collabLastSeq = seq;
        const kindRaw = String(m.kind || "assistant");
        const kind: FeedItem["kind"] =
          kindRaw === "user" || kindRaw === "reasoning" || kindRaw === "tool" || kindRaw === "approval_gate" || kindRaw === "relay_notice" || kindRaw === "error"
            ? kindRaw
            : "assistant";
        const sender = normalizeSender(m.sender, kind);
        const senderName = sender === "codex" ? "Codex" : String(m.senderName || (sender === "claude" ? "Claude" : sender));
        upsertItemInStore(
          cache.collabItems,
          cache.collabItemIndex,
          {
            key: `hub:${seq}`,
            seq,
            kind,
            sender,
            senderName,
            title: String(m.title || senderName),
            meta: String(m.meta || ""),
            ...readFeedItemIds(m),
            tsMs: normalizeTsMs(m.tsMs),
            running: false,
          },
          String(m.text || ""),
          true
        );
      }
      const agEv = (p.agEvents && typeof p.agEvents === "object" ? p.agEvents : null) as Record<string, unknown> | null;
      if (agEv && agEv.running && Array.isArray(agEv.liveItems)) {
        const parsedLive: FeedItem[] = [];
        for (const raw of agEv.liveItems as Array<Record<string, unknown>>) {
          const kRaw = String(raw.kind || "assistant");
          const k: FeedItem["kind"] = kRaw === "tool" || kRaw === "reasoning" || kRaw === "error" ? kRaw : "assistant";
          parsedLive.push({
            key: String(raw.key || `aglive:${parsedLive.length}`),
            kind: k,
            sender: "antigravity",
            senderName: "Antigravity",
            title: String(raw.title || "Antigravity"),
            meta: String(raw.meta || "streaming"),
            ...readFeedItemIds(raw),
            tsMs: normalizeTsMs(raw.tsMs),
            text: String(raw.text || ""),
            running: raw.running !== false,
          });
        }
        cache.liveAgItems = parsedLive;
      } else {
        cache.liveAgItems = [];
      }
      const claudeEv = (p.claudeEvents && typeof p.claudeEvents === "object" ? p.claudeEvents : null) as Record<string, unknown> | null;
      if (claudeEv && claudeEv.running && Array.isArray(claudeEv.liveItems)) {
        const parsedClaudeLive: FeedItem[] = [];
        for (const raw of claudeEv.liveItems as Array<Record<string, unknown>>) {
          const kRaw = String(raw.kind || "assistant");
          const k: FeedItem["kind"] = kRaw === "tool" || kRaw === "reasoning" || kRaw === "error" ? kRaw : "assistant";
          parsedClaudeLive.push({
            key: String(raw.key || `claudelive:${parsedClaudeLive.length}`),
            kind: k,
            sender: "claude",
            senderName: "Claude",
            title: String(raw.title || "Claude"),
            meta: String(raw.meta || "streaming"),
            ...readFeedItemIds(raw),
            tsMs: normalizeTsMs(raw.tsMs),
            text: String(raw.text || ""),
            running: raw.running !== false,
          });
        }
        cache.liveClaudeItems = parsedClaudeLive;
      } else {
        cache.liveClaudeItems = [];
      }
    }

    // Route shared live Codex events to matching secondary split panes
    const evBundle = (res.codexEvents && typeof res.codexEvents === "object" ? res.codexEvents : {}) as Record<string, unknown>;
    if (typeof evBundle.nextCursor === "number") {
      multiCodexCursor = evBundle.nextCursor;
    }
    const allActive = (evBundle.allActiveTurns && typeof evBundle.allActiveTurns === "object"
      ? evBundle.allActiveTurns
      : {}) as Record<string, string>;
    for (const [rid, cache] of secondaryCaches) {
      if (!allActive[cache.codexThreadId] || !roomStatuses[rid]?.runningAgents.includes("codex")) {
        cache.liveCodexItems = [];
        cache.liveCodexIndex.clear();
      }
    }
    const evs = Array.isArray(evBundle.events) ? (evBundle.events as Array<Record<string, unknown>>) : [];
    for (const ev of evs) {
      const evTid = typeof ev.threadId === "string" ? ev.threadId : "";
      const cache = typeof ev.roomId === "string" ? secondaryCaches.get(ev.roomId) : undefined;
      if (!cache || !evTid || cache.codexThreadId !== evTid) continue;
      const method = String(ev.method || "");
      const turnId = String(ev.turnId || "");
      const params = (ev.params && typeof ev.params === "object" ? ev.params : {}) as Record<string, unknown>;
      const itemId = String(params.itemId || ev.seq || "");
      const evTsMs = typeof ev.ts === "number" ? Math.round(ev.ts * 1000) : Date.now();
      if (method === "turn/completed") {
        cache.liveCodexItems = [];
        cache.liveCodexIndex.clear();
        void loadSecondaryPaneHistory(cache.roomId, evTid, true);
      } else if (method === "item/agentMessage/delta") {
        upsertItemInStore(
          cache.liveCodexItems,
          cache.liveCodexIndex,
          { key: `clive:msg:${turnId}:${itemId}`, kind: "assistant", sender: "codex", senderName: "Codex", title: "Codex", meta: "streaming", tsMs: evTsMs, running: true },
          String(params.delta || ""),
          false
        );
      } else if (method === "item/commandExecution/outputDelta") {
        upsertItemInStore(
          cache.liveCodexItems,
          cache.liveCodexIndex,
          { key: `clive:cmd:${turnId}:${itemId}`, kind: "tool", sender: "codex", senderName: "Codex", title: "命令输出 (实时)", meta: "running", tsMs: evTsMs, running: true },
          String(params.delta || ""),
          false
        );
      } else if (method === "item/reasoning/summaryTextDelta") {
        upsertItemInStore(
          cache.liveCodexItems,
          cache.liveCodexIndex,
          { key: `clive:rsn:${turnId}:${itemId}`, kind: "reasoning", sender: "codex", senderName: "Codex", title: "Codex 思考中", meta: "running", tsMs: evTsMs, running: true },
          String(params.delta || ""),
          false
        );
      }
    }

    renderTabBar();
    renderSplitPanes();
  } catch {
    // Ignore transient multi-room poll errors
  }
}

function renderFeed(force = false): void {
  syncActiveRoomToCache();
  if (getEffectiveSplitCount() >= 2) {
    syncSplitLayout(force);
    updateProgressStrip();
    return;
  }
  syncSplitLayout(false);

  const items = activeFeedItems();
  syncPersonaChrome(items.length > 0);
  if (!items.length) {
    const emptyMsg =
      mode === "collab"
        ? "当前频道暂无消息，直接发消息或在右上角「设置」切换频道与会话。"
        : mode === "bridge"
          ? "当前会话暂无消息，直接发消息或在「设置」中切换历史会话。"
          : mode === "claude"
            ? "当前频道暂无消息，直接发消息或在右上角「设置」管理会话。"
            : "正在等待桌面端日志记录...";
    const emptyDigest = `empty:${mode}:${collabRoomId}:${personaStyle}:${getEffectiveTarget()}:${collabPipelineMode}:${emptyMsg}`;
    if (!force && lastRenderDigest === emptyDigest) {
      updateProgressStrip();
      return;
    }
    lastRenderDigest = emptyDigest;
    lastRenderedCount = 0;
    if (personaStyle === "anime" && mode !== "rollout") {
      renderEmptyPersonaWelcome(els.feed);
    } else {
      els.feed.innerHTML = `<div class="empty-state">${emptyMsg}</div>`;
    }
    updateProgressStrip();
    return;
  }

  const digest = computeDigest(items);
  if (!force && digest === lastRenderDigest) {
    updateProgressStrip();
    return;
  }
  const hasNewArrivals = items.length > lastRenderedCount && lastRenderedCount > 0;
  lastRenderDigest = digest;
  lastRenderedCount = items.length;

  // The passive scroll listener already tracks follow mode. Measuring here
  // would force an extra layout of the previous room before reconciling it.
  if (!autoScroll && hasNewArrivals) {
    hasUnreadBelow = true;
  }

  renderFeedItemsToEl(els.feed, items, {
    roomId: collabRoomId,
    isActiveRoom: true,
    taskTokens: taskTokenMap,
    turnUsages: turnUsageByTurnId,
    codexTurnModels,
  });

  if (autoScroll) {
    els.feed.scrollTop = els.feed.scrollHeight;
  }
  updateScrollButtonUI();
  updateProgressStrip();
}

const localStartedThreads = new Map<string, ThreadSummary>();

function rememberLocalStartedThread(tid: string, meta?: Record<string, unknown>, fallbackCwd?: string): void {
  const cleanId = (tid || "").trim();
  if (!cleanId) return;
  const nowSec = Math.floor(Date.now() / 1000);
  const existing = localStartedThreads.get(cleanId);
  localStartedThreads.set(cleanId, {
    id: cleanId,
    name:
      (meta && typeof meta.name === "string" && meta.name.trim()) ||
      existing?.name ||
      `新空白会话 · ${cleanId.slice(0, 8)}`,
    preview: (meta && typeof meta.preview === "string" ? meta.preview : existing?.preview) || "",
    cwd: (meta && typeof meta.cwd === "string" ? meta.cwd : fallbackCwd || existing?.cwd) || "",
    createdAt: (meta && typeof meta.createdAt === "number" ? meta.createdAt : existing?.createdAt) || nowSec,
    updatedAt: (meta && typeof meta.updatedAt === "number" ? meta.updatedAt : nowSec) || nowSec,
  });
}

function mergeLocalStartedThreads(serverThreads: ThreadSummary[], limit = 25): ThreadSummary[] {
  const seen = new Set(serverThreads.map((t) => t.id));
  const extra: ThreadSummary[] = [];
  for (const [tid, summary] of localStartedThreads.entries()) {
    if (seen.has(tid)) {
      localStartedThreads.delete(tid);
      continue;
    }
    extra.push(summary);
  }
  extra.sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0));
  return [...extra, ...serverThreads].slice(0, limit);
}

function populateThreadSelect(): void {
  const followsRoom = (mode === "collab" || mode === "bridge") && !explicitThreadArg;
  const current = followsRoom ? collabCodexThreadId : selectedThreadId;
  els.threadSelect.innerHTML = "";
  if (followsRoom && !current) {
    const unbound = document.createElement("option");
    unbound.value = "";
    unbound.textContent = "(未绑定 Codex 会话)";
    els.threadSelect.appendChild(unbound);
  }
  const list = [...threads];
  if (current && !list.some((t) => t.id === current)) {
    const localRec = localStartedThreads.get(current);
    list.unshift(
      localRec || {
        id: current,
        name: `新空白会话 · ${current.slice(0, 8)}`,
        preview: "",
        cwd: roomCwd || "",
        updatedAt: Math.floor(Date.now() / 1000),
      }
    );
  }
  if (!list.length) {
    if (followsRoom && !current) return;
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "(暂无本地会话)";
    els.threadSelect.appendChild(opt);
    return;
  }
  for (const t of list) {
    const opt = document.createElement("option");
    opt.value = t.id;
    const label = t.name || (t.preview || "").replace(/\s+/g, " ").slice(0, 36) || t.id.slice(0, 12);
    const cwdShort = t.cwd ? ` · ${t.cwd.split(/[\\/]/).filter(Boolean).pop()}` : "";
    opt.textContent = `${label}${cwdShort}`;
    els.threadSelect.appendChild(opt);
  }
  if (current && list.some((t) => t.id === current)) {
    els.threadSelect.value = current;
  } else if (list[0] && !followsRoom) {
    setSelectedThread(list[0].id);
    els.threadSelect.value = selectedThreadId;
  }
}

async function refreshThreads(): Promise<void> {
  const context = viewGeneration;
  const request = ++threadListGeneration;
  const current = () => context === viewGeneration && request === threadListGeneration;
  try {
    const data = await callTool("codex_thread_list", { limit: 25, sortKey: "updated_at" });
    if (!current()) return;
    const rawList = Array.isArray(data.data) ? (data.data as ThreadSummary[]) : [];
    threads = mergeLocalStartedThreads(rawList);
    populateThreadSelect();
  } catch (err) {
    if (current()) showTransientHint(`加载会话失败: ${String(err)}`, 4000);
  }
}

async function loadThreadHistory(threadId: string): Promise<void> {
  if (threadId && threadId !== selectedThreadId && (explicitThreadArg || threadId !== collabCodexThreadId)) return;
  const context = viewGeneration;
  const request = ++historyRequestGeneration;
  const current = () => context === viewGeneration && request === historyRequestGeneration;
  if (!threadId) {
    bridgeItems = [];
    bridgeItemIndex.clear();
    renderFeed(true);
    return;
  }
  try {
    const data = await callTool("codex_thread_history", { threadId, limit: 8 });
    if (!current() || (typeof data.threadId === "string" && data.threadId !== threadId)) return;
    if (data.threadMeta && typeof data.threadMeta === "object") {
      currentThreadMeta = data.threadMeta as Record<string, unknown>;
      const upd = Number((currentThreadMeta as { updatedAt?: number }).updatedAt || 0);
      if (upd > lastKnownThreadUpdatedAt) lastKnownThreadUpdatedAt = upd;
    }
    if (data.threadPermissions) {
      applyThreadPermissions(data.threadPermissions);
      syncPermissionSelects();
    }
    const items = Array.isArray(data.historyItems) ? (data.historyItems as Array<Record<string, unknown>>) : [];
    loadHistoryItems(items);
    updateRouteChip();
    renderFeed(true);
  } catch (err) {
    if (current()) showTransientHint(`读取历史失败: ${String(err)}`, 4000);
  }
}

async function switchActiveThread(newThreadId: string): Promise<void> {
  if (!newThreadId || newThreadId === selectedThreadId) return;
  setSelectedThread(newThreadId);
  const context = viewGeneration;
  bridgeItems = [];
  bridgeItemIndex.clear();
  if (!threads.some((t) => t.id === newThreadId)) {
    await refreshThreads();
    if (context !== viewGeneration) return;
  }
  els.threadSelect.value = newThreadId;
  await loadThreadHistory(newThreadId);
}

async function pollCollabOnce(
  reset = false,
  allowViewSwitch = false,
  markActive = false
): Promise<boolean> {
  const reqRoomId = collabRoomId;
  const context = viewGeneration;
  const request = ++collabPollGeneration;
  const current = () => context === viewGeneration && request === collabPollGeneration
    && !roomSettingsWrites.has(reqRoomId);
  if (!current()) return false;
  const reqArgs: Record<string, unknown> = {
    roomId: reqRoomId,
    afterSeq: reset ? 0 : collabLastSeq,
    codexCursor: collabCodexCursor,
    swarmAfterSeq: reset ? 0 : swarmUi?.getSyncedBoardSeq(reqRoomId) || 0,
    uiCompact: true,
  };
  if (!reset && collabLastSeq) {
    Object.assign(reqArgs, swarmUi?.revisions(reqRoomId));
    const tokenRevision = tokenRevisions.get(taskTokenMap);
    if (tokenRevision) reqArgs.taskTokenRevision = tokenRevision;
  }
  if (markActive) reqArgs.markActive = true;
  let data: Record<string, unknown>;
  activeRoomRead = request;
  try {
    data = await callTool("collab_read_room", reqArgs);
  } catch (err) {
    if (current()) throw err;
    return false;
  } finally {
    if (activeRoomRead === request) {
      activeRoomRead = 0;
      if (missedPush && !pollingBusy && !document.hidden) window.setTimeout(() => {
        if (missedPush && !document.hidden) void pollOnce(true);
      }, 0);
    }
  }
  if (!current()) return false;
  codexBridgeError = false;
  if (!reset && reqArgs.afterSeq && Number((data.room as RoomSummary | undefined)?.rewindAtMs) > (rewoundRooms.get(reqRoomId) || 0)) {
    return pollCollabOnce(true, allowViewSwitch, markActive);
  }
  applyCollabRoomState(data, reset, allowViewSwitch);
  renderFeed();
  const appliedContext = viewGeneration;
  if (getEffectiveSplitCount() >= 2) {
    await pollSecondarySplitRooms();
  }
  return appliedContext === viewGeneration && request === collabPollGeneration;
}

async function pollBridgeOnce(): Promise<void> {
  const context = viewGeneration;
  const request = ++bridgePollGeneration;
  const current = () => context === viewGeneration && request === bridgePollGeneration;
  const pinnedToRoomThread = Boolean(collabCodexThreadId && getOpenRooms().length > 1);
  const effectiveAutoFollow = autoFollow && !pinnedToRoomThread;
  const args: Record<string, unknown> = {
    cursor: eventCursor,
    telemetryRoomId: collabRoomId,
    wait_ms: 0,
    aggregate_deltas: true,
    max_events: 200,
  };
  if (!effectiveAutoFollow && selectedThreadId) {
    args.threadId = selectedThreadId;
    if (selectedThreadId === collabCodexThreadId) args.roomId = collabRoomId;
  }
  let data: Record<string, unknown>;
  try {
    data = await callTool("codex_read_events", args);
  } catch (err) {
    if (current()) throw err;
    return;
  }
  if (!current()) return;
  const lastActiveTid = typeof data.lastActiveThreadId === "string" ? data.lastActiveThreadId : "";
  if (effectiveAutoFollow && lastActiveTid && lastActiveTid !== selectedThreadId) {
    await switchActiveThread(lastActiveTid);
    return;
  }
  codexBridgeError = false;
  if (data.threadPermissions) {
    applyThreadPermissions(data.threadPermissions);
  }

  if (data.telemetry) {
    applyTelemetryData(data.telemetry);
  }
  if (typeof data.nextCursor === "number") {
    eventCursor = data.nextCursor;
  }

  const events = Array.isArray(data.events) ? (data.events as Array<Record<string, unknown>>) : [];

  const allActive = (data.allActiveTurns && typeof data.allActiveTurns === "object"
    ? data.allActiveTurns
    : {}) as Record<string, string>;
  const threadActiveTurn = selectedThreadId ? allActive[selectedThreadId] : undefined;
  const bridgeStartedMs =
    (typeof data.activeTurnStartedAtMs === "number" && data.activeTurnStartedAtMs > 0
      ? data.activeTurnStartedAtMs
      : 0) ||
    (threadActiveTurn && telemetryData?.liveTurn?.turnId === threadActiveTurn && telemetryData.liveTurn.startedAtMs
      ? telemetryData.liveTurn.startedAtMs
      : 0);
  if (threadActiveTurn) {
    activeTurnId = threadActiveTurn;
    if (bridgeStartedMs > 0) {
      turnStartedAtMs = bridgeStartedMs;
    } else if (!turnStartedAtMs) {
      turnStartedAtMs = Date.now();
    }
  } else {
    activeTurnId = null;
    turnStartedAtMs = null;
  }

  if (events.length) {
    applyIncomingEvents(events);
  }
  pendingApprovals = Array.isArray(data.pendingApprovalRequests)
    ? (data.pendingApprovalRequests as PendingApproval[]).filter((req) => !req.threadId || req.threadId === selectedThreadId)
    : [];
  renderApprovals();
  if (events.length || pendingApprovals.length || data.telemetry) {
    renderFeed();
  } else {
    updateTopBadges();
    updateProgressStrip();
  }
}

async function pollRolloutOnce(): Promise<void> {
  const context = viewGeneration;
  const request = ++rolloutPollGeneration;
  const current = () => context === viewGeneration && request === rolloutPollGeneration;
  const args: Record<string, unknown> = { limit: 50, roomId: collabRoomId };
  if (selectedThreadId) args.threadId = selectedThreadId;
  if (rolloutFileId && rolloutNextLine !== undefined) {
    args.fileId = rolloutFileId;
    args.from_line = rolloutNextLine;
  }
  let data: Record<string, unknown>;
  try {
    data = await callTool("codex_tail_rollout", args);
  } catch (err) {
    if (current()) throw err;
    return;
  }
  if (!current()) return;
  codexBridgeError = false;
  const previousThread = telemetryThreadId();
  const fileId = String(data.fileId || "");
  if (fileId !== rolloutFileId) {
    resetRollout();
    rolloutFileId = fileId;
  }
  if (data.sessionMeta && typeof data.sessionMeta === "object") {
    rolloutMeta = data.sessionMeta as Record<string, unknown>;
  }
  if (previousThread !== telemetryThreadId()) resetTelemetry();
  if (data.telemetry) applyTelemetryData(data.telemetry);
  if (fileId && typeof data.nextLine === "number") {
    rolloutNextLine = data.nextLine;
  }

  const originator = String(rolloutMeta.originator || "").toLowerCase();
  const userName = originator.includes("cli") ? "用户 (CLI)" : "用户 (桌面端)";
  const userSender: SenderKind = originator.includes("cli") ? "cli" : "desktop";

  const items = Array.isArray(data.items) ? (data.items as Array<Record<string, unknown>>) : [];
  for (const it of items) {
    const line = String(it.line || "");
    const itemType = String(it.itemType || it.eventType || it.type || "");
    const role = String(it.role || "");
    const text = String(it.text || it.message || it.output || it.arguments || "");
    const parsedTs = typeof it.timestamp === "string" ? Date.parse(it.timestamp) : NaN;
    const tsMs = normalizeTsMs(Number.isFinite(parsedTs) ? parsedTs : undefined);
    if (!text) continue;
    const isUser = role === "user";
    const isTool = !isUser && (itemType.includes("function_call") || itemType.includes("command"));
    rolloutItems.push({
      key: `ro:${line}`,
      kind: isUser ? "user" : isTool ? "tool" : "assistant",
      sender: isUser ? userSender : "codex",
      senderName: isUser ? userName : "Codex",
      title: isUser ? userName : isTool ? `命令: ${it.name || itemType}` : "Codex",
      meta: `行 ${line}`,
      tsMs,
      text,
    });
  }
  if (rolloutItems.length > 160) rolloutItems = rolloutItems.slice(-160);
  updateTopBadges();
  renderFeed();
}

async function syncExternalThreadUpdatesIfNeeded(): Promise<void> {
  if (activeTurnId || mode === "rollout") return;
  idlePollTicks += 1;
  if (idlePollTicks % 6 !== 0) return;
  const boundTid = mode === "collab" || mode === "bridge" ? collabCodexThreadId || selectedThreadId : selectedThreadId;
  if (!boundTid) return;
  const context = viewGeneration;
  const request = ++externalThreadGeneration;
  try {
    const data = await callTool("codex_thread_list", { limit: 10, sortKey: "updated_at" });
    if (context !== viewGeneration || request !== externalThreadGeneration || activeTurnId) return;
    const latest = Array.isArray(data.data) ? (data.data as ThreadSummary[]) : [];
    const match = latest.find((t) => t.id === boundTid);
    const upd = Number(match?.updatedAt || 0);
    if (upd && upd > lastKnownThreadUpdatedAt) {
      lastKnownThreadUpdatedAt = upd;
      await loadThreadHistory(boundTid);
    }
  } catch {
    // Ignore transient list errors during background check
  }
}

async function pollOnce(fromPush = false): Promise<void> {
  // Foreground room switches and explicit refreshes always take precedence.
  if (pollingBusy || activeRoomRead) {
    if (fromPush) missedPush = true;
    return;
  }
  missedPush = false;
  pollingBusy = true;
  const context = viewGeneration;
  try {
    if (mode === "collab" || mode === "claude") {
      await pollCollabOnce(false);
    } else if (mode === "bridge") {
      if (explicitThreadArg && selectedThreadId && selectedThreadId !== collabCodexThreadId) {
        await pollBridgeOnce();
        if (context !== viewGeneration) return;
        if (getEffectiveSplitCount() >= 2) {
          await pollSecondarySplitRooms();
          if (context !== viewGeneration) return;
          renderSplitPanes(false);
        }
        renderTabBar();
      } else {
        await pollCollabOnce(false);
      }
    } else {
      await pollRolloutOnce();
    }
    if (!fromPush && context === viewGeneration) await syncExternalThreadUpdatesIfNeeded();
  } catch (err) {
    if (context !== viewGeneration) return;
    codexBridgeError = true;
    updateTopBadges();
    showTransientHint(`同步异常: ${String(err)}`, 4000);
  } finally {
    pollingBusy = false;
    if (missedPush && !document.hidden) void pollOnce(true);
  }
}

function schedulePolling(): void {
  if (pollTimer) window.clearTimeout(pollTimer);
  const hidden = typeof document !== "undefined" && document.hidden;
  const isHot = Boolean(
    activeTurnId ||
    agHealth.running ||
    claudeHealth.running ||
    codexCliRunning ||
    dotLiveRunning ||
    geminiLiveRunning ||
    pendingApprovals.length
  );
  const interval = hidden ? 3500 : isHot ? 600 : 1600;
  pollTimer = window.setTimeout(async () => {
    await pollOnce();
    if (!document.hidden) void pollInactiveSwarmRooms();
    schedulePolling();
  }, interval);
}

if (typeof document !== "undefined") {
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && !pollingBusy) {
      void pollOnce().finally(() => schedulePolling());
    }
  });
}

const nativeComposerSizing = typeof CSS !== "undefined" && CSS.supports("field-sizing", "content");
let composerResizeFrame: number | null = null;

function autoResizeComposer(): void {
  // WebView2 handles wrapping, deletion and width changes during layout. Older
  // engines get one measurement per frame, outside the keyboard event.
  if (!nativeComposerSizing && composerResizeFrame === null) {
    composerResizeFrame = window.requestAnimationFrame(() => {
      composerResizeFrame = null;
      if (composerComposing) return;
      const input = els.promptInput;
      input.style.height = "auto";
      input.style.height = `${Math.min(130, Math.max(32, input.scrollHeight))}px`;
    });
  }
  const address = composerAddress();
  if (address === composerMention) return;
  updateRouteChip(address);
  updateComposerSendLabel();
}

const MAX_COMPOSER_IMAGES = 6;

function readFileAsDataUrl(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(new Error("读取图片失败"));
    reader.readAsDataURL(file);
  });
}

function loadImageElement(src: string): Promise<HTMLImageElement> {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error("图片解码失败"));
    img.src = src;
  });
}

async function prepareComposerImage(file: File): Promise<PendingImageAttachment> {
  let dataUrl = await readFileAsDataUrl(file);
  let width: number | undefined;
  let height: number | undefined;
  let sizeBytes = file.size || 0;
  try {
    const img = await loadImageElement(dataUrl);
    width = img.naturalWidth || img.width;
    height = img.naturalHeight || img.height;
    const isGif = file.type === "image/gif";
    const maxDim = 2048;
    const needsResize = !isGif && ((width && width > maxDim) || (height && height > maxDim));
    const needsCompress = !isGif && sizeBytes > 2_000_000;
    if (needsResize || needsCompress) {
      const scale = needsResize && width && height ? Math.min(1, maxDim / Math.max(width, height)) : 1;
      const cw = Math.max(1, Math.round((width || 1) * scale));
      const ch = Math.max(1, Math.round((height || 1) * scale));
      const canvas = document.createElement("canvas");
      canvas.width = cw;
      canvas.height = ch;
      const ctx = canvas.getContext("2d");
      if (ctx) {
        ctx.drawImage(img, 0, 0, cw, ch);
        const outMime = file.type === "image/png" ? "image/png" : "image/jpeg";
        const compressed = outMime === "image/png" ? canvas.toDataURL("image/png") : canvas.toDataURL("image/jpeg", 0.9);
        if (compressed.length < dataUrl.length || needsResize) {
          dataUrl = compressed;
          width = cw;
          height = ch;
          sizeBytes = Math.round((compressed.length * 3) / 4);
        }
      }
    }
  } catch {
    // Keep original dataUrl if canvas inspection fails
  }
  const fallbackExt = (file.type.split("/")[1] || "png").replace(/[^a-z0-9]/gi, "") || "png";
  const cleanName = (file.name || "").trim() || `paste_${Date.now().toString().slice(-5)}.${fallbackExt}`;
  return {
    id: `att_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`,
    name: cleanName,
    dataUrl,
    sizeBytes,
    width,
    height,
  };
}

function renderComposerAttachments(): void {
  els.composerAttachBar.innerHTML = "";
  const has = pendingImages.length > 0;
  els.composerAttachBar.classList.toggle("hidden", !has);
  els.attachImageBtn.classList.toggle("has-files", has);
  if (!has) return;
  for (const att of pendingImages) {
    const chip = document.createElement("div");
    chip.className = "composer-attach-item";

    const img = document.createElement("img");
    img.className = "composer-attach-thumb";
    img.src = att.dataUrl;
    img.alt = att.name;
    img.title = `${att.name}（点击预览）`;
    img.onclick = () =>
      openImageLightbox(att.name, "", {
        dataUrl: att.dataUrl,
        width: att.width,
        height: att.height,
        sizeBytes: att.sizeBytes,
        name: att.name,
      });

    const meta = document.createElement("div");
    meta.className = "composer-attach-meta";
    const nameEl = document.createElement("span");
    nameEl.className = "composer-attach-name";
    nameEl.textContent = att.name;
    nameEl.title = att.name;
    const sizeEl = document.createElement("span");
    sizeEl.className = "composer-attach-size";
    const kb = Math.max(1, Math.round(att.sizeBytes / 1024));
    sizeEl.textContent =
      att.width && att.height
        ? `${att.width}×${att.height} · ${kb >= 1024 ? `${(kb / 1024).toFixed(1)}M` : `${kb}K`}`
        : kb >= 1024
          ? `${(kb / 1024).toFixed(1)} MB`
          : `${kb} KB`;
    meta.appendChild(nameEl);
    meta.appendChild(sizeEl);

    const rmBtn = document.createElement("button");
    rmBtn.type = "button";
    rmBtn.className = "composer-attach-rm";
    rmBtn.title = "移除图片";
    rmBtn.textContent = "×";
    rmBtn.onclick = (ev) => {
      ev.stopPropagation();
      pendingImages = pendingImages.filter((x) => x.id !== att.id);
      renderComposerAttachments();
    };

    chip.appendChild(img);
    chip.appendChild(meta);
    chip.appendChild(rmBtn);
    els.composerAttachBar.appendChild(chip);
  }
}

function currentDraft(): ComposerDraft {
  return { text: els.promptInput.value, images: [...pendingImages] };
}

function renderRoomDraft(draft?: ComposerDraft): void {
  els.promptInput.value = draft?.text || "";
  pendingImages = draft?.images || [];
  renderComposerAttachments();
  autoResizeComposer();
}

function draftForRoom(roomId: string): ComposerDraft {
  return roomId === collabRoomId ? currentDraft() : roomDrafts.get(roomId) || { text: "", images: [] };
}

function setRoomDraft(roomId: string, draft: ComposerDraft): void {
  if (roomId === collabRoomId) renderRoomDraft(draft);
  else roomDrafts.set(roomId, draft);
}

function beginSend(roomId: string): void {
  sendingRooms.add(roomId);
  els.sendBtn.disabled = true;
  renderRoomDraft();
}

function finishSend(roomId: string): void {
  sendingRooms.delete(roomId);
  els.sendBtn.disabled = sendingRooms.has(collabRoomId);
}

async function addComposerImages(files: FileList | File[]): Promise<void> {
  const roomId = collabRoomId;
  const list = Array.from(files).filter((f) => f && f.type.startsWith("image/"));
  if (!list.length) return;
  const remaining = MAX_COMPOSER_IMAGES - pendingImages.length;
  if (remaining <= 0) {
    showTransientHint(`单条消息最多附带 ${MAX_COMPOSER_IMAGES} 张图片`, 2600);
    return;
  }
  const picked = list.slice(0, remaining);
  if (list.length > remaining) {
    showTransientHint(`已添加前 ${remaining} 张图片（单条上限 ${MAX_COMPOSER_IMAGES} 张）`, 2600);
  }
  for (const file of picked) {
    try {
      const prepared = await prepareComposerImage(file);
      const draft = draftForRoom(roomId);
      if (draft.images.length >= MAX_COMPOSER_IMAGES) {
        showTransientHint(`单条消息最多附带 ${MAX_COMPOSER_IMAGES} 张图片`, 2600);
        break;
      }
      draft.images.push(prepared);
      setRoomDraft(roomId, draft);
    } catch (err) {
      showTransientHint(`图片读取失败: ${String(err)}`, 3200);
    }
  }
  if (roomId === collabRoomId) els.promptInput.focus();
}

async function uploadPendingImages(
  items: PendingImageAttachment[],
  roomId: string
): Promise<Array<{ path: string; posixPath: string; name: string; att: PendingImageAttachment }>> {
  const results = await Promise.all(
    items.map(async (att) => {
      const res = await callTool("collab_set_pipeline", {
        action: "save_image",
        roomId,
        imageDataUrl: att.dataUrl,
        fileName: att.name,
      });
      if (res.ok === false) throw new Error(String(res.error || "图片上传失败"));
      const savedPath = String(res.path || "").trim();
      if (!savedPath) {
        throw new Error("后端未返回图片路径（请重载一次多端协同台插件后再试）");
      }
      const posixPath = String(res.posixPath || savedPath.replace(/\\/g, "/"));
      const info: CachedImageInfo = {
        dataUrl: att.dataUrl,
        width: att.width,
        height: att.height,
        sizeBytes: att.sizeBytes,
        name: String(res.name || att.name),
      };
      imagePreviewCache.set(`${cleanLinkTarget(savedPath)}::1600`, info);
      imagePreviewCache.set(`${cleanLinkTarget(posixPath)}::1600`, info);
      return { path: savedPath, posixPath, name: info.name || att.name, att };
    })
  );
  return results;
}

async function handleSend(): Promise<void> {
  if (sendingRooms.has(collabRoomId)) return;
  const draft = currentDraft();
  const rawText = draft.text.trim();
  const attachments = draft.images;
  if (!rawText && !attachments.length) return;
  if (attachments.length > MAX_COMPOSER_IMAGES) {
    showTransientHint(`请分批发送，单条最多附带 ${MAX_COMPOSER_IMAGES} 张图片`, 3200);
    return;
  }

  const isAgMention = AG_MENTION_PREFIX_RE.test(rawText);
  const isClaudeMention = CLAUDE_MENTION_PREFIX_RE.test(rawText);
  const isCodexMention = CODEX_MENTION_PREFIX_RE.test(rawText);
  const isDotMention = DOT_MENTION_PREFIX_RE.test(rawText);
  const isGeminiMention = GEMINI_MENTION_PREFIX_RE.test(rawText);
  const sendContext = viewGeneration;
  const targetRoomId = collabRoomId;
  const effTarget = getEffectiveTarget();
  const roomName = rooms.find((r) => r.id === targetRoomId)?.name || targetRoomId;
  const restoreDraft = (error: unknown) => {
    const next = draftForRoom(targetRoomId);
    setRoomDraft(targetRoomId, {
      text: [draft.text, next.text].filter(Boolean).join("\n"),
      images: [...attachments, ...next.images],
    });
    showTransientHint(`发送失败，已恢复「${roomName}」草稿：${String(error)}`, 5200);
  };

  // The model, thread, IDE owner and board are scoped to this view. If it
  // changes before dispatch, keep the original draft for an explicit retry.
  const ensureOriginalView = (context: number) => {
    if (context !== viewGeneration || collabRoomId !== targetRoomId) {
      throw new Error("发送前已切换频道或会话，请返回原频道重试");
    }
  };

  // Direct Swarm board message when user addresses a named Swarm worker, group, @all, or @#channel
  // Works in collab (3-end), bridge (Codex solo), and claude (Claude solo) modes!
  const boardMention = mode !== "rollout" ? matchDirectSwarmMention(rawText) : "";

  if (boardMention) {
    const selChan = swarmUi?.getSelectedChannel();
    const postChan = boardMention.startsWith("#") ? boardMention.slice(1).toLowerCase() : selChan && selChan !== "*" ? selChan : "main";
    beginSend(targetRoomId);
    try {
      let bodyText = rawText;
      if (attachments.length) {
        const uploaded = await uploadPendingImages(attachments, targetRoomId);
        ensureOriginalView(sendContext);
        const imgMd = uploaded.map((u) => `Screenshot: ${u.posixPath} | ${u.name}`).join("\n");
        bodyText = bodyText ? `${bodyText}\n${imgMd}` : imgMd;
      }
      const res = await callTool("hub_post_message", {
        roomId: targetRoomId,
        asMember: "user",
        channel: postChan,
        text: bodyText,
      });
      if (res.ok !== true) throw new Error(String(res.error || "发送蜂群留言失败"));
      if (sendContext !== viewGeneration) return;
      const woken = Array.isArray(res.woken) ? (res.woken as string[]) : [];
      showTransientHint(
        woken.length ? `✓ 已发至 #${postChan}，唤醒 ${woken.join(", ")}` : `✓ 已发至 #${postChan}`,
        2400
      );
      void pollCollabOnce(false);
    } catch (err) {
      restoreDraft(err);
    } finally {
      finishSend(targetRoomId);
    }
    return;
  }

  const routeViaCollabHub =
    mode === "collab" ||
    mode === "claude" ||
    isDotMention ||
    isGeminiMention ||
    effTarget === "dot" ||
    effTarget === "gemini" ||
    (mode === "bridge" &&
      (codexEngine === "cli" || isAgMention || isClaudeMention || (effTarget === "antigravity" && !isCodexMention)));

  if (routeViaCollabHub) {
    let target: "antigravity" | "claude" | "codex" | "dot" | "gemini" = effTarget;
    let prompt = rawText;
    if (isAgMention) {
      target = "antigravity";
      prompt = rawText.replace(AG_MENTION_STRIP_RE, "").trim() || rawText;
    } else if (isClaudeMention) {
      target = "claude";
      prompt = rawText.replace(CLAUDE_MENTION_STRIP_RE, "").trim() || rawText;
    } else if (isCodexMention) {
      target = "codex";
      prompt = rawText.replace(CODEX_MENTION_STRIP_RE, "").trim() || rawText;
    } else if (isDotMention) {
      target = "dot";
      prompt = rawText.replace(DOT_MENTION_STRIP_RE, "").trim() || rawText;
    } else if (isGeminiMention) {
      target = "gemini";
      prompt = rawText.replace(GEMINI_MENTION_STRIP_RE, "").trim() || rawText;
    }
    if (!prompt && attachments.length) {
      prompt = "请查看附带的图片。";
    }
    const prefix =
      target === "claude"
        ? "@Claude "
        : target === "codex"
          ? "@Codex "
          : target === "dot"
            ? "@Dot "
            : target === "gemini"
              ? "@Gemini "
              : "";
    const optDisplayText =
      target === "antigravity" ||
      CLAUDE_MENTION_PREFIX_RE.test(prompt) ||
      CODEX_MENTION_PREFIX_RE.test(prompt) ||
      DOT_MENTION_PREFIX_RE.test(prompt) ||
      GEMINI_MENTION_PREFIX_RE.test(prompt)
        ? prompt
        : `${prefix}${prompt}`;
    const optKey = `opt:${Date.now()}:${Math.random().toString(36).slice(2, 6)}`;
    const sentTsMs = Date.now();

    // Instant 0ms optimistic render + clear composer right away
    beginSend(targetRoomId);
    addOptimisticUserBubble(targetRoomId, {
      key: optKey,
      kind: "user",
      sender: "panel",
      senderName: "我",
      title: "我",
      meta: "",
      text: optDisplayText,
      tsMs: sentTsMs,
      running: false,
      optimistic: true,
      optimisticRaw: prompt,
      localImages: attachments.length
        ? attachments.map((a) => ({
            name: a.name,
            dataUrl: a.dataUrl,
            width: a.width,
            height: a.height,
            sizeBytes: a.sizeBytes,
          }))
        : undefined,
    });
    autoScroll = true;
    renderFeed(true);

    try {
      let uploadedPaths: string[] = [];
      let uploadedMd = "";
      if (attachments.length) {
        const uploaded = await uploadPendingImages(attachments, targetRoomId);
        ensureOriginalView(sendContext);
        uploadedPaths = uploaded.map((u) => u.path);
        uploadedMd = uploaded.map((u) => `![${u.name}](${u.posixPath})`).join("\n");
      }
      const assignArgs: Record<string, unknown> = {
        target,
        prompt,
        roomId: targetRoomId,
        wakeClaude: wakeMode !== "manual",
        sender: "panel",
        wait_ms: 0,
      };
      if (uploadedPaths.length) {
        assignArgs.images = uploadedPaths;
      }
      if (target === "codex") {
        if (codexModel) assignArgs.model = codexModel;
        if (codexEffort) assignArgs.effort = codexEffort;
        if (codexServiceTier) assignArgs.serviceTier = codexServiceTier;
      }
      const res = await callTool("collab_assign_task", assignArgs);
      const cliRes = res.claudeCli as Record<string, unknown> | undefined;
      if (res.blocked === true || res.ok === false || cliRes?.ok === false || res.status === "failed") {
        throw new Error(String(res.error || cliRes?.error || "任务未派发"));
      }
      if (res.deliverViaIdeHost === true) ensureOriginalView(sendContext);
      const taskObj = res.task && typeof res.task === "object" ? (res.task as Record<string, unknown>) : undefined;
      const taskId = typeof taskObj?.id === "string" ? taskObj.id : "";
      updateOptimisticUserBubble(targetRoomId, optKey, {
        optimistic: false,
        ...(taskId ? { taskId } : {}),
        ...(uploadedMd ? { text: `${optDisplayText}\n${uploadedMd}`, localImages: undefined } : {}),
      });
      if (sendContext !== viewGeneration) return;
      renderFeed(true);

      const wake = res.wakeup as Record<string, unknown> | undefined;
      if (target === "antigravity" && res.deliverViaIdeHost === true) {
        const idePrompt = String(res.idePrompt || prompt);
        const boundCid = String(res.ideConversationId || agIdeConversationId || "").trim();
        await sendPromptToIdeHost(idePrompt, targetRoomId, boundCid);
        if (sendContext !== viewGeneration) return;
        showTransientHint("✓ 已直接发送到左侧 Antigravity IDE 主对话", 2600);
      } else if (target === "claude" && res.engine === "cli") {
        showTransientHint("✓ 已在隔离后台启动 Claude Code CLI", 2600);
      } else if (target === "claude" && wake && wake.woke === false && wake.hint) {
        showTransientHint(String(wake.hint), 4500);
      } else if (target === "antigravity") {
        showTransientHint("已发给 Antigravity", 2500);
      } else {
        showTransientHint(`已派给 ${dispatchTargetName(target)}`, 2500);
      }
      autoScroll = true;
      void pollCollabOnce(false);
    } catch (err) {
      removeOptimisticUserBubble(targetRoomId, optKey);
      restoreDraft(err);
      if (targetRoomId === collabRoomId) renderFeed(true);
    } finally {
      finishSend(targetRoomId);
    }
    return;
  }

  const codexText = isCodexMention
    ? rawText.replace(CODEX_MENTION_STRIP_RE, "").trim() || rawText
    : rawText || (attachments.length ? "请查看附带的图片。" : "");

  if (!selectedThreadId) {
    showTransientHint("请先在「设置」中选择或新建一个会话", 3500);
    return;
  }

  if (mode === "rollout") {
    setViewMode("bridge");
    updateModeChrome();
  }

  const optBridgeKey = `user:${Date.now()}`;
  const optBridgeTs = Date.now();
  beginSend(targetRoomId);
  const sourceItems = bridgeItems;
  const sourceIndex = bridgeItemIndex;
  const sourcePending = pendingLocalUsers;
  pendingLocalUsers.push(codexText);
  upsertItemInStore(
    bridgeItems,
    bridgeItemIndex,
    {
      key: optBridgeKey,
      kind: "user",
      sender: "panel",
      senderName: "我",
      title: "我",
      meta: (activeTurnId || selectedThreadId).slice(0, 8),
      tsMs: optBridgeTs,
      running: false,
      optimistic: true,
      localImages: attachments.length
        ? attachments.map((a) => ({
            name: a.name,
            dataUrl: a.dataUrl,
            width: a.width,
            height: a.height,
            sizeBytes: a.sizeBytes,
          }))
        : undefined,
    },
    codexText,
    true
  );
  autoScroll = true;
  renderFeed(true);

  const codexContext = viewGeneration;
  try {
    let uploadedPaths: string[] = [];
    let uploadedMd = "";
    if (attachments.length) {
      const uploaded = await uploadPendingImages(attachments, targetRoomId);
      ensureOriginalView(codexContext);
      uploadedPaths = uploaded.map((u) => u.path);
      uploadedMd = uploaded.map((u) => `![${u.name}](${u.posixPath})`).join("\n");
    }
    if (activeTurnId) {
      const steerArgs: Record<string, unknown> = {
        threadId: selectedThreadId,
        expectedTurnId: activeTurnId,
        text: codexText,
        sender: "panel",
      };
      if (uploadedPaths.length) steerArgs.images = uploadedPaths;
      const response = await callTool("codex_steer_turn", steerArgs);
      if (response.ok === false) throw new Error(String(response.error || "Codex 当前轮次未接收插话"));
    } else {
      turnStartedAtMs = Date.now();
      const turnArgs: Record<string, unknown> = {
        threadId: selectedThreadId,
        text: codexText,
        sender: "panel",
        wait_ms: 0,
      };
      if (uploadedPaths.length) turnArgs.images = uploadedPaths;
      if (selectedThreadId === collabCodexThreadId) turnArgs.roomId = targetRoomId;
      if (codexModel && selectedThreadId === collabCodexThreadId) turnArgs.model = codexModel;
      if (codexEffort && selectedThreadId === collabCodexThreadId) turnArgs.effort = codexEffort;
      if (codexServiceTier && selectedThreadId === collabCodexThreadId) turnArgs.serviceTier = codexServiceTier;
      const res = await callTool("codex_send_turn", turnArgs);
      if (res.ok === false) throw new Error(String(res.error || "Codex 未接收任务"));
      const turnObj = (res.turn && typeof res.turn === "object" ? res.turn : {}) as Record<string, unknown>;
      const turn = (turnObj.turn && typeof turnObj.turn === "object" ? turnObj.turn : {}) as Record<string, unknown>;
      if (codexContext === viewGeneration && typeof turn.id === "string") activeTurnId = turn.id;
    }
    const bIdx = sourceIndex.get(optBridgeKey);
    if (bIdx !== undefined && sourceItems[bIdx]?.key === optBridgeKey) {
      sourceItems[bIdx].optimistic = false;
      if (uploadedMd) {
        sourceItems[bIdx].text = `${codexText}\n${uploadedMd}`;
        sourceItems[bIdx].localImages = undefined;
      }
    }
    if (codexContext !== viewGeneration) return;
    autoScroll = true;
    updateTopBadges();
    renderFeed(true);
    void pollOnce();
  } catch (err) {
    const bIdx = sourceIndex.get(optBridgeKey);
    if (bIdx !== undefined && sourceItems[bIdx]?.key === optBridgeKey) {
      sourceItems.splice(bIdx, 1);
      sourceIndex.clear();
      sourceItems.forEach((it, idx) => sourceIndex.set(it.key, idx));
    }
    const pIdx = sourcePending.indexOf(codexText);
    if (pIdx !== -1) sourcePending.splice(pIdx, 1);
    restoreDraft(err);
    if (codexContext === viewGeneration) {
      upsertBridgeItem(`err:${Date.now()}`, "error", "codex", "Codex", "发送失败", "", String(err), true, Date.now(), false);
      renderFeed(true);
    }
  } finally {
    finishSend(targetRoomId);
  }
}

async function handleCreateThread(): Promise<void> {
  const originRoomId = collabRoomId;
  const originGeneration = roomSelectionGeneration;
  const originMode = mode;
  const creationContext = viewGeneration;
  const cwd = els.cwdInput.value.trim() || roomCwd;
  els.createThreadBtn.disabled = true;
  try {
    const args: Record<string, unknown> = {
      approvalPolicy: els.newApprovalSelect.value,
      sandbox: els.newSandboxSelect.value,
    };
    if (cwd) args.cwd = cwd;
    if (codexModel) args.model = codexModel;
    const res = await callTool("codex_thread_start", args);
    if (creationContext !== viewGeneration) return;
    const thread = (res.thread && typeof res.thread === "object" ? res.thread : {}) as Record<string, unknown>;
    if (typeof thread.id !== "string" || !thread.id) return;
    const threadId = thread.id;
    rememberLocalStartedThread(threadId, thread, cwd);
    threads = mergeLocalStartedThreads(threads);
    if (originMode !== "rollout") {
      const bound = await saveRoomSettings({
        codexThreadId: threadId, cwd, codexApprovalPolicy: args.approvalPolicy, codexSandbox: args.sandbox,
      }, true, originRoomId, originGeneration);
      if (!bound) return;
    }
    if (!isCurrentRoom(originRoomId, originGeneration)) return;
    setSelectedThread(threadId);
    if (originMode !== "rollout") setBoundCodexThread(threadId);
    currentThreadMeta = thread;
    lastKnownThreadUpdatedAt = 0;
    bridgeItems = [];
    bridgeItemIndex.clear();
    pendingApprovals = [];
    activeTurnId = null;
    els.newThreadDrawer.classList.remove("open");
    populateThreadSelect();
    const refreshedContext = viewGeneration;
    await refreshThreads();
    if (refreshedContext !== viewGeneration || !isCurrentRoom(originRoomId, originGeneration)) return;
    updateTopBadges();
    showTransientHint(`已创建新 Codex 会话 (${threadId.slice(0, 8)})`, 2500);
    renderFeed(true);
  } catch (err) {
    if (isCurrentRoom(originRoomId, originGeneration)) {
      showTransientHint(`新建失败: ${String(err)}`, 4000);
    }
  } finally {
    els.createThreadBtn.disabled = false;
  }
}

async function handleCreateRoom(): Promise<void> {
  const context = viewGeneration;
  const originMode = mode;
  els.createRoomBtn.disabled = true;
  try {
    const roomName = els.newRoomNameInput.value.trim();
    const newAgSession = Boolean(els.chkNewAgSession.checked);
    const newCodexThread = Boolean(els.chkNewCodexThread.checked);
    const newClaudeChat = Boolean(els.chkNewClaudeChat.checked);
    const res = await callTool("collab_set_pipeline", {
      action: "create_room",
      roomId: collabRoomId,
      roomName,
      newAgSession,
      newCodexThread,
      newClaudeChat,
      viewMode: originMode,
      cwd: els.cwdInput.value.trim() || roomCwd,
    });
    if (context !== viewGeneration) return;
    if (Array.isArray(res.rooms)) rooms = res.rooms as RoomSummary[];
    if (Array.isArray(res.agSessions)) agSessions = res.agSessions as AgSessionSummary[];
    if (Array.isArray(res.ideConversations)) ideConversations = res.ideConversations as IdeConversationSummary[];
    if (res.health) applyHealthBundle(res.health);
    if (res.room && typeof res.room === "object") {
      const r = res.room as Record<string, unknown>;
      applyRoomFields(r, false);
      setSelectedThread(collabCodexThreadId);
      if (newCodexThread && collabCodexThreadId) {
        rememberLocalStartedThread(collabCodexThreadId, undefined, els.cwdInput.value.trim() || roomCwd);
      }
    }
    els.newRoomNameInput.value = "";
    els.newRoomDrawer.classList.remove("open");
    collabItems = [];
    collabItemIndex.clear();
    ideItems = [];
    collabLiveCodexItems = [];
    collabLiveCodexIndex.clear();
    collabLiveAgItems = [];
    collabLiveClaudeItems = [];
    collabLastSeq = 0;
    lastKnownThreadUpdatedAt = 0;
    const createdContext = viewGeneration;
    if (originMode !== "claude" || collabCodexThreadId) {
      await refreshThreads();
      if (createdContext !== viewGeneration) return;
      await loadThreadHistory(collabCodexThreadId);
      if (createdContext !== viewGeneration) return;
    }
    await pollCollabOnce(true);
    if (createdContext !== viewGeneration) return;
    const ca = res.claudeAction as Record<string, unknown> | undefined;
    if (newClaudeChat && ca && ca.ok === false && !ca.skipped && ca.hint) {
      showTransientHint(`频道已建，Claude 提示: ${String(ca.hint)}`, 4500);
    } else {
      showTransientHint("已创建并切换到新协同频道", 2500);
    }
  } catch (err) {
    showTransientHint(`新建频道失败: ${String(err)}`, 4000);
  } finally {
    els.createRoomBtn.disabled = false;
  }
}

async function switchRoom(nextRoomId: string): Promise<void> {
  if (!nextRoomId || nextRoomId === collabRoomId) return;
  userSwitchedRoom = true;
  explicitThreadArg = false;
  syncActiveRoomToCache();
  setCurrentRoom(nextRoomId);
  const generation = roomSelectionGeneration;
  const targetMeta = rooms.find((r) => r.id === nextRoomId);
  if (Number(targetMeta?.rewindAtMs) > (rewoundRooms.get(nextRoomId) || 0)) paneCaches.delete(nextRoomId);
  // Use the selected room's known routing settings while its fresh read is pending.
  if (targetMeta) applyRoomFields({ ...targetMeta }, false);
  setBoundCodexThread(targetMeta?.codexThreadId || "");
  setSelectedThread(collabCodexThreadId);
  activeTurnId = null;
  turnStartedAtMs = null;
  const hadCache = restoreRoomFromCache(nextRoomId);
  if (
    targetMeta &&
    (targetMeta.viewMode === "collab" ||
      targetMeta.viewMode === "bridge" ||
      targetMeta.viewMode === "claude" ||
      targetMeta.viewMode === "rollout")
  ) {
    setViewMode(targetMeta.viewMode);
  }
  lastKnownThreadUpdatedAt = 0;
  autoScroll = true;
  lastRenderedCount = 0;
  lastRenderDigest = "";
  markVisibleRoomsSeen();
  updateModeChrome();
  renderFeed(true);
  const applied = await pollCollabOnce(!hadCache, true, true);
  if (!applied || !isCurrentRoom(nextRoomId, generation)) return;
  if (!explicitThreadArg) setSelectedThread(collabCodexThreadId);
  const context = viewGeneration;
  populateThreadSelect();
  const activeCache = getOrCreatePaneCache(collabRoomId);
  if (collabCodexThreadId && activeCache.historyLoadedThreadId !== collabCodexThreadId) {
    await loadThreadHistory(collabCodexThreadId);
    if (context !== viewGeneration) return;
  }
  syncActiveRoomToCache();
  updateModeChrome();
  renderFeed();
}

function hydrateFromSnapshot(data: Record<string, unknown>): void {
  if (Array.isArray(data.models) && data.models.length) {
    codexModels = data.models as ModelInfo[];
  }
  if (Array.isArray(data.agModels) && data.agModels.length) {
    agModels = data.agModels as ModelInfo[];
  }
  if (Array.isArray(data.agSessions)) {
    agSessions = data.agSessions as AgSessionSummary[];
  }
  if (Array.isArray(data.ideConversations)) {
    ideConversations = data.ideConversations as IdeConversationSummary[];
  }
  if (typeof data.hostIdeConvId === "string") hostIdeConvId = data.hostIdeConvId;
  if (data.uiPrefs) {
    applyUiPrefs(data.uiPrefs);
  }
  if (Array.isArray(data.pendingIdeWakes)) {
    pendingIdeWakes = data.pendingIdeWakes as PendingIdeWake[];
  }
  if (Array.isArray(data.rooms)) {
    rooms = data.rooms as RoomSummary[];
  }
  if (data.roomStatuses) {
    applyRoomStatuses(data.roomStatuses);
  }
  if (data.health) {
    applyHealthBundle(data.health);
  }
  if (data.configDefaults && typeof data.configDefaults === "object") {
    const cd = data.configDefaults as Record<string, unknown>;
    configDefaults = {
      model: typeof cd.model === "string" ? cd.model : "",
      effort: typeof cd.effort === "string" ? cd.effort : "",
      serviceTier: typeof cd.serviceTier === "string" ? cd.serviceTier : "",
    };
  }
  if (Array.isArray(data.threads)) {
    threads = data.threads as ThreadSummary[];
  }
  if (typeof data.selectedThreadId === "string" && data.selectedThreadId) {
    setSelectedThread(data.selectedThreadId);
  }
  if (data.threadMeta && typeof data.threadMeta === "object") {
    currentThreadMeta = data.threadMeta as Record<string, unknown>;
  }
  if (data.threadPermissions) {
    applyThreadPermissions(data.threadPermissions);
  }
  if (Array.isArray(data.historyItems)) {
    loadHistoryItems(data.historyItems as Array<Record<string, unknown>>);
  }
  const evData = data.events as Record<string, unknown> | undefined;
  if (evData && typeof evData === "object") {
    if (typeof evData.nextCursor === "number") eventCursor = evData.nextCursor;
    if (typeof evData.activeTurnId === "string" && mode !== "collab") {
      activeTurnId = evData.activeTurnId;
      if (typeof evData.activeTurnStartedAtMs === "number" && evData.activeTurnStartedAtMs > 0) {
        turnStartedAtMs = evData.activeTurnStartedAtMs;
      } else if (!turnStartedAtMs) {
        turnStartedAtMs = Date.now();
      }
    }
    if (Array.isArray(evData.events)) {
      applyIncomingEvents(evData.events as Array<Record<string, unknown>>);
    }
    if (Array.isArray(evData.pendingApprovalRequests)) {
      pendingApprovals = evData.pendingApprovalRequests as PendingApproval[];
    }
  }
  if (data.collab && typeof data.collab === "object") {
    applyCollabRoomState(data.collab as Record<string, unknown>, true);
  } else {
    updateModeChrome();
  }
  if (data.threadPermissions) {
    applyThreadPermissions(data.threadPermissions);
  }

  if (data.telemetry) {
    applyTelemetryData(data.telemetry);
  }
  const activeTid = mode === "collab" ? collabCodexThreadId || selectedThreadId : selectedThreadId;
  const matchedThread = threads.find((t) => t.id === activeTid);
  if (matchedThread?.updatedAt) {
    lastKnownThreadUpdatedAt = Math.max(lastKnownThreadUpdatedAt, Number(matchedThread.updatedAt));
  }
  if (!explicitThreadArg && collabCodexThreadId && collabCodexThreadId !== selectedThreadId) {
    setSelectedThread(collabCodexThreadId);
    void loadThreadHistory(selectedThreadId);
  }
  populateThreadSelect();
  renderApprovals();
  renderFeed(true);
}

app.ontoolinput = ({ arguments: args }) => {
  if (!args || typeof args !== "object") return;
  const a = args as Record<string, unknown>;
  if (typeof a.roomId === "string" && a.roomId.trim()) {
    explicitRoomArg = a.roomId.trim();
    setCurrentRoom(explicitRoomArg);
  }
  if (typeof a.ideConversationId === "string" && a.ideConversationId.trim()) {
    explicitIdeConvArg = a.ideConversationId.trim();
  }
  if (typeof a.threadId === "string" && a.threadId.trim()) {
    setSelectedThread(a.threadId.trim());
    explicitThreadArg = true;
    setViewMode("bridge");
    updateModeChrome();
  }
  toolInputViewGeneration = viewGeneration;
};

app.ontoolresult = (result) => {
  if (userSwitchedRoom || (toolInputViewGeneration >= 0 && toolInputViewGeneration !== viewGeneration)) return;
  const payload = parseToolPayload(result);
  if (!payload) return;
  if (payload.fastBoot === true) {
    // Fast-boot ack from codex_open_monitor: keep the opening splash visible while boot() loads codex_ui_snapshot.
    els.bootSplashStatus.textContent = "正在同步频道实况…";
    return;
  }
  hydratedFromToolResult = true;
  snapshotGeneration++;
  hydrateFromSnapshot(payload);
};

app.ontoolcancelled = () => {
  codexBridgeError = true;
  updateTopBadges();
  updateProgressStrip();
};

function applyHostConversationContext(ctx: unknown): void {
  if (!ctx || typeof ctx !== "object") return;
  const data = ctx as Record<string, unknown>;
  if (typeof data.conversationId !== "string" && typeof data.cascadeId !== "string") return;
  const next = String(data.conversationId || data.cascadeId || "").trim();
  if (hostContextIdeConvId !== next) {
    hostContextIdeConvId = next;
    hostContextGeneration++;
    verifiedOwnerIdeConvId = "";
    verifiedOwnerIdeTitle = "";
  }
}

app.onhostcontextchanged = (ctx) => {
  applyHostConversationContext(ctx);
  if (ctx.theme) {
    applyDocumentTheme(ctx.theme);
    document.documentElement.dataset.theme = ctx.theme;
  }
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
  processPendingIdeWakes();
};

// Feed scroll listener for floating "Scroll to Bottom" button
let scrollBottomLockUntil = 0;
els.feed.addEventListener("scroll", () => {
  const wasFollowing = autoScroll;
  const distBottom = els.feed.scrollHeight - els.feed.scrollTop - els.feed.clientHeight;
  if (Date.now() < scrollBottomLockUntil) {
    autoScroll = true;
  } else {
    autoScroll = distBottom < 90;
  }
  if (autoScroll !== wasFollowing) updateScrollButtonUI();
}, { passive: true });

els.scrollBottomBtn.onclick = () => {
  autoScroll = true;
  hasUnreadBelow = false;
  scrollBottomLockUntil = Date.now() + 400;
  const jumpBottom = () => {
    els.feed.scrollTop = els.feed.scrollHeight;
  };
  jumpBottom();
  window.requestAnimationFrame(jumpBottom);
  window.setTimeout(jumpBottom, 160);
  updateScrollButtonUI();
};

// Multi-Conversation Tab Bar & Split-Screen Interactions (v2.1.0)
els.tabAddBtn.onclick = (ev) => {
  ev.stopPropagation();
  toggleTelemetryPopover(false);
  toggleTabAddPopover();
};
els.tabAddPopover.onclick = (ev) => {
  ev.stopPropagation();
};
window.addEventListener("resize", updateTabAddPopoverHeight);
els.shellRailToggle.onclick = () => {
  const previousSplit = getEffectiveSplitCount();
  railPreference = String(!isRailCollapsed());
  writeShellPreference("hub.railCollapsed", railPreference);
  updateShellLayout(paneWidthPx, paneHeightPx, previousSplit);
};
els.shellDockToggle.onclick = () => {
  dockCollapsedByUser = !dockCollapsedByUser;
  writeShellPreference("hub.dockCollapsed", String(dockCollapsedByUser));
  syncShellDock();
  if (dockCollapsedByUser) els.shellDockMiniAgents.querySelector("button")?.focus();
};
els.shellDockExpandBtn.onclick = () => {
  dockCollapsedByUser = false;
  writeShellPreference("hub.dockCollapsed", "false");
  delete els.appShell.dataset.dockOverlay;
  dockOverlayOpener = null;
  syncShellDock();
  els.shellDockToggle.focus();
};
els.shellDockClose.onclick = () => closeDockOverlay();
els.shellDockCompact.addEventListener(
  "click",
  (ev) => {
    const target = ev.target instanceof Element ? ev.target.closest<HTMLButtonElement>("[data-dock-tab]") : null;
    if (!target || target.id === "shellDockExpandBtn") return;
    const tab = target.dataset.dockTab;
    if (tab && els.appShell.dataset.dockOverlay === "open" && swarmUi?.getTab() === tab) {
      ev.stopImmediatePropagation();
      ev.preventDefault();
      closeDockOverlay();
    }
  },
  true
);
els.shellDockCompact.addEventListener("dblclick", (ev) => {
  const target = ev.target instanceof Element ? ev.target.closest<HTMLButtonElement>(".shell-dock-mini-btn") : null;
  if (!target || target.id === "shellDockExpandBtn") return;
  ev.preventDefault();
  closeDockOverlay();
});
const shellDockHeadEl = els.shellDock.querySelector<HTMLElement>(".shell-dock-head");
if (shellDockHeadEl) {
  shellDockHeadEl.title = "双击顶栏收起右侧栏";
  shellDockHeadEl.addEventListener("dblclick", (ev) => {
    const t = ev.target instanceof Element ? ev.target : null;
    if (t && t.closest(".tab-action-btn")) return;
    ev.preventDefault();
    if (els.appShell.dataset.dockOverlay === "open") {
      closeDockOverlay();
      return;
    }
    if (shellLayout === "landscape" && !isDockCollapsed()) {
      dockCollapsedByUser = true;
      writeShellPreference("hub.dockCollapsed", "true");
      syncShellDock();
      els.shellDockMiniAgents.querySelector("button")?.focus();
    }
  });
}
for (const button of layoutButtons) {
  button.onclick = () => {
    const value = button.dataset.layoutMode;
    if (isLayoutMode(value) && value !== layoutMode) saveLayoutPreference(value);
  };
}
els.splitToggleBtn.onclick = () => {
  toggleTabAddPopover(false);
  const previous = getEffectiveSplitCount();
  const maximum = Math.max(2, getEffectiveSplitCount(3));
  setDesiredSplitCount(desiredSplitCount === 1 ? 2 : desiredSplitCount === 2 && maximum === 3 ? 3 : 1);
  const next = getEffectiveSplitCount();
  if (previous !== next) {
    renderedSplitKey = "";
    markVisibleRoomsSeen();
    syncSplitLayout(true);
    updateRouteChip();
    if (next >= 2) void pollSecondarySplitRooms();
  }
  renderTabBar();
  showTransientHint(next >= 2 ? `已开启 ${next} 栏并排分屏`
    : desiredSplitCount > 1 ? "已预设分屏，拉宽窗口后自动展开" : "已切回单栏标签视图", 2400);
};

if (typeof ResizeObserver !== "undefined") {
  const ro = new ResizeObserver(([entry]) => {
    const width = Math.round(entry.contentRect.width);
    const height = Math.round(entry.contentRect.height);
    if (width > 0 && height > 0 && (width !== paneWidthPx || height !== paneHeightPx)) {
      updateShellLayout(width, height);
    }
  });
  ro.observe(els.appShell);
}

// Telemetry popover interactions (Image 2 & 3)
els.teleToggleBtn.onclick = (ev) => {
  ev.stopPropagation();
  toggleTabAddPopover(false);
  toggleTelemetryPopover();
};
els.teleQuotaWrap.onclick = (ev) => {
  ev.stopPropagation();
  toggleTabAddPopover(false);
  toggleQuotaPopover();
};
els.quotaPopover.onclick = (ev) => {
  ev.stopPropagation();
};
els.editPlanExpiryBtn.onclick = (ev) => {
  ev.stopPropagation();
  togglePlanExpiryEditor();
};
els.savePlanExpiryBtn.onclick = (ev) => {
  ev.stopPropagation();
  void saveUiPrefs({
    planExpiry: {
      ag: els.expAgInput.value.trim(),
      claude: els.expClaudeInput.value.trim(),
      codex: els.expCodexInput.value.trim(),
    },
  });
  togglePlanExpiryEditor(false);
  showTransientHint("✓ 已保存套餐到期时间", 1800);
};
els.refreshUsageBtn.onclick = els.refreshQuotaBtn.onclick = (ev) => {
  ev.stopPropagation();
  void refreshAllQuotas(false);
};
els.telemetryPopover.onclick = (ev) => {
  ev.stopPropagation();
};
els.teleCtxWrap.onclick = (ev) => {
  ev.stopPropagation();
  toggleContextPopover();
};
els.contextPopover.onclick = (ev) => {
  ev.stopPropagation();
};
els.teleSpeedWrap.onclick = (ev) => {
  ev.stopPropagation();
  toggleSpeedPopover();
};
els.speedPopover.onclick = (ev) => {
  ev.stopPropagation();
};
els.modelScopeSessionBtn.onclick = () => {
  modelScope = "session";
  renderTelemetry();
};
els.modelScopeMonthBtn.onclick = () => {
  modelScope = "month";
  renderTelemetry();
};
document.addEventListener("click", (ev) => {
  const target = ev.target as Node | null;
  if (
    !els.tabAddPopover.classList.contains("hidden") &&
    target &&
    !els.tabAddPopover.contains(target) &&
    !els.tabAddBtn.contains(target)
  ) {
    toggleTabAddPopover(false);
  }
  if (
    !els.quotaPopover.classList.contains("hidden") &&
    target &&
    !els.quotaPopover.contains(target) &&
    !els.teleQuotaWrap.contains(target)
  ) {
    toggleQuotaPopover(false);
  }
  if (
    !els.telemetryPopover.classList.contains("hidden") &&
    target &&
    !els.telemetryPopover.contains(target) &&
    !els.teleToggleBtn.contains(target)
  ) {
    toggleTelemetryPopover(false);
  }
  if (
    !els.contextPopover.classList.contains("hidden") &&
    target &&
    !els.contextPopover.contains(target) &&
    !els.teleCtxWrap.contains(target)
  ) {
    toggleContextPopover(false);
  }
  if (
    !els.speedPopover.classList.contains("hidden") &&
    target &&
    !els.speedPopover.contains(target) &&
    !els.teleSpeedWrap.contains(target)
  ) {
    toggleSpeedPopover(false);
  }
  if (
    !els.routeTargetPopover.classList.contains("hidden") &&
    target &&
    !els.routeTargetPopover.contains(target) &&
    !els.routeSummaryBtn.contains(target)
  ) {
    toggleRouteTargetPopover(false);
  }
});

// Header & Settings open/close
els.openSettingsBtn.onclick = () => {
  toggleQuotaPopover(false);
  toggleTelemetryPopover(false);
  toggleContextPopover(false);
  toggleSpeedPopover(false);
  toggleRouteTargetPopover(false);
  openSettings(els.openSettingsBtn);
};
els.routeSummaryBtn.onclick = () => {
  if (mode === "rollout") {
    openSettings(els.routeSummaryBtn);
    return;
  }
  toggleRouteTargetPopover();
};
els.routeOpenCollabSettingsBtn.onclick = () => {
  toggleRouteTargetPopover(false);
  openCollabDefaultTargetSettings(els.routeSummaryBtn);
};
els.settingsModal.addEventListener("keydown", trapDialogTab);
els.personaModal.addEventListener("keydown", trapDialogTab);
els.imgLightboxModal.addEventListener("keydown", trapDialogTab);
els.closeSettingsBtn.onclick = () => closeSettings();
els.settingsBackdrop.onclick = () => closeSettings();
els.closePersonaModalBtn.onclick = () => closePersonaModal();
els.personaModalBackdrop.onclick = () => closePersonaModal();
els.personaSetCommanderBtn.onclick = () => {
  if (!activePersonaModalKey) return;
  const k = activePersonaModalKey;
  closePersonaModal();
  selectCommanderTarget(k, true);
};
els.personaViewSheetBtn.onclick = () => {
  if (!activePersonaModalKey) return;
  const asset = PERSONA_ASSETS[activePersonaModalKey];
  openImageLightbox(`${asset.name} · 三视图设定图`, "", {
    dataUrl: asset.sheet,
    name: `${asset.name} (${asset.title})`,
  }, els.personaViewSheetBtn);
};
els.personaStyleAnimeBtn.onclick = () => {
  if (personaStyle === "anime") return;
  void saveUiPrefs({ personaStyle: "anime" });
  showTransientHint("已切换为「角色立绘」视觉风格", 2000);
};
els.personaStyleMinimalBtn.onclick = () => {
  if (personaStyle === "minimal") return;
  void saveUiPrefs({ personaStyle: "minimal" });
  showTransientHint("已切换为「极简字母」视觉风格", 2000);
};
els.personaWatermarkToggleBtn.onclick = () => {
  const next = !personaWatermark;
  void saveUiPrefs({ personaWatermark: next });
  showTransientHint(next ? "已开启全员合影背景与气泡角色水印" : "已关闭背景合影与气泡水印", 2000);
};
els.imgLightboxCloseBtn.onclick = () => closeImageLightbox();
els.imgLightboxBackdrop.onclick = () => closeImageLightbox();
els.imgLightboxOpenFileBtn.onclick = () => {
  if (lightboxCurrentPath) openFileInEditor(lightboxCurrentPath);
};
els.imgLightboxOpenOsBtn.onclick = () => {
  if (lightboxCurrentPath) void openLocalPathInOs(lightboxCurrentPath);
};
els.fileViewerCloseBtn.onclick = () => closeFileViewerModal();
els.fileViewerBackdrop.onclick = () => closeFileViewerModal();
els.fileViewerCopyPathBtn.onclick = () => {
  if (!fileViewerCurrentPath) return;
  void copyTextToClipboard(fileViewerCurrentPath).then((ok) => {
    showTransientHint(ok ? "✓ 已复制文件路径" : "复制受限，请手动复制路径", 2000);
  });
};
els.fileViewerOpenIdeBtn.onclick = () => {
  if (fileViewerCurrentPath) openFileInEditor(fileViewerCurrentPath);
};
els.fileViewerOpenOsBtn.onclick = () => {
  if (fileViewerCurrentPath) void openLocalPathInOs(fileViewerCurrentPath);
};
window.addEventListener("keydown", (ev) => {
  if (ev.isComposing || ev.keyCode === 229 || (ev.target === els.promptInput && composerComposing)) return;
  if (ev.key === "Escape" && !ev.defaultPrevented) {
    if (!els.imgLightboxModal.classList.contains("hidden")) {
      closeImageLightbox();
    } else if (!els.personaModal.classList.contains("hidden")) {
      closePersonaModal();
    } else if (!els.fileViewerModal.classList.contains("hidden")) {
      closeFileViewerModal();
    } else if (!els.settingsModal.classList.contains("hidden")) {
      closeSettings();
    } else if (!els.tabAddPopover.classList.contains("hidden")) {
      toggleTabAddPopover(false);
    } else if (!els.quotaPopover.classList.contains("hidden")) {
      toggleQuotaPopover(false);
    } else if (!els.telemetryPopover.classList.contains("hidden")) {
      toggleTelemetryPopover(false);
    } else if (!els.contextPopover.classList.contains("hidden")) {
      toggleContextPopover(false);
    } else if (!els.speedPopover.classList.contains("hidden")) {
      toggleSpeedPopover(false);
    } else if (!els.routeTargetPopover.classList.contains("hidden")) {
      toggleRouteTargetPopover(false);
    } else if (els.appShell.dataset.swarmWide === "true") {
      setSwarmWide(false);
    } else if (els.appShell.dataset.dockOverlay === "open") {
      closeDockOverlay();
    }
  }
});

els.headerRefreshBtn.onclick = async () => {
  await refreshThreads();
  if (mode === "collab" || mode === "bridge") {
    const tid = collabCodexThreadId || selectedThreadId;
    if (tid) await loadThreadHistory(tid);
    await pollCollabOnce(true);
  } else if (mode === "claude") {
    await pollCollabOnce(true);
  } else {
    await pollOnce();
  }
  showTransientHint("已刷新", 1500);
};

// Settings controls
async function switchViewMode(nextMode: Mode): Promise<void> {
  setViewMode(nextMode);
  const roomId = collabRoomId;
  const roomGeneration = roomSelectionGeneration;
  const patch: Record<string, unknown> = { viewMode: nextMode };
  if (nextMode === "claude" && collabTarget === "codex") {
    collabTarget = "claude";
    patch.defaultTarget = "claude";
  } else if (nextMode === "bridge" && collabTarget === "claude") {
    collabTarget = "codex";
    patch.defaultTarget = "codex";
  }
  updateModeChrome();
  const saved = await saveRoomSettings(patch, true);
  if (!saved || !isCurrentRoom(roomId, roomGeneration) || mode !== nextMode) return;
  if (nextMode === "collab" || nextMode === "claude") {
    if (await pollCollabOnce(false)) renderFeed(true);
  } else if (nextMode === "bridge") {
    if (!await pollCollabOnce(false)) return;
    const tid = collabCodexThreadId || selectedThreadId;
    if (tid && !bridgeItems.length) {
      await loadThreadHistory(tid);
    } else {
      renderFeed(true);
    }
  } else {
    resetRollout();
    await pollOnce();
  }
}

els.quickViewSelect.onchange = () => {
  const v = els.quickViewSelect.value;
  if (v === "collab" || v === "bridge" || v === "claude" || v === "rollout") {
    void switchViewMode(v);
  }
};
els.modeCollabBtn.onclick = () => void switchViewMode("collab");
els.modeBridgeBtn.onclick = () => void switchViewMode("bridge");
els.modeClaudeBtn.onclick = () => void switchViewMode("claude");
els.modeRolloutBtn.onclick = () => void switchViewMode("rollout");

els.roomSelect.onchange = () => void switchRoom(els.roomSelect.value);
els.toggleNewRoomBtn.onclick = () => {
  els.renameRoomDrawer.classList.remove("open");
  const opened = els.newRoomDrawer.classList.toggle("open");
  if (opened) els.chkNewCodexThread.checked = mode !== "claude";
};
els.createRoomBtn.onclick = () => void handleCreateRoom();

els.toggleRenameRoomBtn.onclick = () => {
  els.newRoomDrawer.classList.remove("open");
  const opened = els.renameRoomDrawer.classList.toggle("open");
  if (opened) {
    const cur = rooms.find((r) => r.id === collabRoomId);
    els.renameRoomInput.value = cur?.name || "";
    els.renameRoomInput.focus();
  }
};

async function handleRenameRoom(): Promise<void> {
  const nextName = els.renameRoomInput.value.trim();
  if (!nextName) {
    showTransientHint("频道名称不能为空", 2500);
    return;
  }
  els.saveRenameRoomBtn.disabled = true;
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "rename_room",
      roomId: collabRoomId,
      roomName: nextName,
    });
    if (Array.isArray(res.rooms)) rooms = res.rooms as RoomSummary[];
    if (res.room && typeof res.room === "object") {
      applyRoomFields(res.room as Record<string, unknown>, false);
    }
    els.renameRoomDrawer.classList.remove("open");
    populateRoomSelect();
    renderTabBar();
    updateRouteChip();
    if (getEffectiveSplitCount() >= 2) {
      renderedSplitKey = "";
      renderSplitPanes(true);
    }
    showTransientHint("频道已重命名", 2200);
  } catch (err) {
    showTransientHint(`重命名失败: ${String(err)}`, 4000);
  } finally {
    els.saveRenameRoomBtn.disabled = false;
  }
}

els.saveRenameRoomBtn.onclick = () => void handleRenameRoom();
els.renameRoomInput.addEventListener("keydown", (ev) => {
  if (ev.key === "Enter") {
    ev.preventDefault();
    void handleRenameRoom();
  }
});

els.clearRoomMsgsBtn.onclick = async () => {
  if (!confirmRoomAction(els.clearRoomMsgsBtn, "确认清空?")) return;
  const roomId = collabRoomId, generation = roomSelectionGeneration;
  els.clearRoomMsgsBtn.disabled = true;
  els.clearRoomMsgsBtn.textContent = "清空中...";
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "clear_room_messages",
      roomId,
    });
    if (!isCurrentRoom(roomId, generation)) return;
    if (res.ok !== true) throw new Error(String(res.error || "清空未获确认"));
    collabItems = [];
    collabItemIndex.clear();
    collabLastSeq = 0;
    lastRenderedCount = 0;
    renderFeed(true);
    const cnt = Number(res.cleared || 0);
    showTransientHint(`已清空当前频道 ${cnt} 条协同消息`, 2600);
  } catch (err) {
    if (isCurrentRoom(roomId, generation)) showTransientHint(`清空失败: ${String(err)}`, 4000);
  } finally {
    els.clearRoomMsgsBtn.disabled = false;
    els.clearRoomMsgsBtn.textContent = "清空消息";
  }
};

els.deleteRoomBtn.onclick = async () => {
  if (collabRoomId === "default" || !confirmRoomAction(els.deleteRoomBtn, "确认删除?")) return;
  const deletedId = collabRoomId, generation = roomSelectionGeneration;
  els.deleteRoomBtn.dataset.busy = "true";
  els.deleteRoomBtn.disabled = true;
  els.deleteRoomBtn.textContent = "删除中...";
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "delete_room",
      roomId: deletedId,
    });
    if (res.ok !== true || res.deletedRoomId !== deletedId) throw new Error(String(res.error || "删除未获确认"));
    rewoundRooms.delete(deletedId);
    roomDrafts.delete(deletedId);
    paneCaches.delete(deletedId);
    setSplitRoomIds(splitRoomIds.filter((id) => id !== deletedId));
    renderedSplitKey = "";
    if (!isCurrentRoom(deletedId, generation)) return;
    collabItems = [];
    collabItemIndex.clear();
    ideItems = [];
    collabLiveCodexItems = [];
    collabLiveCodexIndex.clear();
    collabLastSeq = 0;
    lastKnownThreadUpdatedAt = 0;
    lastRenderedCount = 0;
    applyCollabRoomState(res, true);
    roomDrafts.delete(deletedId);
    setSelectedThread(collabCodexThreadId);
    populateThreadSelect();
    const nextRoom = collabRoomId, nextGeneration = roomSelectionGeneration;
    await loadThreadHistory(collabCodexThreadId);
    if (!isCurrentRoom(nextRoom, nextGeneration)) return;
    renderFeed(true);
    showTransientHint("已删除频道", 2600);
  } catch (err) {
    if (isCurrentRoom(deletedId, generation)) showTransientHint(`删除失败: ${String(err)}`, 4000);
  } finally {
    delete els.deleteRoomBtn.dataset.busy;
    els.deleteRoomBtn.disabled = collabRoomId === "default";
    els.deleteRoomBtn.textContent = "删除频道";
  }
};

async function syncCodexPermissions(): Promise<void> {
  const originRoomId = collabRoomId;
  const originGeneration = roomSelectionGeneration;
  const tid = collabCodexThreadId;
  const approval = els.liveApprovalSelect.value;
  const sandbox = els.liveSandboxSelect.value;
  els.liveApprovalSelect.disabled = true;
  els.liveSandboxSelect.disabled = true;
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "set_codex_permissions",
      roomId: originRoomId,
      threadId: tid,
      codexApprovalPolicy: approval,
      codexSandbox: sandbox,
    });
    if (!isCurrentRoom(originRoomId, originGeneration)) return;
    if (res.ok !== true) throw new Error(String(res.error || res.warning || "未确认权限更新"));
    if (res.room && typeof res.room === "object") {
      applyRoomFields(res.room as Record<string, unknown>, false);
    }
    if (res.threadPermissions) {
      applyThreadPermissions(res.threadPermissions);
    }
    syncPermissionSelects();
    if (res.warning) {
      showTransientHint(`权限热更新失败: ${String(res.warning)}`, 4000);
    } else {
      showTransientHint(tid ? "当前会话权限已实时生效" : "已保存新会话权限偏好", 2400);
    }
  } catch (err) {
    if (isCurrentRoom(originRoomId, originGeneration)) {
      syncPermissionSelects();
      showTransientHint(`权限切换失败: ${String(err)}`, 4000);
    }
  } finally {
    els.liveApprovalSelect.disabled = false;
    els.liveSandboxSelect.disabled = false;
  }
}

els.liveApprovalSelect.onchange = () => void syncCodexPermissions();
els.liveSandboxSelect.onchange = () => void syncCodexPermissions();

els.tzUtc8Btn.onclick = async () => {
  if (timeZoneMode === "utc8") return;
  if (!await saveRoomSettings({ timeZoneMode: "utc8" }, true)) return;
  renderFeed(true);
  void pollOnce();
  showTransientHint("已切换为北京时间 (UTC+8)", 2200);
};

els.tzLocalBtn.onclick = async () => {
  if (timeZoneMode === "local") return;
  if (!await saveRoomSettings({ timeZoneMode: "local" }, true)) return;
  renderFeed(true);
  void pollOnce();
  showTransientHint("已切换为系统本地时区", 2200);
};

els.forceReloadBtn.onclick = async () => {
  els.forceReloadBtn.disabled = true;
  const prevText = els.forceReloadBtn.textContent;
  els.forceReloadBtn.textContent = "重载中...";
  const context = viewGeneration;
  const request = ++snapshotGeneration;
  try {
    paneCaches.clear();
    renderedSplitKey = "";
    const snap = await callTool("codex_ui_snapshot", {
      roomId: collabRoomId,
      threadId: mode !== "collab" ? selectedThreadId : undefined,
      turnLimit: 8,
    });
    if (context !== viewGeneration || request !== snapshotGeneration) return;
    hydrateFromSnapshot(snap);
    const appliedContext = viewGeneration;
    if (getEffectiveSplitCount() >= 2) {
      await pollSecondarySplitRooms();
      if (appliedContext !== viewGeneration || request !== snapshotGeneration) return;
    }
    showTransientHint(`✓ 已完整重载多端协同台 v${pluginVersion}`, 2500);
  } catch (err) {
    showTransientHint(`重载失败: ${String(err)}`, 4000);
  } finally {
    els.forceReloadBtn.disabled = false;
    els.forceReloadBtn.textContent = prevText || "↻ 强制重载数据";
  }
};

els.focusClaudeBtn.onclick = async () => {
  els.focusClaudeBtn.disabled = true;
  try {
    const res = await callTool("collab_set_pipeline", { action: "focus_claude", roomId: collabRoomId });
    if (res.health) applyHealthBundle(res.health);
    const ca = res.claudeAction as Record<string, unknown> | undefined;
    showTransientHint(ca?.ok ? "已唤起 Claude 窗口" : String(ca?.hint || "无法唤起 Claude 窗口"), 3500);
  } catch (err) {
    showTransientHint(`唤起失败: ${String(err)}`, 4000);
  } finally {
    els.focusClaudeBtn.disabled = false;
  }
};

els.claudeEngineDesktopBtn.onclick = async () => {
  if (claudeEngine === "desktop") return;
  if (!await saveRoomSettings({ claudeEngine: "desktop" }, true)) return;
  showTransientHint("已切换为「Claude Desktop (App)」模式", 2400);
};

els.claudeEngineCliBtn.onclick = async () => {
  if (claudeEngine === "cli") return;
  if (!await saveRoomSettings({ claudeEngine: "cli" }, true)) return;
  showTransientHint("已切换为「Claude Code CLI (隔离后台)」模式", 2600);
};

els.codexEngineAppBtn.onclick = async () => {
  if (codexEngine === "app_server") return;
  if (!await saveRoomSettings({ codexEngine: "app_server" }, true)) return;
  showTransientHint("已切换为「Codex App-Server (常驻)」模式", 2400);
};

els.codexEngineCliBtn.onclick = async () => {
  if (codexEngine === "cli") return;
  if (!await saveRoomSettings({ codexEngine: "cli" }, true)) return;
  showTransientHint("已切换为「Codex CLI (codex exec)」模式", 2600);
};

els.resetCodexCliBtn.onclick = async () => {
  els.resetCodexCliBtn.disabled = true;
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "reset_codex_cli",
      roomId: collabRoomId,
    });
    if (res.room && typeof res.room === "object") {
      applyRoomFields(res.room as Record<string, unknown>, false);
    }
    codexCliSessionId = "";
    codexCliRunning = false;
    collabLiveCodexItems = [];
    updateModeChrome();
    showTransientHint("✓ 已重置 Codex CLI 上下文会话", 2400);
  } catch (err) {
    showTransientHint(`重置 Codex CLI 失败: ${String(err)}`, 4000);
  } finally {
    els.resetCodexCliBtn.disabled = false;
  }
};

els.claudePermReadonlyBtn.onclick = async () => {
  if (claudePermMode === "readonly_plan") return;
  if (!await saveRoomSettings({ claudePermMode: "readonly_plan" }, true)) return;
  showTransientHint("Claude 已切换为「仅只读规划」模式", 2400);
};

els.claudePermFullBtn.onclick = async () => {
  if (claudePermMode === "full_access") return;
  if (!await saveRoomSettings({ claudePermMode: "full_access" }, true)) return;
  showTransientHint("Claude 已解锁「全权限执行 (改代码+跑命令)」", 2600);
};

els.newClaudeChatBtn.onclick = async () => {
  els.newClaudeChatBtn.disabled = true;
  try {
    const action = claudeEngine === "cli" ? "new_claude_cli_session" : "new_claude_chat";
    const res = await callTool("collab_set_pipeline", { action, roomId: collabRoomId });
    if (res.health) applyHealthBundle(res.health);
    if (res.room && typeof res.room === "object") {
      applyRoomFields(res.room as Record<string, unknown>, false);
    }
    if (claudeEngine === "cli") {
      collabLiveClaudeItems = [];
      updateModeChrome();
      showTransientHint("✓ 已重置 Claude Code CLI 上下文会话", 2600);
    } else {
      const ca = res.claudeAction as Record<string, unknown> | undefined;
      showTransientHint(ca?.ok ? "已在 Claude 新开空白对话" : String(ca?.hint || "无法新开对话"), 3500);
    }
  } catch (err) {
    showTransientHint(`新开对话失败: ${String(err)}`, 4000);
  } finally {
    els.newClaudeChatBtn.disabled = false;
  }
};

els.agEngineIdeBtn.onclick = async () => {
  if (agEngine === "ide_chat") return;
  if (!await saveRoomSettings({ agEngine: "ide_chat" }, true)) return;
  await pollCollabOnce(false);
  renderFeed(true);
  showTransientHint("已切换为「联动 IDE 主对话」模式", 2400);
};

els.agEngineCliBtn.onclick = async () => {
  if (agEngine === "agy_cli") return;
  if (!await saveRoomSettings({ agEngine: "agy_cli" }, true)) return;
  renderFeed(true);
  showTransientHint("已切换为「内置 agy CLI」独立后台进程模式", 2400);
};

els.agSessionSelect.onchange = () => {
  const nextCid = els.agSessionSelect.value;
  if (agEngine === "ide_chat") {
    void saveRoomSettings({ agEngine: "ide_chat", agIdeConversationId: nextCid }, true).then(async (saved) => {
      if (!saved) return;
      await pollCollabOnce(false);
      renderFeed(true);
      showTransientHint(nextCid ? "✓ 已绑定并实时同步该 IDE 本地对话" : "已解除 IDE 对话绑定", 2400);
    });
    return;
  }
  void saveRoomSettings({ agConversationId: nextCid }, true).then((saved) => {
    if (!saved) return;
    showTransientHint(nextCid ? "已切换 Antigravity CLI 会话" : "下条消息将创建新 Antigravity CLI 会话", 2200);
  });
};

els.newAgSessionBtn.onclick = async () => {
  els.newAgSessionBtn.disabled = true;
  try {
    if (agEngine === "ide_chat") {
      if (agHealth.canCreateIdeConversation === false) {
        try {
          const res = await callTool("collab_set_pipeline", {
            action: "refresh_ide_conversations",
            roomId: collabRoomId,
          });
          if (Array.isArray(res.ideConversations)) ideConversations = res.ideConversations as IdeConversationSummary[];
          if (res.health) applyHealthBundle(res.health);
        } catch {
          await pollCollabOnce(false);
        }
        populateAgSessionSelect();
        updateModeChrome();
        els.agIdeHint.textContent = `已刷新左侧 IDE 对话列表（共 ${ideConversations.length} 个）。如需新建 IDE 对话，请先在左侧 Antigravity 点「+」，再点「↻ 刷新列表」选中绑定。`;
        showTransientHint(`✓ 已刷新左侧 IDE 对话列表（共 ${ideConversations.length} 个）`, 3200);
        return;
      }
      const res = await callTool("collab_set_pipeline", {
        action: "new_ide_conversation",
        roomId: collabRoomId,
      });
      if (Array.isArray(res.ideConversations)) ideConversations = res.ideConversations as IdeConversationSummary[];
      if (res.health) applyHealthBundle(res.health);
      if (res.ok === false || res.needsIdeManualNew) {
        agHealth.canCreateIdeConversation = false;
        populateAgSessionSelect();
        updateModeChrome();
        const errText = String(
          res.error || "当前 MCP 进程无权直接创建左侧 IDE 标签；请先在左侧 Antigravity 点「+」新建对话，再点「↻ 刷新列表」绑定。"
        );
        els.agIdeHint.textContent = errText;
        showTransientHint(errText, 5200);
        return;
      }
      if (Array.isArray(res.rooms)) rooms = res.rooms as RoomSummary[];
      if (res.room && typeof res.room === "object") {
        applyRoomFields(res.room as Record<string, unknown>, false);
      }
      await pollCollabOnce(false);
      updateModeChrome();
      renderFeed(true);
      showTransientHint("✓ 已新建并绑定本地 Antigravity IDE 对话", 2600);
      return;
    }
    const res = await callTool("collab_set_pipeline", {
      action: "new_ag_session",
      roomId: collabRoomId,
    });
    if (Array.isArray(res.rooms)) rooms = res.rooms as RoomSummary[];
    if (Array.isArray(res.agSessions)) agSessions = res.agSessions as AgSessionSummary[];
    if (res.health) applyHealthBundle(res.health);
    if (res.room && typeof res.room === "object") {
      applyRoomFields(res.room as Record<string, unknown>, false);
    }
    collabLiveAgItems = [];
    updateModeChrome();
    showTransientHint("✓ 已开启新的 Antigravity CLI 会话", 2600);
  } catch (err) {
    const msg = String(err);
    if (agEngine === "ide_chat" && /ANTIGRAVITY_LS_ADDRESS|ConversationService/i.test(msg)) {
      agHealth.canCreateIdeConversation = false;
      await pollCollabOnce(false).catch(() => {});
      populateAgSessionSelect();
      updateModeChrome();
      const friendly = "当前 MCP 进程无权直接创建左侧 IDE 标签；请先在左侧 Antigravity 点「+」新建对话，再点「↻ 刷新列表」绑定。";
      els.agIdeHint.textContent = friendly;
      showTransientHint(friendly, 5500);
    } else {
      showTransientHint(`新建会话失败: ${msg}`, 4500);
    }
  } finally {
    els.newAgSessionBtn.disabled = false;
  }
};

function selectCommanderTarget(nextTarget: "antigravity" | "claude" | "codex" | "dot" | "gemini", fromTopPill = false): void {
  if (mode === "rollout") return;
  if (mode === "claude" && nextTarget === "codex") return;
  if (mode === "bridge" && nextTarget === "claude") return;

  const patch: Record<string, unknown> = { defaultTarget: nextTarget };
  if (nextTarget === "antigravity" && (mode === "claude" || mode === "bridge")) {
    const executor = mode === "claude" ? "claude" : "codex";
    if (agExecutor !== executor) patch.agExecutor = executor;
  } else if ((nextTarget === "claude" && mode === "claude") || (nextTarget === "codex" && mode === "bridge")) {
    const useRelay = fromTopPill && collabPipelineMode !== "auto_relay_ag" && collabPipelineMode !== "plan_then_ag";
    if (useRelay || collabPipelineMode === "plan_then_exec" || collabPipelineMode === "auto_relay") {
      patch.pipelineMode = "auto_relay_ag";
    }
    if (useRelay && mode === "bridge" && !autoMentionAgOnCodexDone) patch.autoMentionAgOnCodexDone = true;
  }
  void saveRoomSettings(patch, true).then((saved) => {
    if (!saved) return;
    const handoff = nextTarget === "claude" || nextTarget === "codex" ? handoffHint(nextTarget) : "";
    showTransientHint(`已切换默认发送对象：${dispatchTargetName(nextTarget)}${handoff}`, 2600);
  });
}

function openEngineFieldSettings(opener: HTMLElement, fieldEl: HTMLElement | null): void {
  openSettings(opener);
  const panelName = fieldEl?.closest<HTMLElement>("[data-settings-panel]")?.dataset.settingsPanel || "engine";
  const targetTab = document.querySelector<HTMLButtonElement>(`.settings-tab[data-settings-tab="${panelName}"]`)
    || (document.getElementById("settingsTabEngine") as HTMLButtonElement | null);
  if (targetTab) targetTab.click();
  window.requestAnimationFrame(() => {
    fieldEl?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  });
}

function openDotEngineSettings(opener: HTMLElement): void {
  openEngineFieldSettings(opener, els.dotBridgeField);
}

function switchRoomCommander(nextCommander: "antigravity" | "claude" | "codex"): void {
  if (mode === "rollout") return;
  if (mode === "claude" && nextCommander === "codex") return;
  if (mode === "bridge" && nextCommander === "claude") return;

  const patch: Record<string, unknown> = {
    commander: nextCommander,
    defaultTarget: nextCommander,
  };
  if (agExecutor === nextCommander) {
    patch.agExecutor = mode === "claude" ? (nextCommander === "claude" ? "antigravity" : "claude")
      : mode === "bridge" ? (nextCommander === "codex" ? "antigravity" : "codex")
      : "auto";
  }

  const cmdLabel = getCommanderDisplayName(nextCommander);
  void saveRoomSettings(patch, true).then(async (saved) => {
    if (!saved) return;
    renderRouteTargetPopover();
    showTransientHint(`👑 已切换总指挥为：${cmdLabel}（默认发送对象与蜂群 @coordinator 已同步）`, 3000);
    try {
      await pollCollabOnce(false);
    } catch {
      // ignore transient poll errors
    }
  });
}

els.cmdAgBtn.onclick = () => switchRoomCommander("antigravity");
els.cmdClaudeBtn.onclick = () => switchRoomCommander("claude");
els.cmdCodexBtn.onclick = () => switchRoomCommander("codex");

els.targetAgBtn.onclick = () => selectCommanderTarget("antigravity", false);
els.targetClaudeBtn.onclick = () => selectCommanderTarget("claude", false);
els.targetCodexBtn.onclick = () => selectCommanderTarget("codex", false);
els.targetDotBtn.onclick = () => selectCommanderTarget("dot", false);
els.targetGeminiBtn.onclick = () => selectCommanderTarget("gemini", false);

els.dotTopBadge.onclick = () => {
  if (mode === "rollout") return;
  if (!dotHealth.ready) {
    openDotEngineSettings(els.dotTopBadge);
    return;
  }
  selectCommanderTarget("dot", true);
};
els.shellDockDotRow.onclick = () => {
  if (mode === "rollout") return;
  if (!dotHealth.ready) {
    openDotEngineSettings(els.shellDockDotRow);
    return;
  }
  selectCommanderTarget("dot", true);
};
els.geminiTopBadge.onclick = () => {
  if (mode === "rollout") return;
  if (!geminiHealth.ready) {
    openEngineFieldSettings(els.geminiTopBadge, els.geminiWebField);
    return;
  }
  selectCommanderTarget("gemini", true);
};
els.shellDockGeminiRow.onclick = () => {
  if (mode === "rollout") return;
  if (!geminiHealth.ready) {
    openEngineFieldSettings(els.shellDockGeminiRow, els.geminiWebField);
    return;
  }
  selectCommanderTarget("gemini", true);
};

els.dotRenewSubBtn.onclick = async () => {
  els.dotRenewSubBtn.disabled = true;
  els.dotBridgeHint.textContent = "正在向 Dot 发送 24h 订阅续订指令…";
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "dot_renew_subscription",
      roomId: collabRoomId,
    });
    if (res.dot) applyHealthBundle({ dot: res.dot });
    els.dotBridgeHint.textContent =
      res.ok === false
        ? `续订失败：${String(res.error || "请先确认网关与公网隧道在线")}`
        : "✓ 已发送 24h 续订指令给 Dot，稍后订阅倒计时将自动刷新。";
  } catch (err) {
    els.dotBridgeHint.textContent = `续订失败：${String(err)}`;
  } finally {
    els.dotRenewSubBtn.disabled = false;
  }
};

els.dotAutoWakeToggleBtn.onclick = async () => {
  els.dotAutoWakeToggleBtn.disabled = true;
  const nextVal = !dotHealth.autoWakeCommander;
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "dot_update_config",
      roomId: collabRoomId,
      dotConfig: { autoWakeCommander: nextVal },
    });
    if (res.dot) applyHealthBundle({ dot: res.dot });
    els.dotBridgeHint.textContent = nextVal
      ? "✓ 已开启：Dot 返回答复/停工求拍板时将自动唤醒当前频道指挥端。"
      : "已关闭面板发单后的自动唤醒（AG 派发给 Dot 的任务及正文 @提及仍会自动唤醒）。";
  } catch (err) {
    els.dotBridgeHint.textContent = `切换失败：${String(err)}`;
  } finally {
    els.dotAutoWakeToggleBtn.disabled = false;
  }
};

els.dotAutostartToggleBtn.onclick = async () => {
  els.dotAutostartToggleBtn.disabled = true;
  const nextEn = !dotHealth.autostartEnabled;
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "dot_set_autostart",
      roomId: collabRoomId,
      autostartEnabled: nextEn,
    });
    if (res.dot) applyHealthBundle({ dot: res.dot });
    els.dotBridgeHint.textContent =
      res.ok === false
        ? `设置开机自启失败：${String(res.error || "未知错误")}`
        : nextEn
          ? "✓ 已写入当前用户 Windows 登录自启（WScript 静默零黑框，无需管理员权限）。"
          : "已关闭 Windows 登录静默自启。";
  } catch (err) {
    els.dotBridgeHint.textContent = `设置开机自启失败：${String(err)}`;
  } finally {
    els.dotAutostartToggleBtn.disabled = false;
  }
};

els.geminiLaunchBtn.onclick = async () => {
  els.geminiLaunchBtn.disabled = true;
  const currentlyHeadless = Boolean(geminiHealth.browserRunning && geminiHealth.runningHeadless);
  const wantSilent = !currentlyHeadless && Boolean(geminiHealth.headlessMode) && !geminiHealth.browserRunning;
  els.geminiWebHint.textContent = currentlyHeadless
    ? "正在从后台静默切换为可见浏览器窗口…"
    : wantSilent
      ? "正在后台无窗口静默启动专用 Gemini 浏览器…"
      : "正在启动或唤起独立专用 Gemini 浏览器窗口…";
  try {
    const payload: Record<string, unknown> = {
      action: "gemini_launch_browser",
      roomId: collabRoomId,
    };
    if (currentlyHeadless) payload.headless = false;
    const res = await callTool("collab_set_pipeline", payload);
    if (res.gemini) applyHealthBundle({ gemini: res.gemini });
    els.geminiWebHint.textContent =
      res.ok === false
        ? `启动失败：${String(res.error || "未知错误")}`
        : geminiHealth.ready
          ? geminiHealth.runningHeadless
            ? "✓ 专用 Gemini 已在后台静默就绪（无窗口、不占任务栏），可直接对话！"
            : "✓ 专用 Gemini 窗口已登录就绪，可直接输入 @gemini 对话！"
          : "✓ 专用窗口已打开，请在窗口内登录一次 Google 账号，随后点「↻ 检测」。";
  } catch (err) {
    els.geminiWebHint.textContent = `启动失败：${String(err)}`;
  } finally {
    els.geminiLaunchBtn.disabled = false;
  }
};

els.geminiCloseBtn.onclick = async () => {
  els.geminiCloseBtn.disabled = true;
  els.geminiWebHint.textContent = "正在安全关闭专用 Gemini 浏览器（保留登录态）…";
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "gemini_close_browser",
      roomId: collabRoomId,
    });
    if (res.gemini) applyHealthBundle({ gemini: res.gemini });
    els.geminiWebHint.textContent =
      res.ok === false
        ? `关闭失败：${String(res.error || "")}`
        : geminiHealth.headlessMode
          ? "✓ 已关闭专用浏览器进程；下次给 Gemini 发消息时会自动后台静默唤醒。"
          : "✓ 已关闭专用浏览器窗口，登录态已保存。";
  } catch (err) {
    els.geminiWebHint.textContent = `关闭失败：${String(err)}`;
  } finally {
    els.geminiCloseBtn.disabled = false;
  }
};

els.geminiHeadlessToggleBtn.onclick = async () => {
  els.geminiHeadlessToggleBtn.disabled = true;
  const next = !Boolean(geminiHealth.headlessMode);
  els.geminiWebHint.textContent = next
    ? "正在切换为后台静默运行（关闭可见窗口并无窗口后台启动）…"
    : "正在关闭后台静默运行偏好…";
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "gemini_set_headless",
      roomId: collabRoomId,
      headlessMode: next,
    });
    if (res.gemini) applyHealthBundle({ gemini: res.gemini });
    els.geminiWebHint.textContent =
      res.ok === false
        ? `切换失败：${String(res.error || "")}`
        : next
          ? geminiHealth.ready
            ? "✓ 已开启后台静默运行！可见窗口已关闭，Gemini 在后台无窗口常驻就绪。"
            : "✓ 已开启后台静默启动（若未登录请先点「显示窗口」登录一次）。"
          : "✓ 已关闭后台静默启动，下次点「打开窗口」将显示可见窗口。";
  } catch (err) {
    els.geminiWebHint.textContent = `切换失败：${String(err)}`;
  } finally {
    els.geminiHeadlessToggleBtn.disabled = false;
  }
};

async function applyGeminiWebModelSelection(model: string, thinkingLevel: string): Promise<void> {
  els.geminiModelSelect.disabled = true;
  els.geminiThinkingSeg.querySelectorAll<HTMLButtonElement>("[data-gemini-thinking]").forEach((b) => {
    b.disabled = true;
  });
  try {
    const payload: Record<string, unknown> = {
      action: "gemini_set_model",
      roomId: collabRoomId,
    };
    if (model) payload.geminiModel = model;
    if (thinkingLevel) payload.geminiThinkingLevel = thinkingLevel;
    const res = await callTool("collab_set_pipeline", payload);
    if (res.gemini) applyHealthBundle({ gemini: res.gemini });
    if (res.ok === false) {
      showTransientHint(`切换 Gemini 模型失败：${String(res.error || "未知错误")}`, 3200);
    } else if (res.liveApplied) {
      const mDisp = String(res.model || model || "").trim();
      const tDisp = String(res.thinkingLevel || thinkingLevel || "").trim();
      showTransientHint(`✓ Gemini 网页端已切换为 ${mDisp || "目标模型"}${tDisp ? `（思考:${tDisp}）` : ""}`, 2400);
    } else {
      showTransientHint("✓ 已保存偏好，将在 Gemini 网页端就绪后自动应用", 2600);
    }
  } catch (err) {
    showTransientHint(`切换 Gemini 模型失败：${String(err)}`, 3200);
  } finally {
    els.geminiModelSelect.disabled = false;
    els.geminiThinkingSeg.querySelectorAll<HTMLButtonElement>("[data-gemini-thinking]").forEach((b) => {
      b.disabled = false;
    });
  }
}

els.geminiModelSelect.onchange = () => {
  const chosen = els.geminiModelSelect.value.trim();
  if (chosen) void applyGeminiWebModelSelection(chosen, "");
};

els.geminiThinkingSeg.querySelectorAll<HTMLButtonElement>("[data-gemini-thinking]").forEach((btn) => {
  btn.onclick = () => {
    const lvl = (btn.dataset.geminiThinking || "").trim();
    if (lvl) void applyGeminiWebModelSelection("", lvl);
  };
});

if (els.geminiPermSeg) {
  els.geminiPermSeg.querySelectorAll<HTMLButtonElement>("[data-gemini-perm]").forEach((btn) => {
    btn.onclick = async () => {
      const nextPerm = (btn.dataset.geminiPerm || "").trim();
      if (!nextPerm) return;
      try {
        const res = await callTool("collab_set_pipeline", {
          action: "gemini_update_config",
          roomId: collabRoomId,
          geminiConfig: { workspacePermission: nextPerm },
        });
        if (res.gemini) applyHealthBundle({ gemini: res.gemini });
        const lbl = nextPerm === "chat_only" ? "纯聊天" : nextPerm === "read_only" ? "只读工作区" : "读写工作区";
        showTransientHint(`✓ Gemini 网页端权限已切换为「${lbl}」`, 2400);
      } catch (err) {
        showTransientHint(`切换 Gemini 文件权限失败：${String(err)}`, 3200);
      }
    };
  });
}

els.geminiRefreshModelsBtn.onclick = async () => {
  els.geminiRefreshModelsBtn.disabled = true;
  const orig = els.geminiRefreshModelsBtn.textContent || "同步列表";
  els.geminiRefreshModelsBtn.textContent = "同步中…";
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "gemini_list_models",
      roomId: collabRoomId,
    });
    if (res.gemini) applyHealthBundle({ gemini: res.gemini });
    showTransientHint(
      res.ok === false
        ? `同步模型列表失败：${String(res.error || "")}`
        : `✓ 已从 Gemini 网页同步 ${(Array.isArray(res.models) ? res.models.length : 0) || "最新"} 个模型`,
      2200
    );
  } catch (err) {
    showTransientHint(`同步模型列表失败：${String(err)}`, 2800);
  } finally {
    els.geminiRefreshModelsBtn.disabled = false;
    els.geminiRefreshModelsBtn.textContent = orig;
  }
};

els.geminiNewChatBtn.onclick = async () => {
  els.geminiNewChatBtn.disabled = true;
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "gemini_new_chat",
      roomId: collabRoomId,
    });
    if (res.gemini) applyHealthBundle({ gemini: res.gemini });
    els.geminiWebHint.textContent =
      res.ok === false ? `新建对话失败：${String(res.error || "")}` : "✓ 已在专用浏览器新开 Gemini 对话。";
  } catch (err) {
    els.geminiWebHint.textContent = `新建对话失败：${String(err)}`;
  } finally {
    els.geminiNewChatBtn.disabled = false;
  }
};

els.geminiRefreshBtn.onclick = async () => {
  els.geminiRefreshBtn.disabled = true;
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "gemini_get_status",
      roomId: collabRoomId,
    });
    if (res.gemini) applyHealthBundle({ gemini: res.gemini });
    els.geminiWebHint.textContent = geminiHealth.ready
      ? "✓ Gemini 网页端已登录就绪！"
      : geminiHealth.lastError || "请先启动专用窗口并完成登录。";
  } catch (err) {
    els.geminiWebHint.textContent = `检测失败：${String(err)}`;
  } finally {
    els.geminiRefreshBtn.disabled = false;
  }
};

els.geminiSaveConfigBtn.onclick = async () => {
  els.geminiSaveConfigBtn.disabled = true;
  const p = Number(els.geminiCdpPortInput.value) || 9225;
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "gemini_update_config",
      roomId: collabRoomId,
      geminiConfig: { enabled: true, cdpPort: p },
    });
    if (res.gemini) applyHealthBundle({ gemini: res.gemini });
    els.geminiWebHint.textContent = `✓ 已保存专用 CDP 端口 ${geminiHealth.cdpPort}。`;
  } catch (err) {
    els.geminiWebHint.textContent = `保存失败：${String(err)}`;
  } finally {
    els.geminiSaveConfigBtn.disabled = false;
  }
};

els.remoteMcpPermSeg.querySelectorAll<HTMLButtonElement>("[data-remote-perm]").forEach((btn) => {
  btn.onclick = async () => {
    const nextPerm = btn.dataset.remotePerm;
    if (!nextPerm) return;
    try {
      const res = await callTool("collab_set_pipeline", {
        action: "remote_mcp_update_config",
        roomId: collabRoomId,
        remoteMcpConfig: { permissionLevel: nextPerm },
      });
      if (res.remoteMcp) applyHealthBundle({ remoteMcp: res.remoteMcp });
      els.remoteMcpHint.textContent = `✓ 已实时切换远程权限档位为「${btn.textContent}」，无需重新配对。`;
    } catch (err) {
      els.remoteMcpHint.textContent = `切换权限失败：${String(err)}`;
    }
  };
});

els.remoteMcpStrictApprovalBtn.onclick = async () => {
  const nextVal = !remoteMcpHealth.strictApprovals;
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "remote_mcp_update_config",
      roomId: collabRoomId,
      remoteMcpConfig: { strictApprovals: nextVal },
    });
    if (res.remoteMcp) applyHealthBundle({ remoteMcp: res.remoteMcp });
    els.remoteMcpHint.textContent = nextVal
      ? "✓ 已开启高风险操作本机审批卡（60s 超时自动拒绝）。"
      : "已关闭高风险操作审批卡（远程写入/命令将直接执行，请谨慎）。";
  } catch (err) {
    els.remoteMcpHint.textContent = `更新失败：${String(err)}`;
  }
};

els.remoteMcpEmergencyStopBtn.onclick = async () => {
  const nextStop = !remoteMcpHealth.emergencyStop;
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "remote_mcp_toggle_stop",
      roomId: collabRoomId,
      emergencyStop: nextStop,
    });
    if (res.remoteMcp) applyHealthBundle({ remoteMcp: res.remoteMcp });
    showTransientHint(nextStop ? "⛔ 远程聚合 MCP 已急停" : "✓ 已解除远程急停", 2200);
  } catch (err) {
    els.remoteMcpHint.textContent = `操作失败：${String(err)}`;
  }
};

els.remoteMcpRefreshBtn.onclick = async () => {
  els.remoteMcpRefreshBtn.disabled = true;
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "remote_mcp_get_status",
      roomId: collabRoomId,
    });
    if (res.remoteMcp) applyHealthBundle({ remoteMcp: res.remoteMcp });
  } catch (err) {
    els.remoteMcpHint.textContent = `刷新失败：${String(err)}`;
  } finally {
    els.remoteMcpRefreshBtn.disabled = false;
  }
};

function flashCopyButton(btn: HTMLButtonElement, idleLabel: string, ok: boolean): void {
  btn.textContent = ok ? "✓ 已复制" : "复制受限";
  window.setTimeout(() => {
    btn.textContent = idleLabel;
  }, 1600);
}

els.remoteMcpCopyUrlBtn.onclick = async () => {
  const baseUrl = (els.remoteMcpPublicUrlInput.value || "").trim().replace(/\/+$/, "");
  const url = remoteMcpHealth.mcpEndpoint || (baseUrl ? `${baseUrl}/mcp` : "");
  if (!url) {
    showTransientHint("请先在高级连接配置中填写并保存公网 MCP 域名", 2800);
    return;
  }
  const ok = await copyTextToClipboard(url);
  flashCopyButton(els.remoteMcpCopyUrlBtn, "📋 复制 URL", ok);
  if (ok) {
    showTransientHint(`✓ 已复制 MCP URL: ${url}`, 2400);
    els.remoteMcpHint.textContent = `✓ 已复制 ${url}，粘贴到 Gemini「个性化智能服务 → 已关联应用 → 添加自定义应用」即可。`;
  } else {
    els.remoteMcpHint.textContent = `请手动复制 MCP URL：${url}`;
  }
};

els.remoteMcpCopyCodeBtn.onclick = async () => {
  const code = remoteMcpHealth.pairing.code || "";
  if (!code || code === "------") return;
  const ok = await copyTextToClipboard(code);
  flashCopyButton(els.remoteMcpCopyCodeBtn, "📋 复制码", ok);
  if (ok) {
    showTransientHint(`✓ 已复制 6 位配对码: ${code}`, 2200);
    els.remoteMcpHint.textContent = `✓ 已复制 6 位一次性配对码：${code}`;
  } else {
    els.remoteMcpHint.textContent = `当前 6 位配对码：${code}`;
  }
};

els.remoteMcpRotateCodeBtn.onclick = async () => {
  els.remoteMcpRotateCodeBtn.disabled = true;
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "remote_mcp_rotate_code",
      roomId: collabRoomId,
    });
    if (res.remoteMcp) applyHealthBundle({ remoteMcp: res.remoteMcp });
    showTransientHint(`已生成新配对码: ${remoteMcpHealth.pairing.code}`, 2200);
  } catch (err) {
    els.remoteMcpHint.textContent = `换码失败：${String(err)}`;
  } finally {
    els.remoteMcpRotateCodeBtn.disabled = false;
  }
};

els.remoteMcpSaveBtn.onclick = async () => {
  els.remoteMcpSaveBtn.disabled = true;
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "remote_mcp_update_config",
      roomId: collabRoomId,
      remoteMcpConfig: {
        enabled: true,
        publicUrl: els.remoteMcpPublicUrlInput.value.trim(),
        deskuseExePath: els.remoteMcpDeskusePathInput.value.trim(),
      },
    });
    if (res.remoteMcp) applyHealthBundle({ remoteMcp: res.remoteMcp });
    els.remoteMcpHint.textContent = `✓ 已保存远程 MCP 设置（入口：${remoteMcpHealth.mcpEndpoint}）。`;
  } catch (err) {
    els.remoteMcpHint.textContent = `保存失败：${String(err)}`;
  } finally {
    els.remoteMcpSaveBtn.disabled = false;
  }
};

els.dotSaveConfigBtn.onclick = async () => {
  els.dotSaveConfigBtn.disabled = true;
  els.dotBridgeHint.textContent = "正在保存配置并检测 Dot 网关连通性…";
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "dot_update_config",
      roomId: collabRoomId,
      dotConfig: {
        enabled: true,
        bridgeUrl: els.dotBridgeUrlInput.value.trim() || "http://127.0.0.1:8765",
        channel: els.dotChannelInput.value.trim() || "default",
        publicUrl: els.dotPublicUrlInput.value.trim(),
      },
    });
    if (res.dot && typeof res.dot === "object") {
      applyHealthBundle({ dot: res.dot });
    }
    els.dotBridgeHint.textContent = dotHealth.ready
      ? `✓ 已连通 Dot（频道 ${dotHealth.channel} 订阅正常）`
      : dotHealth.online
        ? "本地网关已通，请点击「📋 订阅词」发给 Dot 激活订阅。"
        : `未连通本地网关：${dotHealth.lastError || "请先点击「▶ 启动网关」"}`;
  } catch (err) {
    els.dotBridgeHint.textContent = `保存失败：${String(err)}`;
  } finally {
    els.dotSaveConfigBtn.disabled = false;
  }
};

els.dotStartGatewayBtn.onclick = async () => {
  els.dotStartGatewayBtn.disabled = true;
  els.dotBridgeHint.textContent = "正在后台拉起 dots-bridge 与 VPS SSH 反向隧道…";
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "dot_start_gateway",
      roomId: collabRoomId,
    });
    if (res.dot && typeof res.dot === "object") {
      applyHealthBundle({ dot: res.dot });
    }
    if (res.ok === false) {
      els.dotBridgeHint.textContent = `启动失败：${String(res.error || "未知错误")}`;
    } else {
      els.dotBridgeHint.textContent = dotHealth.ready
        ? "✓ 网关与隧道在线，Dot 已就绪！"
        : dotHealth.online
          ? "✓ 网关已启动（待 Dot 订阅频道）。"
          : "已触发启动脚本，约 3 秒后点「保存并检测」复核状态。";
    }
  } catch (err) {
    els.dotBridgeHint.textContent = `启动失败：${String(err)}`;
  } finally {
    els.dotStartGatewayBtn.disabled = false;
  }
};

els.dotTestPingBtn.onclick = async () => {
  els.dotTestPingBtn.disabled = true;
  els.dotBridgeHint.textContent = "正在向 Dot 发送测试消息…";
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "dot_test_ping",
      roomId: collabRoomId,
    });
    if (res.dot && typeof res.dot === "object") {
      applyHealthBundle({ dot: res.dot });
    }
    if (res.ok === false) {
      els.dotBridgeHint.textContent = `测试失败：${String(res.error || "请先确认网关在线")}`;
    } else {
      els.dotBridgeHint.textContent = "✓ 测试消息已发往 Dot，关闭设置后即可在当前频道看到实时回复。";
      await pollCollabOnce(false);
    }
  } catch (err) {
    els.dotBridgeHint.textContent = `测试失败：${String(err)}`;
  } finally {
    els.dotTestPingBtn.disabled = false;
  }
};

els.dotCopySubPromptBtn.onclick = async () => {
  const txt =
    dotHealth.subscriptionPrompt ||
    `请先调用 dots-bridge 的 get_current_user 检查连接，然后订阅 app.message.created 事件（channel="${dotHealth.channel || "default"}"）。`;
  const ok = await copyTextToClipboard(txt);
  flashCopyButton(els.dotCopySubPromptBtn, "📋 订阅词", ok);
  if (ok) {
    els.dotBridgeHint.textContent = "✓ 已复制新版订阅/续订指令，直接粘贴发给你的 Dot 即可。";
    showTransientHint("✓ 已复制 Dot 订阅指令", 2200);
  } else {
    els.dotBridgeHint.textContent = txt;
  }
};

els.agTopBadge.onclick = () => {
  if (mode !== "rollout") selectCommanderTarget("antigravity", true);
};
els.agTopBadge.oncontextmenu = (ev) => {
  if (els.agTopBadge.matches(".sw-service-running, .sw-service-warning")) {
    ev.preventDefault();
    swarmUi?.openVendor("antigravity", els.agTopBadge);
  }
};
els.claudeTopBadge.onclick = () => {
  if (mode === "collab" || mode === "claude") selectCommanderTarget("claude", true);
};
els.claudeTopBadge.oncontextmenu = (ev) => {
  if (els.claudeTopBadge.matches(".sw-service-running, .sw-service-warning")) {
    ev.preventDefault();
    swarmUi?.openVendor("claude", els.claudeTopBadge);
  }
};
els.codexTopBadge.onclick = () => {
  if (mode === "collab" || mode === "bridge") selectCommanderTarget("codex", true);
};
els.codexTopBadge.oncontextmenu = (ev) => {
  if (els.codexTopBadge.matches(".sw-service-running, .sw-service-warning")) {
    ev.preventDefault();
    swarmUi?.openVendor("codex", els.codexTopBadge);
  }
};

els.agExecAgBtn.onclick = () => {
  void saveRoomSettings({ agExecutor: "antigravity" }, true).then((saved) => {
    if (!saved) return;
    showTransientHint(`${getCommanderDisplayName()} 默认执行端已设为：Antigravity`, 2200);
  });
};

els.agExecCodexBtn.onclick = () => {
  void saveRoomSettings({ agExecutor: "codex" }, true).then((saved) => {
    if (!saved) return;
    showTransientHint(`${getCommanderDisplayName()} 默认执行端已设为：Codex`, 2200);
  });
};

els.agExecClaudeBtn.onclick = () => {
  const patch: Record<string, unknown> = { agExecutor: "claude" };
  let unlocked = false;
  if (claudePermMode === "readonly_plan") {
    patch.claudePermMode = "full_access";
    unlocked = true;
  }
  void saveRoomSettings(patch, true).then((saved) => {
    if (!saved) return;
    showTransientHint(
      unlocked
        ? `${getCommanderDisplayName()} 默认执行端已设为 Claude，并已自动解锁「全权限执行」`
        : `${getCommanderDisplayName()} 默认执行端已设为：Claude`,
      2800
    );
  });
};

els.agExecAutoBtn.onclick = () => {
  void saveRoomSettings({ agExecutor: "auto" }, true).then((saved) => {
    if (!saved) return;
    showTransientHint(`${getCommanderDisplayName()} 已切换为：三端自由编排`, 2200);
  });
};

const dispatchPolicyNames = { auto: "自动批准", critical: "派单前确认", step: "逐轮确认" } as const;
type DispatchPolicy = keyof typeof dispatchPolicyNames;
const policyButtons = { auto: els.agOrchAutoBtn, critical: els.agOrchConfirmBtn, step: els.agOrchStepBtn };
const policyWrites = new Set<string>();

function currentDispatchPolicy(): DispatchPolicy {
  const policy = confirmedSettings?.dispatchPolicy;
  if (policy === "auto" || policy === "critical" || policy === "step") return policy;
  return agOrchestrateMode === "confirm_before_dispatch" ? "critical" : "auto";
}

function syncDispatchPolicy(): void {
  const selected = currentDispatchPolicy();
  const ready = confirmedSettings?.id === collabRoomId;
  const saving = policyWrites.has(collabRoomId);
  for (const [key, btn] of Object.entries(policyButtons)) {
    const active = ready && key === selected;
    btn.classList.toggle("active", active);
    if (btn.getAttribute("aria-pressed") !== String(active)) btn.setAttribute("aria-pressed", String(active));
    if (btn.disabled !== (!ready || saving)) btn.disabled = !ready || saving;
  }
  const details = {
    auto: "新派单、添加成员、补位和重试会自动启动并消耗模型用量。规划完成后自动派发，仍由独立验收员复核。",
    critical: "先规划再派发时分两次确认，第一次启动只读规划，第二次核对分工。直接派单只确认一次。",
    step: "除派单确认外，规划、执行和验收成员每轮工作前也会请求确认。主动私聊及辅助成员除外。",
  };
  syncLabel(els.dispatchPolicyHint, !ready ? "正在读取频道设置…" : saving ? "正在保存…" :
    `${getActiveRoomName()} · ${dispatchPolicyNames[selected]}。 ${details[selected]}`);
}

async function selectDispatchPolicy(next: DispatchPolicy): Promise<void> {
  const rid = collabRoomId, generation = roomSelectionGeneration;
  if (confirmedSettings?.id !== rid || policyWrites.has(rid) || next === currentDispatchPolicy()) return;
  if (next === "auto" && !window.confirm(`为「${getActiveRoomName()}」启用自动批准？\n新派单、补位和重试会自动启动并消耗模型用量。已有待批卡保持不变，合入和推送仍需单独确认。`)) return;
  if (!isCurrentRoom(rid, generation)) return;
  policyWrites.add(rid);
  syncDispatchPolicy();
  try {
    if (await saveRoomSettings({ dispatchPolicy: next }, true, rid, generation)) {
      showTransientHint(`本频道已切换为${dispatchPolicyNames[next]}，已有待批卡保持不变。`, 3200);
    }
  } finally {
    policyWrites.delete(rid);
    if (collabRoomId === rid) syncDispatchPolicy();
  }
}

for (const key of Object.keys(policyButtons) as DispatchPolicy[]) {
  policyButtons[key].onclick = () => void selectDispatchPolicy(key);
}

const commitPolicyNames = { manual: "手动核对", auto: "自动提交", auto_review: "自动提交并送验" } as const;
type CommitPolicy = keyof typeof commitPolicyNames;
const commitWrites = new Set<string>();
let dialogCommitField: HTMLElement | null = null;

function currentCommitPolicy(): CommitPolicy | null {
  const policy = confirmedSettings?.commitPolicy;
  if (confirmedSettings?.id !== collabRoomId) return null;
  return policy === "auto" || policy === "auto_review" || policy === "manual" ? policy : null;
}

function syncCommitPolicy(): void {
  const selected = currentCommitPolicy(), saving = commitWrites.has(collabRoomId);
  const description = selected === "auto_review" ? "提交后送原只读验收员，会消耗模型用量。" :
    selected === "auto" ? "只提交到本席本地分支，交验需手动发起。" : "交接后，可逐席核对分支和文件再提交。";
  const hint = !selected ? "正在读取本频道提交方式…" : saving ? "正在保存…" :
    getActiveRoomName() + " · " + description + "仅限新执行轮次，已有改动不补交。不会自动合入或推送。";
  for (const field of [els.workerCommitField, dialogCommitField]) {
    if (!field) continue;
    for (const btn of field.querySelectorAll<HTMLButtonElement>("button[data-commit-policy]")) {
      const active = btn.dataset.commitPolicy === selected;
      btn.classList.toggle("active", active);
      if (btn.getAttribute("aria-pressed") !== String(active)) btn.setAttribute("aria-pressed", String(active));
      if (btn.disabled !== (!selected || saving)) btn.disabled = !selected || saving;
    }
    syncLabel(field.querySelector<HTMLElement>(".settings-desc")!, hint);
  }
}

async function selectCommitPolicy(next: CommitPolicy): Promise<void> {
  const rid = collabRoomId, generation = roomSelectionGeneration, current = currentCommitPolicy();
  if (!current || commitWrites.has(rid) || current === next) return;
  const review = next === "auto_review" ? "提交后将送原独立验收员复核，会消耗模型用量。" : "交验仍需手动发起。";
  if (next !== "manual" && !window.confirm("为「" + getActiveRoomName() + "」开启" + commitPolicyNames[next] +
      "？\n仅处理新一轮执行员在干净独立工作树中交付的文件，提交到本席本地分支。" +
      review + "\n已有改动不补交，不自动合入或推送。")) return;
  if (!isCurrentRoom(rid, generation)) return;
  commitWrites.add(rid);
  syncCommitPolicy();
  try {
    if (await saveRoomSettings({commitPolicy:next}, true, rid, generation)) {
      showTransientHint("本频道已切换为" + commitPolicyNames[next] + "，已有改动保持原样。", 3200);
    }
  } finally {
    commitWrites.delete(rid);
    if (collabRoomId === rid) syncCommitPolicy();
  }
}

function bindCommitPolicy(field: HTMLElement): void {
  for (const btn of field.querySelectorAll<HTMLButtonElement>("button[data-commit-policy]")) {
    btn.onclick = () => void selectCommitPolicy(btn.dataset.commitPolicy as CommitPolicy);
  }
}
bindCommitPolicy(els.workerCommitField);

function createDialogCommitField(): HTMLElement {
  dialogCommitField = els.workerCommitField.cloneNode(true) as HTMLElement;
  dialogCommitField.removeAttribute("id");
  bindCommitPolicy(dialogCommitField);
  syncCommitPolicy();
  return dialogCommitField;
}

els.agPermReadonlyBtn.onclick = () => {
  agPermMode = "readonly_commander";
  void saveRoomSettings({ agPermMode: "readonly_commander" });
};

els.agPermFullBtn.onclick = () => {
  agPermMode = "full_access";
  void saveRoomSettings({ agPermMode: "full_access" });
};

els.agModelSelect.onchange = () => {
  agModel = els.agModelSelect.value || DEFAULT_AG_MODEL;
  void saveRoomSettings({ agModel });
};

els.agEffortSelect.onchange = () => {
  agEffort = els.agEffortSelect.value;
  void saveRoomSettings({ agEffort });
};

els.pipelineSelect.onchange = () => {
  collabPipelineMode = els.pipelineSelect.value;
  const patch: Record<string, unknown> = { pipelineMode: collabPipelineMode };
  if (mode === "bridge" && collabPipelineMode === "auto_relay_ag" && !autoMentionAgOnCodexDone) {
    autoMentionAgOnCodexDone = true;
    patch.autoMentionAgOnCodexDone = true;
  }
  updateModeChrome();
  void saveRoomSettings(patch);
};

els.autoMentionAgToggleBtn.onclick = () => {
  autoMentionAgOnCodexDone = !autoMentionAgOnCodexDone;
  syncSettingsControls();
  void saveRoomSettings({ autoMentionAgOnCodexDone }, true).then((saved) => {
    if (!saved) return;
    showTransientHint(
      autoMentionAgOnCodexDone
        ? `已开启向 @${getCommanderShortTag()} 自动汇报进度`
        : `已关闭自动汇报（显式 @${getCommanderShortTag()} 仍会唤醒指挥）`,
      2600
    );
  });
};

els.maxRelayHopsSelect.onchange = () => {
  const nextVal = Math.max(0, parseInt(els.maxRelayHopsSelect.value || "8", 10) || 0);
  maxRelayHops = nextVal;
  syncSettingsControls();
  void saveRoomSettings({ maxRelayHops }, true).then((saved) => {
    if (!saved) return;
    showTransientHint(
      maxRelayHops === 0
        ? "AI 自动接力上限已设为无上限"
        : `AI 自动接力上限已设为最多 ${maxRelayHops} 次`,
      2200
    );
  });
};

async function syncClaudeModelSetting(): Promise<void> {
  if (claudeEngine === "cli") {
    if (!await saveRoomSettings({ claudeModel, claudeEffort }, true)) return;
    const lbl = [claudeModel || "默认模型", claudeEffort].filter(Boolean).join(" · ");
    showTransientHint(`Claude CLI 已设为 ${lbl}`, 2200);
    return;
  }
  els.claudeModelSelect.disabled = true;
  els.claudeEffortSelect.disabled = true;
  const roomId = collabRoomId;
  const generation = roomSelectionGeneration;
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "set_claude_model",
      roomId,
      claudeModel,
      claudeEffort,
    });
    if (!isCurrentRoom(roomId, generation)) return;
    if (res.ok !== true) throw new Error(String(res.error || "未确认 Claude 模型更新"));
    if (Array.isArray(res.rooms)) rooms = res.rooms as RoomSummary[];
    if (res.room && typeof res.room === "object") {
      applyRoomFields(res.room as Record<string, unknown>, false);
    }
    if (res.health) applyHealthBundle(res.health);
    updateModeChrome();
    const ca = res.claudeAction as Record<string, unknown> | undefined;
    if (ca && ca.ok === false) {
      showTransientHint(String(ca.hint || ca.error || "Claude 模型切换失败"), 4500);
    } else if (!claudeModel && !claudeEffort) {
      showTransientHint("Claude 已设为跟随窗口当前", 2200);
    } else {
      const label = [claudeModel, claudeEffort].filter(Boolean).join(" · ");
      showTransientHint(`Claude 已切换为 ${label}`, 2600);
    }
  } catch (err) {
    if (isCurrentRoom(roomId, generation)) {
      if (confirmedSettings?.id === roomId) applyRoomFields(confirmedSettings, false);
      updateModeChrome();
      showTransientHint(`Claude 模型切换失败: ${String(err)}`, 4000);
    }
  } finally {
    els.claudeModelSelect.disabled = false;
    els.claudeEffortSelect.disabled = false;
  }
}

els.claudeModelSelect.onchange = () => {
  claudeModel = els.claudeModelSelect.value;
  void syncClaudeModelSetting();
};

els.claudeEffortSelect.onchange = () => {
  claudeEffort = els.claudeEffortSelect.value;
  void syncClaudeModelSetting();
};

els.codexModelSelect.onchange = () => {
  codexModel = els.codexModelSelect.value;
  populateEffortSelect();
  if (els.codexEffortSelect.value !== codexEffort) {
    codexEffort = els.codexEffortSelect.value;
  }
  void saveRoomSettings({ codexModel, codexEffort });
};

els.codexEffortSelect.onchange = () => {
  codexEffort = els.codexEffortSelect.value;
  void saveRoomSettings({ codexEffort });
};

function syncCodexServiceTierUi(): void {
  if (!els.codexServiceTierSeg) return;
  els.codexServiceTierSeg.querySelectorAll<HTMLButtonElement>("[data-codex-tier]").forEach((btn) => {
    btn.classList.toggle("active", (btn.dataset.codexTier || "") === codexServiceTier);
  });
  if (els.codexServiceTierHint) {
    const cfgTier = (configDefaults.serviceTier || "").trim();
    const map: Record<string, string> = {
      "": cfgTier ? `跟随 config.toml（当前 ${cfgTier}）` : "跟随 config.toml 或引擎默认档位",
      default: "当前：标准档位 (default)",
      flex: "当前：省额档位 (flex)",
      fast: "当前：⚡ Fast 快速档位（高消耗）",
      priority: "当前：⚡ Priority 优先档位（高消耗）",
    };
    syncLabel(els.codexServiceTierHint, map[codexServiceTier] || `当前：${codexServiceTier}`);
  }
}

if (els.codexServiceTierSeg) {
  els.codexServiceTierSeg.querySelectorAll<HTMLButtonElement>("[data-codex-tier]").forEach((btn) => {
    btn.onclick = async () => {
      const nextTier = (btn.dataset.codexTier || "").trim();
      if (!await saveRoomSettings({ codexServiceTier: nextTier }, true)) return;
      showTransientHint(
        nextTier ? `✓ Codex 速度档位已切为 ${nextTier}` : "✓ Codex 速度档位已切为跟随 config.toml",
        2200
      );
    };
  });
}

els.wakeModeToggleBtn.onclick = () => {
  wakeMode = wakeMode === "manual" ? "auto" : "manual";
  void saveRoomSettings({ wakeMode });
};

els.swarmMaxWorkersSelect.onchange = async () => {
  const v = Number(els.swarmMaxWorkersSelect.value);
  if (!Number.isInteger(v) || v < 1 || v > MAX_SWARM_SEATS) return syncSwarmCapacity();
  if (await saveRoomSettings({ swarmMaxWorkers: v }, true)) {
    showTransientHint(`本频道上限已设为 ${swarmMaxWorkers} 席，现有成员不变`, 2600);
  } else {
    syncSwarmCapacity();
  }
};

els.swarmAutoNarratorBtn.onclick = async () => {
  if (!await saveRoomSettings({ swarmAutoNarrator: !swarmAutoNarrator }, true)) return;
  showTransientHint(swarmAutoNarrator ? "已开启自动挂载叙事员" : "已关闭自动挂载叙事员", 2000);
};

els.swarmAutoMonitorBtn.onclick = async () => {
  if (!await saveRoomSettings({ swarmAutoMonitor: !swarmAutoMonitor }, true)) return;
  showTransientHint(swarmAutoMonitor ? "已开启自动挂载巡检员" : "已关闭自动挂载巡检员", 2000);
};

function defaultModelForVendor(v: string): string {
  if (v === "api") return profileOptions[0]?.id || "";
  if (v === "antigravity") return DEFAULT_AG_MODEL;
  if (v === "claude") return "claude-opus-5-5";
  return "gpt-6.3-astra";
}

function getBlueprintModelOptionsForVendor(vendor: string): Array<{ id: string; label: string }> {
  if (vendor === "api") return profileOptions;
  const v = (vendor || "").trim().toLowerCase();
  if (v === "antigravity") {
    const src = agModels.length ? agModels : FALLBACK_AG_MODELS;
    return src.map((m) => ({
      id: m.id,
      label: m.displayName === m.id ? m.id : `${m.displayName} (${m.id})`,
    }));
  }
  if (v === "claude") {
    return [
      { id: "claude-opus-5-5", label: "Claude Opus 5.5 (claude-opus-5-5)" },
      { id: "claude-sonnet-5-5", label: "Claude Sonnet 5.5 (claude-sonnet-5-5)" },
      { id: "claude-haiku-5-5", label: "Claude Haiku 5.5 (claude-haiku-5-5)" },
      { id: "opus", label: "Claude Opus 最新别名 (opus)" },
      { id: "sonnet", label: "Claude Sonnet 最新别名 (sonnet)" },
      { id: "haiku", label: "Claude Haiku 最新别名 (haiku)" },
    ];
  }
  const src = codexModels.length ? codexModels : FALLBACK_MODELS;
  return src.map((m) => ({
    id: m.id,
    label: m.displayName === m.id ? m.id : `${m.displayName} (${m.id})`,
  }));
}

function populateBlueprintModelSelect(
  sel: HTMLSelectElement,
  vendor: string,
  desiredModel: string
): void {
  const opts = getBlueprintModelOptionsForVendor(vendor);
  const val = (desiredModel || "").trim() || defaultModelForVendor(vendor);
  syncSelectChoices(sel, opts, val);
}

function populateBlueprintEffortSelect(
  sel: HTMLSelectElement,
  vendor: string,
  modelId: string,
  desiredEffort: string
): void {
  const v = (vendor || "").trim().toLowerCase();
  let efforts: string[];
  if (v === "codex") {
    const matched = (codexModels.length ? codexModels : FALLBACK_MODELS).find((m) => m.id === modelId);
    efforts = matched?.efforts?.length
      ? matched.efforts
      : ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"];
  } else {
    efforts = ["low", "medium", "high", "xhigh", "max"];
  }
  const cur = (desiredEffort || "").trim().toLowerCase();
  syncSelectChoices(sel, [
    { id: "", label: "思考：跟随默认" },
    ...efforts.map(id => ({ id, label: EFFORT_LABELS[id] || id })),
  ], cur, EFFORT_LABELS[cur] || cur);
}

function refreshBlueprintModelSelects(): void {
  if (!els.bpPlannerModel || !els.bpImplModel || !els.bpVerifierModel || !els.bpHelperModel) return;
  const bp = swarmBlueprintBundle?.effective;
  const plV = els.bpPlannerVendor.value || bp?.planner?.vendor || "claude";
  populateBlueprintModelSelect(els.bpPlannerModel, plV, els.bpPlannerModel.value || bp?.planner?.model || "");
  populateBlueprintEffortSelect(els.bpPlannerEffort, plV, els.bpPlannerModel.value, els.bpPlannerEffort.value || bp?.planner?.effort || "");

  const imV = els.bpImplVendor.value || bp?.implementer?.vendor || "codex";
  populateBlueprintModelSelect(els.bpImplModel, imV, els.bpImplModel.value || bp?.implementer?.model || "");
  populateBlueprintEffortSelect(els.bpImplEffort, imV, els.bpImplModel.value, els.bpImplEffort.value || bp?.implementer?.effort || "");

  const vrV = els.bpVerifierVendor.value || bp?.verifier?.vendor || "claude";
  populateBlueprintModelSelect(els.bpVerifierModel, vrV, els.bpVerifierModel.value || bp?.verifier?.model || "");
  populateBlueprintEffortSelect(els.bpVerifierEffort, vrV, els.bpVerifierModel.value, els.bpVerifierEffort.value || bp?.verifier?.effort || "");

  const hpV = els.bpHelperVendor.value || bp?.helpers?.vendor || "antigravity";
  populateBlueprintModelSelect(els.bpHelperModel, hpV, els.bpHelperModel.value || bp?.helpers?.model || DEFAULT_AG_MODEL);
  populateBlueprintEffortSelect(els.bpHelperEffort, hpV, els.bpHelperModel.value, els.bpHelperEffort.value || bp?.helpers?.effort || "");
}

function applySwarmBlueprintBundle(bundle: SwarmBlueprintBundle): void {
  swarmBlueprintBundle = bundle;
  const bp = bundle.effective;
  if (!bp) return;

  els.bpScopeBadge.textContent = bundle.useGlobal ? "跟随全局" : "本频道自定义";
  els.bpScopeBadge.classList.toggle("custom", !bundle.useGlobal);
  els.bpResetGlobalBtn.classList.toggle("hidden", bundle.useGlobal);

  document.querySelectorAll<HTMLButtonElement>(".bp-preset-chip[data-bp-preset]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.bpPreset === bp.preset);
  });
  els.bpPresetDesc.textContent =
    bp.desc || `${bp.implementer.count}× ${bp.implementer.vendor}/${bp.implementer.model} (${bp.implementer.workspace})`;

  const isMeeting = bp.kickoffMode !== "direct_spawn";
  els.bpKickoffMeetingBtn.classList.toggle("active", isMeeting);
  els.bpKickoffDirectBtn.classList.toggle("active", !isMeeting);

  els.bpPlannerEnabledBtn.classList.toggle("active", Boolean(bp.planner?.enabled));
  els.bpPlannerEnabledBtn.textContent = bp.planner?.enabled ? "开启" : "关闭";
  els.bpPlannerFields.classList.toggle("hidden", !bp.planner?.enabled);
  const plVendor = bp.planner?.vendor || "claude";
  els.bpPlannerVendor.value = plVendor;
  populateBlueprintModelSelect(els.bpPlannerModel, plVendor, bp.planner?.model || "");
  populateBlueprintEffortSelect(els.bpPlannerEffort, plVendor, els.bpPlannerModel.value, bp.planner?.effort || "");

  const implVendor = bp.implementer?.vendor || "codex";
  els.bpImplVendor.value = implVendor;
  populateBlueprintModelSelect(els.bpImplModel, implVendor, bp.implementer?.model || "");
  populateBlueprintEffortSelect(els.bpImplEffort, implVendor, els.bpImplModel.value, bp.implementer?.effort || "");
  countOptions(els.bpImplCount, n => `${n} 人并发`);
  els.bpImplCount.value = String(bp.implementer?.count || 2);
  els.bpImplWs.value = bp.implementer?.workspace || "share";

  els.bpVerifierEnabledBtn.classList.toggle("active", Boolean(bp.verifier?.enabled));
  els.bpVerifierEnabledBtn.textContent = bp.verifier?.enabled ? "开启" : "关闭";
  els.bpVerifierFields.classList.toggle("hidden", !bp.verifier?.enabled);
  const verVendor = bp.verifier?.vendor || "claude";
  els.bpVerifierVendor.value = verVendor;
  populateBlueprintModelSelect(els.bpVerifierModel, verVendor, bp.verifier?.model || "");
  populateBlueprintEffortSelect(els.bpVerifierEffort, verVendor, els.bpVerifierModel.value, bp.verifier?.effort || "");

  const helpVendor = bp.helpers?.vendor || "antigravity";
  els.bpHelperVendor.value = helpVendor;
  populateBlueprintModelSelect(els.bpHelperModel, helpVendor, bp.helpers?.model || DEFAULT_AG_MODEL);
  populateBlueprintEffortSelect(els.bpHelperEffort, helpVendor, els.bpHelperModel.value, bp.helpers?.effort || "");
  syncSwarmCapacity();
}

function collectBlueprintFromForm(presetOverride?: string): SwarmBlueprint {
  const cur = swarmBlueprintBundle?.effective;
  return {
    preset: presetOverride || "custom",
    kickoffMode: els.bpKickoffDirectBtn.classList.contains("active") ? "direct_spawn" : "meeting_then_spawn",
    planner: {
      enabled: els.bpPlannerEnabledBtn.classList.contains("active"),
      vendor: els.bpPlannerVendor.value,
      model: els.bpPlannerModel.value.trim() || defaultModelForVendor(els.bpPlannerVendor.value),
      effort: els.bpPlannerEffort.value || "",
      workspace: cur?.planner?.workspace || "inherit",
    },
    implementer: {
      vendor: els.bpImplVendor.value,
      model: els.bpImplModel.value.trim() || defaultModelForVendor(els.bpImplVendor.value),
      effort: els.bpImplEffort.value || "",
      count: Number(els.bpImplCount.value) || 2,
      workspace: els.bpImplWs.value || "share",
      permMode: cur?.implementer?.permMode || "full_access",
    },
    verifier: {
      enabled: els.bpVerifierEnabledBtn.classList.contains("active"),
      vendor: els.bpVerifierVendor.value,
      model: els.bpVerifierModel.value.trim() || defaultModelForVendor(els.bpVerifierVendor.value),
      effort: els.bpVerifierEffort.value || "",
      workspace: cur?.verifier?.workspace || "inherit",
    },
    helpers: {
      autoNarrator: typeof swarmAutoNarrator === "boolean" ? swarmAutoNarrator : cur?.helpers?.autoNarrator ?? true,
      autoMonitor: typeof swarmAutoMonitor === "boolean" ? swarmAutoMonitor : cur?.helpers?.autoMonitor ?? true,
      vendor: els.bpHelperVendor.value,
      model: els.bpHelperModel.value.trim() || defaultModelForVendor(els.bpHelperVendor.value),
      effort: els.bpHelperEffort.value || "",
    },
  };
}

let blueprintRequest = 0;

async function updateSwarmBlueprint(patch: Record<string, unknown>, message: string): Promise<void> {
  const roomId = collabRoomId;
  const generation = roomSelectionGeneration;
  const request = ++blueprintRequest;
  const current = () => request === blueprintRequest && isCurrentRoom(roomId, generation);
  try {
    const res = await callTool("collab_set_pipeline", { ...patch, roomId });
    if (!current()) return;
    const bundle = res.swarmBlueprint as SwarmBlueprintBundle | undefined;
    if (res.ok !== true || !bundle?.effective) throw new Error(String(res.error || "后端未确认新蓝图"));
    const requested = (patch.swarmBlueprint as SwarmBlueprint | undefined)?.implementer?.count;
    swarmUi?.syncBlueprint(bundle);
    if (requested && bundle.effective.implementer?.count !== requested) {
      applySwarmBlueprintBundle(bundle);
      throw new Error(`后端实际保存了 ${bundle.effective.implementer?.count} 名实施成员，请确认已重启新版后台。`);
    }
    applySwarmBlueprintBundle(bundle);
    showTransientHint(message, 2200);
  } catch (err) {
    if (!current()) return;
    if (swarmBlueprintBundle) applySwarmBlueprintBundle(swarmBlueprintBundle);
    showTransientHint(`保存蜂群蓝图失败: ${String(err)}`, 4000);
  }
}

function saveSwarmBlueprint(saveAsGlobal = false, toastMsg = "✓ 已更新本频道蜂群蓝图"): Promise<void> {
  return updateSwarmBlueprint({
    action: "save_swarm_blueprint", swarmBlueprint: collectBlueprintFromForm(), saveAsGlobal,
  }, toastMsg);
}

document.querySelectorAll<HTMLButtonElement>(".bp-preset-chip[data-bp-preset]").forEach((btn) => {
  btn.onclick = () => void updateSwarmBlueprint({
    action: "apply_swarm_preset", swarmPreset: btn.dataset.bpPreset || "trio_classic", saveAsGlobal: false,
  }, `✓ 已切换为「${btn.textContent}」蜂群蓝图`);
});

els.bpSaveGlobalBtn.onclick = () => void saveSwarmBlueprint(true, "✓ 已保存为全局默认蜂群蓝图（所有新频道自动继承）");
els.bpResetGlobalBtn.onclick = () =>
  void updateSwarmBlueprint({ action: "reset_swarm_blueprint" }, "✓ 已恢复跟随全局默认蜂群蓝图");

els.bpKickoffMeetingBtn.onclick = () => {
  els.bpKickoffMeetingBtn.classList.add("active");
  els.bpKickoffDirectBtn.classList.remove("active");
  void saveSwarmBlueprint(false, "✓ 开工节奏：先开短会再派人");
};
els.bpKickoffDirectBtn.onclick = () => {
  els.bpKickoffDirectBtn.classList.add("active");
  els.bpKickoffMeetingBtn.classList.remove("active");
  void saveSwarmBlueprint(false, "✓ 开工节奏：直接拆分开工");
};
els.bpPlannerEnabledBtn.onclick = () => {
  const next = !els.bpPlannerEnabledBtn.classList.contains("active");
  els.bpPlannerEnabledBtn.classList.toggle("active", next);
  els.bpPlannerEnabledBtn.textContent = next ? "开启" : "关闭";
  els.bpPlannerFields.classList.toggle("hidden", !next);
  void saveSwarmBlueprint(false, next ? "✓ 已开启会前规划端" : "✓ 已关闭会前规划端");
};
els.bpVerifierEnabledBtn.onclick = () => {
  const next = !els.bpVerifierEnabledBtn.classList.contains("active");
  els.bpVerifierEnabledBtn.classList.toggle("active", next);
  els.bpVerifierEnabledBtn.textContent = next ? "开启" : "关闭";
  els.bpVerifierFields.classList.toggle("hidden", !next);
  void saveSwarmBlueprint(false, next ? "✓ 已开启自动分配独立验收员" : "已关闭自动分配，合入前须手动交给独立验收员");
};
els.bpPlannerVendor.onchange = () => {
  populateBlueprintModelSelect(els.bpPlannerModel, els.bpPlannerVendor.value, defaultModelForVendor(els.bpPlannerVendor.value));
  populateBlueprintEffortSelect(els.bpPlannerEffort, els.bpPlannerVendor.value, els.bpPlannerModel.value, "");
  void saveSwarmBlueprint(false);
};
els.bpImplVendor.onchange = () => {
  populateBlueprintModelSelect(els.bpImplModel, els.bpImplVendor.value, defaultModelForVendor(els.bpImplVendor.value));
  populateBlueprintEffortSelect(els.bpImplEffort, els.bpImplVendor.value, els.bpImplModel.value, "");
  void saveSwarmBlueprint(false);
};
els.bpVerifierVendor.onchange = () => {
  populateBlueprintModelSelect(els.bpVerifierModel, els.bpVerifierVendor.value, defaultModelForVendor(els.bpVerifierVendor.value));
  populateBlueprintEffortSelect(els.bpVerifierEffort, els.bpVerifierVendor.value, els.bpVerifierModel.value, "");
  void saveSwarmBlueprint(false);
};
els.bpHelperVendor.onchange = () => {
  populateBlueprintModelSelect(els.bpHelperModel, els.bpHelperVendor.value, defaultModelForVendor(els.bpHelperVendor.value));
  populateBlueprintEffortSelect(els.bpHelperEffort, els.bpHelperVendor.value, els.bpHelperModel.value, "");
  void saveSwarmBlueprint(false);
};
els.bpImplCount.onchange = () => {
  const count = Number(els.bpImplCount.value);
  if (!Number.isInteger(count) || count < 1 || count > MAX_SWARM_SEATS) return;
  void updateSwarmBlueprint({
    action: "save_swarm_blueprint", swarmBlueprint: { preset: "custom", implementer: { count } }, saveAsGlobal: false,
  }, `✓ 本频道蓝图已设为 ${count} 名实施成员`);
};
els.bpImplWs.onchange = () => void saveSwarmBlueprint(false);
els.bpPlannerModel.onchange = () => {
  populateBlueprintEffortSelect(els.bpPlannerEffort, els.bpPlannerVendor.value, els.bpPlannerModel.value, els.bpPlannerEffort.value);
  void saveSwarmBlueprint(false);
};
els.bpImplModel.onchange = () => {
  populateBlueprintEffortSelect(els.bpImplEffort, els.bpImplVendor.value, els.bpImplModel.value, els.bpImplEffort.value);
  void saveSwarmBlueprint(false);
};
els.bpVerifierModel.onchange = () => {
  populateBlueprintEffortSelect(els.bpVerifierEffort, els.bpVerifierVendor.value, els.bpVerifierModel.value, els.bpVerifierEffort.value);
  void saveSwarmBlueprint(false);
};
els.bpHelperModel.onchange = () => {
  populateBlueprintEffortSelect(els.bpHelperEffort, els.bpHelperVendor.value, els.bpHelperModel.value, els.bpHelperEffort.value);
  void saveSwarmBlueprint(false);
};
els.bpPlannerEffort.onchange = () => void saveSwarmBlueprint(false);
els.bpImplEffort.onchange = () => void saveSwarmBlueprint(false);
els.bpVerifierEffort.onchange = () => void saveSwarmBlueprint(false);
els.bpHelperEffort.onchange = () => void saveSwarmBlueprint(false);

const SETTINGS_TAB_KEY = "codex_hub_settings_tab_v1";
const SETTINGS_TAB_LABELS: Record<string, string> = {
  session: "常规与频道",
  engine: "本地引擎",
  remote: "云端与远程",
  collab: "协作与蜂群",
  model: "模型与外观",
};
function initSettingsTabs(): void {
  const tabBtns = Array.from(document.querySelectorAll<HTMLButtonElement>(".settings-tab[data-settings-tab]"));
  const panels = Array.from(document.querySelectorAll<HTMLElement>(".settings-tab-panel[data-settings-panel]"));
  const subTitleEl = document.getElementById("settingsActiveSubtitle");
  const bodyEl = document.querySelector<HTMLElement>(".settings-body");
  if (!tabBtns.length || !panels.length) return;
  const activate = (id: string, persist = true) => {
    const valid = tabBtns.some((b) => b.dataset.settingsTab === id) ? id : "session";
    for (const b of tabBtns) {
      const on = b.dataset.settingsTab === valid;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
    }
    for (const p of panels) {
      p.classList.toggle("hidden", p.dataset.settingsPanel !== valid);
    }
    if (subTitleEl) {
      subTitleEl.textContent = SETTINGS_TAB_LABELS[valid] || "常规与频道";
    }
    if (persist && bodyEl) {
      bodyEl.scrollTop = 0;
    }
    if (persist) {
      try {
        localStorage.setItem(SETTINGS_TAB_KEY, valid);
      } catch {
        // ignore storage errors
      }
    }
  };
  let saved = "session";
  try {
    saved = localStorage.getItem(SETTINGS_TAB_KEY) || "session";
  } catch {
    saved = "session";
  }
  activate(saved, false);
  for (const b of tabBtns) {
    b.onclick = () => activate(b.dataset.settingsTab || "session", true);
  }
  // Bind overview quick-jump chips
  document.querySelectorAll<HTMLButtonElement>(".remote-ov-chip[data-scroll-target]").forEach((chip) => {
    chip.onclick = () => {
      const targetId = chip.dataset.scrollTarget || "";
      const target = targetId ? document.getElementById(targetId) : null;
      target?.scrollIntoView({ behavior: "smooth", block: "start" });
    };
  });
  // Respect manual user toggles on collapsible advanced sections
  document.querySelectorAll<HTMLDetailsElement>(".settings-advanced").forEach((det) => {
    const summary = det.querySelector("summary");
    summary?.addEventListener("click", () => {
      det.dataset.userToggled = "1";
    });
  });
}

els.copyStandbyBtn.onclick = () => {
  void copyTextToClipboard(claudeStandbyPrompt(collabRoomId)).then((ok) => {
    if (!ok) {
      showTransientHint("剪贴板受限，请手动复制待命口令", 2500);
      return;
    }
    els.copyStandbyBtn.textContent = "✓ 已复制";
    showTransientHint("✓ 已复制待命口令", 1800);
    setTimeout(() => {
      els.copyStandbyBtn.textContent = "复制待命口令";
    }, 1500);
  });
};

async function handleSaveCwd(): Promise<void> {
  const nextCwd = els.cwdInput.value.trim();
  if (!nextCwd) return;
  els.saveCwdBtn.disabled = true;
  try {
    if (!await saveRoomSettings({ cwd: nextCwd }, true)) return;
    els.cwdSavedHint.classList.remove("hidden");
    if (cwdSavedTimer) window.clearTimeout(cwdSavedTimer);
    cwdSavedTimer = window.setTimeout(() => {
      els.cwdSavedHint.classList.add("hidden");
    }, 2400);
    showTransientHint("工作目录已保存", 2000);
  } finally {
    els.saveCwdBtn.disabled = false;
  }
}

els.saveCwdBtn.onclick = () => void handleSaveCwd();
els.cwdInput.addEventListener("keydown", (ev) => {
  if (ev.key === "Enter") {
    ev.preventDefault();
    void handleSaveCwd();
  }
});
els.cwdInput.onchange = () => {
  const nextCwd = els.cwdInput.value.trim();
  if (nextCwd && nextCwd !== roomCwd) {
    void handleSaveCwd();
  }
};

els.autoFollowBtn.onclick = () => {
  autoFollow = !autoFollow;
  syncSettingsControls();
};

const CURRENT_UI_VERSION = (
  document.querySelector(".boot-splash-version")?.textContent?.replace(/^v/i, "").trim() || "3.6.6"
);

function setPluginServiceFeedback(msg: string, isError = false): void {
  els.pluginServiceFeedback.textContent = msg;
  els.pluginServiceFeedback.classList.toggle("hidden", !msg);
  els.pluginServiceFeedback.style.color = isError ? "var(--warn)" : "";
}

async function refreshPluginServiceInfo(): Promise<void> {
  els.pluginRestartGuard.classList.add("hidden");
  try {
    const info = await callTool("collab_set_pipeline", { action: "get_plugin_service_info", roomId: collabRoomId });
    if (!info || info.ok === false || !info.serverVersion) {
      els.pluginVersionLine.textContent = `前端界面 v${CURRENT_UI_VERSION} · 后台服务待升级`;
      els.pluginServiceDesc.textContent = "当前后台服务为旧版本，任务空闲后可在 MCP Servers 重启一次以启用一键热重载与服务管理。";
      els.pluginUpdateBadge.classList.remove("hidden");
      return;
    }
    const srvVer = String(info.serverVersion || "?");
    const diskVer = String(info.diskVersion || "?");
    const activeCount = Number(info.activeCount || 0);
    const activeItems = Array.isArray(info.activeItems) ? info.activeItems.map(String) : [];
    els.pluginVersionLine.textContent = `界面 v${CURRENT_UI_VERSION} · 服务 v${srvVer} · 磁盘 v${diskVer}`;
    const needUpdate = srvVer !== diskVer || CURRENT_UI_VERSION !== diskVer;
    els.pluginUpdateBadge.classList.toggle("hidden", !needUpdate);
    if (activeCount > 0) {
      const preview = activeItems.slice(0, 3).join("、") + (activeItems.length > 3 ? ` 等 ${activeCount} 项` : "");
      els.pluginServiceDesc.textContent = `当前有 ${activeCount} 个运行中任务（${preview}）：可安全热重载界面，重启服务将自动拦截保护。`;
    } else if (needUpdate) {
      els.pluginServiceDesc.textContent = "检测到磁盘新版本，当前无运行中任务，可一键热重载界面或重启后台服务。";
    } else {
      els.pluginServiceDesc.textContent = "界面与后台服务均为最新版本，当前无运行中任务。";
    }
  } catch {
    els.pluginVersionLine.textContent = `前端界面 v${CURRENT_UI_VERSION}`;
    els.pluginServiceDesc.textContent = "可尝试热重载界面，或在 MCP Servers 中重启 codex-app-bridge。";
  }
}

async function hotReloadUiFromDisk(): Promise<void> {
  // Standalone pages need a fresh bootstrap and UI intent after a backend restart.
  if (STANDALONE_CFG) {
    window.location.reload();
    return;
  }
  els.reloadUiBtn.disabled = true;
  const origLabel = els.reloadUiBtn.textContent || "↻ 热重载界面";
  els.reloadUiBtn.textContent = "正在加载最新界面…";
  setPluginServiceFeedback("正在从磁盘读取最新 monitor.html（不中断后台任务）…");
  try {
    const first = await callTool("collab_set_pipeline", {
      action: "reload_ui_bundle",
      roomId: collabRoomId,
      chunkIndex: 0,
      chunkSize: 524288,
    });
    if (!first || first.ok !== true || typeof first.chunk !== "string") {
      setPluginServiceFeedback("当前运行的旧版后台尚不支持热重载接口，先尝试刷新当前视图…", true);
      window.location.reload();
      return;
    }
    const totalChunks = Math.max(1, Number(first.totalChunks || 1));
    const parts: string[] = [first.chunk];
    for (let i = 1; i < totalChunks; i++) {
      const next = await callTool("collab_set_pipeline", {
        action: "reload_ui_bundle",
        roomId: collabRoomId,
        chunkIndex: i,
        chunkSize: 524288,
      });
      if (!next || next.ok !== true || typeof next.chunk !== "string") {
        throw new Error(`分片 ${i + 1}/${totalChunks} 读取失败`);
      }
      parts.push(next.chunk);
    }
    const freshHtml = parts.join("");
    if (!freshHtml.includes("</html>")) {
      throw new Error("读取到的界面包不完整");
    }
    document.open();
    document.write(freshHtml);
    document.close();
  } catch (err) {
    setPluginServiceFeedback(`热重载界面失败：${err instanceof Error ? err.message : String(err)}`, true);
    els.reloadUiBtn.disabled = false;
    els.reloadUiBtn.textContent = origLabel;
  }
}

async function triggerRestartPluginServer(force: boolean): Promise<void> {
  els.restartPluginBtn.disabled = true;
  els.forceRestartPluginBtn.disabled = true;
  const origLabel = els.restartPluginBtn.textContent || "⟳ 重启插件服务";
  els.restartPluginBtn.textContent = force ? "正在强制重启…" : "检查任务并重启…";
  try {
    const res = await callTool("collab_set_pipeline", {
      action: "restart_plugin_server",
      roomId: collabRoomId,
      force,
    });
    if (res && res.blocked === true) {
      const items = Array.isArray(res.activeItems) ? res.activeItems.map(String) : [];
      const listTxt = items.length ? `：${items.slice(0, 4).join("、")}${items.length > 4 ? ` 等 ${items.length} 项` : ""}` : "";
      els.pluginRestartGuardText.textContent = `${res.error || "检测到运行中任务"}${listTxt}。建议先等任务完成；如确定中断并重启，请点「仍要强制重启」。`;
      els.pluginRestartGuard.classList.remove("hidden");
      setPluginServiceFeedback("已自动拦截重启，保护正在运行的任务。");
      els.restartPluginBtn.disabled = false;
      els.forceRestartPluginBtn.disabled = false;
      els.restartPluginBtn.textContent = origLabel;
      return;
    }
    if (!res || res.ok !== true) {
      throw new Error(String(res?.error || "当前后台服务版本尚不支持远程重启，请在 MCP Servers 中重启一次"));
    }
    els.pluginRestartGuard.classList.add("hidden");
    setPluginServiceFeedback("后台服务正在重启，等待新服务就绪后自动热重载界面…");
    // Poll briefly until the respawned MCP server answers, then hot-reload the latest monitor.html.
    const startedAt = Date.now();
    const waitReconnect = async (): Promise<void> => {
      while (Date.now() - startedAt < 18000) {
        await new Promise((r) => window.setTimeout(r, 900));
        try {
          const probe = await callTool("collab_set_pipeline", { action: "get_plugin_service_info", roomId: collabRoomId });
          if (probe && probe.ok === true) {
            setPluginServiceFeedback(`新服务 v${probe.serverVersion} 已就绪，正在热重载界面…`);
            await hotReloadUiFromDisk();
            return;
          }
        } catch {
          // Server is still restarting; keep waiting.
        }
      }
      setPluginServiceFeedback("后台服务已触发重启。若界面未自动刷新，请切换一次左侧对话再点回「多端协同台」。");
      els.restartPluginBtn.disabled = false;
      els.forceRestartPluginBtn.disabled = false;
      els.restartPluginBtn.textContent = origLabel;
    };
    void waitReconnect();
  } catch (err) {
    setPluginServiceFeedback(`重启失败：${err instanceof Error ? err.message : String(err)}`, true);
    els.restartPluginBtn.disabled = false;
    els.forceRestartPluginBtn.disabled = false;
    els.restartPluginBtn.textContent = origLabel;
  }
}

els.reloadUiBtn.onclick = () => {
  void hotReloadUiFromDisk();
};
els.restartPluginBtn.onclick = () => {
  void triggerRestartPluginServer(false);
};
els.forceRestartPluginBtn.onclick = () => {
  void triggerRestartPluginServer(true);
};
els.cancelRestartPluginBtn.onclick = () => {
  els.pluginRestartGuard.classList.add("hidden");
  setPluginServiceFeedback("已取消重启。");
};

// ── v4.1.0 Standalone Desktop Control & Five-Engine CLI Account Center ────────
let cachedStandaloneInfo: { localUrl?: string; lanUrl?: string; baseUrl?: string; port?: number; running?: boolean; wsClients?: number } = {};

interface CliAccountItem {
  id: string;
  name: string;
  installed: boolean;
  version?: string;
  loggedIn: boolean;
  accountLabel: string;
  canLogin?: boolean;
  loginLabel?: string;
  installHint?: string;
}

function renderCliAccountsList(accounts: CliAccountItem[]): void {
  const listEl = document.getElementById("cliAccountsList");
  if (!listEl) return;
  listEl.innerHTML = "";
  if (!accounts.length) {
    const empty = document.createElement("div");
    empty.className = "settings-desc";
    empty.textContent = "暂未检测到本地引擎状态，请点击右上角「刷新体检」。";
    listEl.appendChild(empty);
    return;
  }
  for (const acc of accounts) {
    const row = document.createElement("div");
    row.className = "cli-acc-row";
    const main = document.createElement("div");
    main.className = "cli-acc-main";
    const top = document.createElement("div");
    top.className = "cli-acc-top";
    const dot = document.createElement("span");
    dot.className = `peer-dot ${acc.loggedIn ? "online" : acc.installed ? "standby" : "offline"}`;
    const nameEl = document.createElement("span");
    nameEl.className = "cli-acc-name";
    nameEl.textContent = acc.name;
    top.append(dot, nameEl);
    if (acc.version) {
      const verEl = document.createElement("span");
      verEl.className = "cli-acc-ver";
      verEl.textContent = acc.version;
      top.appendChild(verEl);
    }
    const sub = document.createElement("div");
    sub.className = "cli-acc-sub";
    sub.textContent = acc.installed ? acc.accountLabel : (acc.installHint || acc.accountLabel);
    sub.title = sub.textContent;
    main.append(top, sub);

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "cli-acc-btn";
    btn.textContent = acc.installed ? (acc.loginLabel || (acc.loggedIn ? "重新登录" : "一键登录")) : "未安装";
    btn.disabled = !acc.installed || !acc.canLogin;
    btn.onclick = async () => {
      if (acc.id === "gemini") {
        btn.disabled = true;
        try {
          const res = await callTool("collab_set_pipeline", { action: "gemini_launch_browser", roomId: collabRoomId, headless: false });
          if (res.gemini) applyHealthBundle({ gemini: res.gemini });
          showTransientHint("已启动专用 Gemini 登录窗口，登录完成后点击「刷新体检」", 3200);
        } catch (err) {
          showTransientHint(`启动 Gemini 窗口失败：${String(err)}`, 3200);
        } finally {
          btn.disabled = false;
        }
        return;
      }
      if (acc.id === "dot") {
        const remoteTab = document.getElementById("settingsTabRemote") as HTMLButtonElement | null;
        remoteTab?.click();
        return;
      }
      btn.disabled = true;
      const orig = btn.textContent || "一键登录";
      btn.textContent = "启动中…";
      try {
        const res = await callTool("collab_set_pipeline", {
          action: "cli_login",
          roomId: collabRoomId,
          provider: acc.id,
        });
        if (res.ok === false) {
          showTransientHint(`启动登录失败：${String(res.error || "")}`, 3600);
        } else {
          showTransientHint(String(res.message || "已打开登录终端，完成后请点击刷新体检"), 4200);
        }
      } catch (err) {
        showTransientHint(`启动登录失败：${String(err)}`, 3600);
      } finally {
        window.setTimeout(() => {
          btn.disabled = false;
          btn.textContent = orig;
        }, 2500);
      }
    };
    row.append(main, btn);
    listEl.appendChild(row);
  }
}

async function refreshStandaloneAndAccounts(): Promise<void> {
  const stDot = document.getElementById("standaloneStatusDot");
  const stText = document.getElementById("standaloneStatusText");
  const shutBtn = document.getElementById("standaloneShutdownBtn");
  if (shutBtn) shutBtn.classList.toggle("hidden", !STANDALONE_CFG);

  try {
    const info = await callTool("collab_set_pipeline", { action: "standalone_get_info", roomId: collabRoomId });
    cachedStandaloneInfo = {
      localUrl: typeof info.localUrl === "string" ? info.localUrl : "",
      lanUrl: typeof info.lanUrl === "string" ? info.lanUrl : "",
      baseUrl: typeof info.baseUrl === "string" ? info.baseUrl : "http://127.0.0.1:8768",
      port: typeof info.port === "number" ? info.port : 8768,
      running: Boolean(info.running),
      wsClients: typeof info.wsClients === "number" ? info.wsClients : 0,
    };
    if (stDot && stText) {
      const wsTag = STANDALONE_CFG
        ? (standaloneWsConnected ? "独立桌面版 · WebSocket 实时已连" : "独立桌面版 · HTTP RPC")
        : (cachedStandaloneInfo.running ? "侧边栏插件 · 本地独立端口已就绪" : "侧边栏插件 · 点击下方可一键弹出独立窗口");
      stDot.className = `peer-dot ${cachedStandaloneInfo.running || STANDALONE_CFG ? "online" : "standby"}`;
      stText.textContent = `${wsTag} (:${cachedStandaloneInfo.port || 8768}${cachedStandaloneInfo.lanUrl ? " · 局域网已开" : ""})`;
    }
  } catch {
    if (stDot && stText) {
      stDot.className = "peer-dot standby";
      stText.textContent = STANDALONE_CFG ? "独立桌面版运行中" : "侧边栏插件模式";
    }
  }

  try {
    const accRes = await callTool("collab_set_pipeline", { action: "cli_accounts_status", roomId: collabRoomId });
    if (Array.isArray(accRes.accounts)) {
      renderCliAccountsList(accRes.accounts as CliAccountItem[]);
    }
  } catch {
    // non-fatal
  }
}

const standaloneOpenWinBtn = document.getElementById("standaloneOpenWinBtn") as HTMLButtonElement | null;
if (standaloneOpenWinBtn) {
  standaloneOpenWinBtn.onclick = async () => {
    standaloneOpenWinBtn.disabled = true;
    try {
      const res = await callTool("collab_set_pipeline", { action: "standalone_open_window", roomId: collabRoomId });
      if (res.ok === false) {
        showTransientHint(`打开独立窗口失败：${String(res.error || "")}`, 3200);
      } else {
        showTransientHint("✓ 已弹出独立桌面窗口", 2400);
        void refreshStandaloneAndAccounts();
      }
    } catch (err) {
      showTransientHint(`打开独立窗口失败：${String(err)}`, 3200);
    } finally {
      standaloneOpenWinBtn.disabled = false;
    }
  };
}

const standaloneCopyUrlBtn = document.getElementById("standaloneCopyUrlBtn") as HTMLButtonElement | null;
if (standaloneCopyUrlBtn) {
  standaloneCopyUrlBtn.onclick = async () => {
    const url = cachedStandaloneInfo.lanUrl || cachedStandaloneInfo.localUrl || "";
    if (!url) {
      showTransientHint("尚未获取到本地访问链接，请稍后再试", 2400);
      return;
    }
    const ok = await copyTextToClipboard(url);
    showTransientHint(ok ? "✓ 已复制带令牌的独立访问链接（可直接贴到浏览器打开）" : `复制失败，链接：${url}`, 3200);
  };
}

const standaloneShutdownBtn = document.getElementById("standaloneShutdownBtn") as HTMLButtonElement | null;
if (standaloneShutdownBtn) {
  standaloneShutdownBtn.onclick = async () => {
    if (!STANDALONE_CFG) return;
    if (!window.confirm("确定退出独立多端协同台后台服务与系统托盘？（所有历史数据均已落盘保存）")) return;
    try {
      await fetch("/api/shutdown", {
        method: "POST",
        headers: { Authorization: `Bearer ${STANDALONE_CFG.token}` },
      });
      showTransientHint("✓ 独立后台服务已安全退出，可关闭此窗口", 5000);
      window.setTimeout(() => window.close(), 700);
    } catch (err) {
      showTransientHint(`退出失败：${String(err)}`, 3200);
    }
  };
}

const cliAccountsRefreshBtn = document.getElementById("cliAccountsRefreshBtn") as HTMLButtonElement | null;
if (cliAccountsRefreshBtn) {
  cliAccountsRefreshBtn.onclick = async () => {
    cliAccountsRefreshBtn.disabled = true;
    const orig = cliAccountsRefreshBtn.textContent || "↻ 刷新体检";
    cliAccountsRefreshBtn.textContent = "检测中…";
    try {
      await refreshStandaloneAndAccounts();
      showTransientHint("✓ 已刷新五端 CLI 与账号登录状态", 2000);
    } finally {
      cliAccountsRefreshBtn.disabled = false;
      cliAccountsRefreshBtn.textContent = orig;
    }
  };
}

// Auto-bind and load on select (no redundant Attach button!)
els.threadSelect.onchange = async () => {
  const tid = els.threadSelect.value;
  if (!tid) return;
  const request = ++threadSelectionGeneration;
  const roomId = collabRoomId;
  const roomGeneration = roomSelectionGeneration;
  const startMode = mode;
  const current = () => request === threadSelectionGeneration && selectedThreadId === tid
    && mode === startMode && isCurrentRoom(roomId, roomGeneration);
  setSelectedThread(tid);
  lastKnownThreadUpdatedAt = 0;
  if (mode === "collab") {
    const saved = await saveRoomSettings({ codexThreadId: tid }, true);
    if (!saved || !current()) return;
    await loadThreadHistory(tid);
    if (current()) showTransientHint("已切换并绑定 Codex 会话", 2000);
    return;
  }
  if (mode === "bridge") {
    const saved = await saveRoomSettings({ codexThreadId: tid }, true);
    if (!saved || !current()) return;
  }
  activeTurnId = null;
  turnStartedAtMs = null;
  currentThreadMeta = {};
  if (mode === "rollout") {
    rolloutNextLine = undefined;
    rolloutItems = [];
    await pollOnce();
  } else {
    const context = viewGeneration;
    const historyRequest = ++historyRequestGeneration;
    const currentResume = () => current() && context === viewGeneration && historyRequest === historyRequestGeneration;
    try {
      const res = await callTool("codex_thread_resume", { threadId: tid });
      if (!currentResume()) return;
      if (res.thread && typeof res.thread === "object") {
        currentThreadMeta = res.thread as Record<string, unknown>;
      }
      if (res.threadPermissions) {
        applyThreadPermissions(res.threadPermissions);
        syncPermissionSelects();
      }
      const hist = Array.isArray(res.historyItems) ? (res.historyItems as Array<Record<string, unknown>>) : [];
      if (hist.length) {
        loadHistoryItems(hist);
        renderFeed(true);
      } else {
        await loadThreadHistory(tid);
      }
      if (current() && context === viewGeneration) showTransientHint("已切换会话", 2000);
    } catch {
      if (currentResume()) await loadThreadHistory(tid);
    }
  }
};

els.toggleNewBtn.onclick = () => {
  els.newThreadDrawer.classList.toggle("open");
};
els.createThreadBtn.onclick = () => void handleCreateThread();

els.attachImageBtn.onclick = () => {
  els.imageFileInput.click();
};
els.imageFileInput.onchange = () => {
  const files = els.imageFileInput.files;
  if (files && files.length) {
    void addComposerImages(files);
  }
  els.imageFileInput.value = "";
};
els.composerCard.addEventListener("paste", (ev) => {
  const dt = ev.clipboardData;
  if (!dt || !dt.items) return;
  const imgFiles: File[] = [];
  for (let i = 0; i < dt.items.length; i++) {
    const it = dt.items[i];
    if (it && it.kind === "file" && it.type.startsWith("image/")) {
      const f = it.getAsFile();
      if (f) imgFiles.push(f);
    }
  }
  if (!imgFiles.length) return;
  const hasPlainText = Boolean(dt.getData("text/plain"));
  if (!hasPlainText) {
    ev.preventDefault();
  }
  void addComposerImages(imgFiles);
});
els.composerCard.addEventListener("dragover", (ev) => {
  if (ev.dataTransfer && Array.from(ev.dataTransfer.types || []).includes("Files")) {
    ev.preventDefault();
    els.composerCard.classList.add("drag-over");
  }
});
els.composerCard.addEventListener("dragleave", (ev) => {
  if (!els.composerCard.contains(ev.relatedTarget as Node | null)) {
    els.composerCard.classList.remove("drag-over");
  }
});
els.composerCard.addEventListener("drop", (ev) => {
  els.composerCard.classList.remove("drag-over");
  const files = ev.dataTransfer?.files;
  if (!files || !files.length) return;
  const imgs = Array.from(files).filter((f) => f.type.startsWith("image/"));
  if (!imgs.length) return;
  ev.preventDefault();
  void addComposerImages(imgs);
});

els.sendBtn.onclick = () => void handleSend();
els.promptInput.addEventListener("compositionstart", () => { composerComposing = true; });
els.promptInput.addEventListener("compositionend", () => {
  composerComposing = false;
  autoResizeComposer();
});
els.promptInput.addEventListener("input", (ev) => {
  if (!composerComposing && !(ev as InputEvent).isComposing) autoResizeComposer();
});
els.promptInput.addEventListener("keydown", (ev) => {
  if (composerComposing || ev.isComposing || ev.keyCode === 229) return;
  if (ev.key === "Enter" && (ev.ctrlKey || ev.metaKey)) {
    ev.preventDefault();
    void handleSend();
  }
});

els.interruptBtn.onclick = async () => {
  let interruptedAny = false;
  try {
    if (mode !== "rollout" && agHealth.running && agEngine !== "ide_chat") {
      const res = await callTool("collab_set_pipeline", {
        action: "interrupt_ag",
        roomId: collabRoomId,
      });
      if (res.health) applyHealthBundle(res.health);
      collabLiveAgItems = [];
      interruptedAny = true;
    }
    if ((mode === "collab" || mode === "claude") && (claudeHealth.running || hasActiveClaudeTask || hasPendingClaudeTask)) {
      const res = await callTool("collab_set_pipeline", {
        action: "interrupt_claude",
        roomId: collabRoomId,
      });
      if (res.health) applyHealthBundle(res.health);
      collabLiveClaudeItems = [];
      hasActiveClaudeTask = false;
      hasPendingClaudeTask = false;
      interruptedAny = true;
    }
    if (codexCliRunning) {
      await callTool("collab_set_pipeline", {
        action: "interrupt_codex_cli",
        roomId: collabRoomId,
      });
      codexCliRunning = false;
      codexCliStartedAtMs = 0;
      collabLiveCodexItems = [];
      interruptedAny = true;
    }
    const tid = mode === "collab" ? collabCodexThreadId : selectedThreadId;
    if (tid && activeTurnId) {
      await callTool("codex_interrupt_turn", { threadId: tid, turnId: activeTurnId });
      interruptedAny = true;
    }
    if (interruptedAny) {
      showTransientHint("已请求中断", 2000);
      updateProgressStrip();
      await pollOnce();
    }
  } catch (err) {
    showTransientHint(`中断失败: ${String(err)}`, 4000);
  }
};

els.shareSummaryBtn.onclick = async () => {
  const items = activeFeedItems();
  const lastAssistant = [...items].reverse().find((i) => i.kind === "assistant");
  if (!lastAssistant) return;
  await app.sendMessage({
    role: "user",
    content: [{ type: "text", text: `${lastAssistant.senderName} 最新输出：\n\n${lastAssistant.text}` }],
  });
};

function initGlobalTooltips(): void {
  const tipEl = document.createElement("div");
  tipEl.id = "uiTooltip";
  tipEl.className = "ui-tooltip hidden";
  tipEl.setAttribute("role", "tooltip");
  document.body.appendChild(tipEl);

  let activeTarget: HTMLElement | null = null;
  let describedElement: HTMLElement | null = null;
  let showTimer: number | null = null;
  let visible = false;

  const clearDescription = () => {
    if (!describedElement) return;
    const ids = (describedElement.getAttribute("aria-describedby") || "").split(/\s+/)
      .filter((id) => id && id !== tipEl.id);
    if (ids.length) describedElement.setAttribute("aria-describedby", ids.join(" "));
    else describedElement.removeAttribute("aria-describedby");
    describedElement = null;
  };

  const hideTip = () => {
    if (showTimer !== null) {
      window.clearTimeout(showTimer);
      showTimer = null;
    }
    activeTarget = null;
    clearDescription();
    if (!visible) return;
    visible = false;
    tipEl.classList.remove("visible");
    tipEl.classList.add("hidden");
  };

  const harvestTitle = (el: HTMLElement): string => {
    if (el.hasAttribute("title")) {
      const raw = el.getAttribute("title") || "";
      el.removeAttribute("title");
      if (raw.trim()) {
        el.dataset.tip = raw;
      } else {
        delete el.dataset.tip;
      }
    }
    return (el.dataset.tip || "").trim();
  };

  // Sweep static titles and intercept any dynamic `.title = ...` mutations so OS native tooltips never appear.
  for (const el of Array.from(document.querySelectorAll<HTMLElement>("[title]"))) {
    harvestTitle(el);
  }
  const titleObserver = new MutationObserver((mutations) => {
    if (activeTarget && (!document.body.contains(activeTarget) || (describedElement && !describedElement.isConnected))) {
      hideTip();
    }
    for (const m of mutations) {
      if (m.type === "attributes" && m.target instanceof HTMLElement && m.target.hasAttribute("title")) {
        const nextText = harvestTitle(m.target);
        if (m.target === activeTarget && visible && nextText !== tipEl.textContent) {
          positionAndShow(m.target, describedElement || m.target);
        }
      } else if (m.type === "childList") {
        for (const node of Array.from(m.addedNodes)) {
          if (!(node instanceof HTMLElement)) continue;
          if (node.hasAttribute("title")) harvestTitle(node);
          for (const child of Array.from(node.querySelectorAll<HTMLElement>("[title]"))) {
            harvestTitle(child);
          }
        }
      }
    }
  });
  titleObserver.observe(document.body, {
    subtree: true,
    childList: true,
    attributes: true,
    attributeFilter: ["title"],
  });

  const positionAndShow = (el: HTMLElement, descriptionTarget = el) => {
    if (!document.body.contains(el)) {
      hideTip();
      return;
    }
    const text = harvestTitle(el);
    if (!text) {
      hideTip();
      return;
    }
    if (tipEl.textContent !== text) tipEl.textContent = text;
    tipEl.classList.remove("hidden");
    tipEl.style.left = "0px";
    tipEl.style.top = "0px";

    const rect = el.getBoundingClientRect();
    const tipRect = tipEl.getBoundingClientRect();
    const pad = 8;
    let left = rect.left + rect.width / 2 - tipRect.width / 2;
    left = Math.max(pad, Math.min(window.innerWidth - tipRect.width - pad, left));

    let top = rect.top - tipRect.height - 8;
    if (top < pad) {
      top = rect.bottom + 8;
    }
    if (top + tipRect.height > window.innerHeight - pad) {
      top = Math.max(pad, window.innerHeight - tipRect.height - pad);
    }

    tipEl.style.left = `${Math.round(left)}px`;
    tipEl.style.top = `${Math.round(top)}px`;
    tipEl.classList.add("visible");
    visible = true;
    if (describedElement !== descriptionTarget) {
      clearDescription();
      const ids: string[] = (descriptionTarget.getAttribute("aria-describedby") || "").match(/\S+/g) || [];
      if (!ids.includes(tipEl.id)) ids.push(tipEl.id);
      descriptionTarget.setAttribute("aria-describedby", ids.join(" "));
      describedElement = descriptionTarget;
    }
  };

  const findTipOwner = (node: EventTarget | null): HTMLElement | null => {
    let cur = node instanceof Element ? node : null;
    while (cur && cur !== document.body) {
      if (cur instanceof HTMLElement && (cur.hasAttribute("title") || cur.dataset.tip)) {
        return cur;
      }
      cur = cur.parentElement;
    }
    return null;
  };

  document.addEventListener("focusin", (ev) => {
    hideTip();
    const owner = findTipOwner(ev.target);
    if (owner && ev.target instanceof HTMLElement) {
      activeTarget = owner;
      positionAndShow(owner, ev.target);
    }
  });

  document.addEventListener("focusout", (ev) => {
    if (ev.target === describedElement) hideTip();
  });

  document.addEventListener("mouseover", (ev) => {
    const owner = findTipOwner(ev.target);
    if (!owner) {
      if (describedElement !== document.activeElement) hideTip();
      return;
    }
    const text = harvestTitle(owner);
    if (!text) {
      hideTip();
      return;
    }
    if (owner === activeTarget && visible) {
      if (text !== tipEl.textContent) positionAndShow(owner, describedElement || owner);
      return;
    }
    activeTarget = owner;
    if (showTimer !== null) window.clearTimeout(showTimer);
    if (visible) {
      positionAndShow(owner);
    } else {
      showTimer = window.setTimeout(() => {
        showTimer = null;
        if (activeTarget === owner) positionAndShow(owner);
      }, 240);
    }
  });

  document.addEventListener("mouseout", (ev) => {
    if (!activeTarget || describedElement === document.activeElement) return;
    const rel = ev.relatedTarget as Node | null;
    if (rel && activeTarget.contains(rel)) return;
    const nextOwner = findTipOwner(rel);
    if (!nextOwner) hideTip();
  });

  document.addEventListener("pointerdown", hideTip, true);
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") hideTip();
  }, true);
  window.addEventListener("scroll", () => {
    if (activeTarget && describedElement && document.activeElement === describedElement) {
      positionAndShow(activeTarget, describedElement);
    } else {
      hideTip();
    }
  }, true);
  window.addEventListener("blur", hideTip);
}

let quotaHoverCardEl: HTMLElement | null = null;
let quotaHoverCardsList: HTMLElement | null = null;
let quotaHoverTimer: number | null = null;

function hideQuotaHoverCard(): void {
  if (quotaHoverTimer !== null) {
    window.clearTimeout(quotaHoverTimer);
    quotaHoverTimer = null;
  }
  if (!quotaHoverCardEl || quotaHoverCardEl.classList.contains("hidden")) return;
  quotaHoverCardEl.classList.remove("visible");
  quotaHoverCardEl.classList.add("hidden");
  quotaHoverCardEl.setAttribute("aria-hidden", "true");
}

function initQuotaHoverCard(): void {
  const card = document.createElement("div");
  card.id = "quotaHoverCard";
  card.className = "quota-hover-card hidden";
  card.setAttribute("role", "tooltip");
  card.setAttribute("aria-hidden", "true");

  const head = document.createElement("div");
  head.className = "quota-hover-head";
  const title = document.createElement("span");
  title.className = "quota-hover-title";
  title.textContent = "三端剩余额度 (5h / 7天)";
  const hint = document.createElement("span");
  hint.className = "quota-hover-hint";
  hint.textContent = "点击展开明细";
  head.appendChild(title);
  head.appendChild(hint);

  const list = document.createElement("div");
  list.className = "quota-card-list";

  card.appendChild(head);
  card.appendChild(list);
  document.body.appendChild(card);

  quotaHoverCardEl = card;
  quotaHoverCardsList = list;

  const showCard = () => {
    if (!quotaHoverCardEl || !els.quotaPopover.classList.contains("hidden")) return;
    if (els.teleQuotaWrap.classList.contains("hidden")) return;
    if (!quotaHoverCardsList?.childElementCount) renderTelemetry();
    quotaHoverCardEl.classList.remove("hidden");
    quotaHoverCardEl.style.left = "0px";
    quotaHoverCardEl.style.top = "0px";
    const anchor = els.teleQuotaWrap.getBoundingClientRect();
    const box = quotaHoverCardEl.getBoundingClientRect();
    const pad = 8;
    const left = Math.max(pad, Math.min(window.innerWidth - box.width - pad, anchor.right - box.width));
    let top = anchor.top - box.height - 8;
    if (top < pad) top = Math.min(window.innerHeight - box.height - pad, anchor.bottom + 8);
    quotaHoverCardEl.style.left = `${Math.round(left)}px`;
    quotaHoverCardEl.style.top = `${Math.round(Math.max(pad, top))}px`;
    quotaHoverCardEl.setAttribute("aria-hidden", "false");
    quotaHoverCardEl.classList.add("visible");
  };

  const scheduleShow = () => {
    if (!els.quotaPopover.classList.contains("hidden")) return;
    if (quotaHoverTimer !== null) window.clearTimeout(quotaHoverTimer);
    quotaHoverTimer = window.setTimeout(() => {
      quotaHoverTimer = null;
      showCard();
    }, 120);
  };

  els.teleQuotaWrap.addEventListener("mouseenter", scheduleShow);
  els.teleQuotaWrap.addEventListener("mouseleave", hideQuotaHoverCard);
  els.teleQuotaWrap.addEventListener("focusin", showCard);
  els.teleQuotaWrap.addEventListener("focusout", hideQuotaHoverCard);
  els.teleQuotaWrap.addEventListener("pointerdown", hideQuotaHoverCard);
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") hideQuotaHoverCard();
  });
  window.addEventListener("scroll", hideQuotaHoverCard, true);
  window.addEventListener("blur", hideQuotaHoverCard);
}

async function boot(): Promise<void> {
  initGlobalTooltips();
  initQuotaHoverCard();
  initTabStripScroll();
  initSettingsTabs();
  initDockAgents();
  setupRoomHistory({
    current: () => ({id: collabRoomId, name: getActiveRoomName()}),
    rooms: () => rooms,
    read: (roomId, history) => callTool("collab_read_room", {roomId, history}),
  });
  setupModels({
    room: () => collabRoomId, call: args => callTool("collab_set_pipeline",args), hint: showTransientHint,
    refresh: async () => {await pollCollabOnce(true);},
    syncProfiles: () => {
      for (const [vendor,model] of [[els.bpPlannerVendor,els.bpPlannerModel],[els.bpImplVendor,els.bpImplModel],
        [els.bpVerifierVendor,els.bpVerifierModel],[els.bpHelperVendor,els.bpHelperModel]]) {
        if (vendor.value === "api") populateBlueprintModelSelect(model, "api", model.value);
      }
    }
  });
  const terminal = setupTerminal({
    room: () => collabRoomId,
    call: args => callTool("collab_set_pipeline", args),
    hint: showTransientHint,
  });
  document.getElementById("openTerminalBtn")!.onclick = () => terminal.open();
  gitPanelUi = new GitDiffPanelController(document.getElementById("gitDiffPane")!, {
    callTool,
    getRoomId: () => collabRoomId,
    showHint: showTransientHint,
    insertFeedback(text: string, roomId: string) {
      if (roomId !== collabRoomId || !text.trim()) return;
      swarmUi?.setTab("chat");
      els.promptInput.value += (els.promptInput.value ? "\n\n" : "") + text.trim();
      autoResizeComposer();
      els.promptInput.focus();
      els.promptInput.setSelectionRange(els.promptInput.value.length, els.promptInput.value.length);
      showTransientHint("反馈已加入草稿，请确认发送对象后发送。", 3200);
    },
    refreshRoom: async () => {
      await pollCollabOnce(true);
    },
  });
  swarmUi = new SwarmUiController({
    callTool,
    getRoomId: () => collabRoomId,
    getRoomContext: () => ({
      name: getActiveRoomName(), cwd: roomCwd, commander: getCommanderDisplayName(),
      confirm: currentDispatchPolicy() !== "auto", policyLabel: dispatchPolicyNames[currentDispatchPolicy()],
    }),
    deliverNative: async (result, roomId) => {
      if (roomId !== collabRoomId) throw new Error("频道已变更，请回到原频道重试。");
      if (typeof result.terminalCommand === "string" && result.terminalCommand) {
        if (!await terminal.open(result.terminalCommand)) throw new Error("未能打开本地终端，原生派群尚未启动。");
        return "AG 原生派群命令已准备，请在终端确认。";
      }
      const prompt = String(result.idePrompt || "");
      const bound = String(result.ideConversationId || "");
      if (!result.deliverViaIdeHost || !prompt.startsWith("/swarm ") || bound !== agIdeConversationId) {
        throw new Error("原生派群指令或 IDE 绑定已变更，已拦截。");
      }
      if (!hostCanSendMessage) throw new Error("宿主未开放 IDE 直发。请在本机独立窗口打开派群，使用 AG 原生模式。");
      if ((!bound || getVerifiedOwnerIdeConvId() !== bound) &&
          !window.confirm("尚未核实当前 IDE 对话与频道的绑定。确认在当前 Antigravity 对话发起原生 /swarm？")) {
        throw new Error("已取消，原生蜂群未启动。");
      }
      await sendPromptToIdeHost(prompt, roomId, bound);
      return "已送达 IDE，请在 Antigravity 确认原生蜂群是否启动。";
    },
    getSeatLimit: () => swarmMaxWorkers,
    createDialogCommitField,
    releaseDialogCommitField: () => { dialogCommitField = null; },
    openSeatSettings: opener => openEngineFieldSettings(opener, els.swarmMaxWorkersSelect),
    openPolicySettings: opener => openEngineFieldSettings(opener, els.agOrchestrateField),
    getDefaultVendor: () => (mode === "claude" ? "claude" : "codex"),
    showHint: showTransientHint,
    fetchImagePreview,
    openLightbox: (title, target, info, opener) => openImageLightbox(title, target, info, opener),
    renderBoardMarkdown: (text, scope, jump) => renderMarkdown(text, scope, false, jump).root,
    toggleWide: setSwarmWide,
    insertComposerPrefix: (prefix: string) => {
      const cur = els.promptInput.value.trimStart();
      if (!cur.toLowerCase().startsWith(prefix.trim().toLowerCase())) {
        els.promptInput.value = `${prefix}${cur}`;
      }
      autoResizeComposer();
      els.promptInput.focus();
    },
    refreshRoom: async () => {
      await pollCollabOnce(false);
    },
    onTabChange: (tab: SwarmTab, opener) => {
      if (tab === "chat") setSwarmWide(false, false);
      if (tab === "git") void gitPanelUi?.refresh(false);
      if (opener && els.appShell.dataset.swarmWide !== "true" &&
          (!els.shellDock.contains(opener) || els.shellDockCompact.contains(opener))) {
        const dockTab = els.shellDock.querySelector<HTMLElement>(`[role="tab"][data-dock-tab="${tab}"]`);
        openDockOverlay(opener, dockTab);
      }
      syncSplitLayout(false);
      updateScrollButtonUI();
    },
  });
  updateShellLayout(els.appShell.clientWidth, els.appShell.clientHeight);
  updateModeChrome();
  if (STANDALONE_CFG) {
    els.bootSplashStatus.textContent = "正在连接独立桌面引擎 (WebSocket)…";
    document.title = `多端协同台 v${STANDALONE_CFG.version || pluginVersion}`;
    document.body.dataset.standalone = "true";
    applyDocumentTheme("dark");
    document.documentElement.dataset.theme = "dark";
    hostCanSendMessage = false;
    connectStandaloneWebSocket();
  } else {
    els.bootSplashStatus.textContent = "正在连接协同宿主…";
    await app.connect();
    const ctx = app.getHostContext();
    if (ctx?.theme) {
      applyDocumentTheme(ctx.theme);
      document.documentElement.dataset.theme = ctx.theme;
    }
    if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);

    const caps = app.getHostCapabilities();
    hostCanSendMessage = Boolean(caps?.message);
    if (hostCanSendMessage) {
      els.shareSummaryBtn.classList.remove("hidden");
    }

    applyHostConversationContext(ctx);
  }
  els.bootSplashStatus.textContent = "正在同步频道实况…";

  if (!hydratedFromToolResult) {
    const context = viewGeneration;
    const request = ++snapshotGeneration;
    const hostContext = hostContextGeneration;
    const current = () => !userSwitchedRoom && context === viewGeneration
      && request === snapshotGeneration && hostContext === hostContextGeneration;
    try {
      const snapArgs: Record<string, unknown> = {
        cursor: eventCursor,
        turnLimit: 8,
      };
      if (selectedThreadId) snapArgs.threadId = selectedThreadId;
      if (explicitRoomArg) snapArgs.roomId = explicitRoomArg;
      const bootIdeCid = explicitIdeConvArg || hostContextIdeConvId;
      if (bootIdeCid) snapArgs.ideConversationId = bootIdeCid;
      const snap = await callTool("codex_ui_snapshot", snapArgs);
      if (current()) hydrateFromSnapshot(snap);
    } catch {
      if (current()) {
        await refreshThreads();
        if (!userSwitchedRoom && request === snapshotGeneration && hostContext === hostContextGeneration) {
          await pollCollabOnce(true);
        }
      }
    }
  }

  window.setInterval(() => {
    const now = Date.now();
    if (Math.floor(now / 1000) % 15 === 0) pruneExpiredSwarmWarnings();
    const liveNodes = document.querySelectorAll<HTMLElement>(".wx-live-dur[data-live-start-ms]");
    for (const el of liveNodes) {
      const startMs = Number(el.dataset.liveStartMs || 0);
      if (startMs > 0) {
        const elapsed = formatElapsedDuration(Math.max(0, (now - startMs) / 1000));
        syncLabel(el, el.classList.contains("sw-mem-time") ? elapsed.replaceAll(" ", "") : elapsed);
      }
    }
    if (
      (activeTurnId && turnStartedAtMs) ||
      (codexCliRunning && codexCliStartedAtMs) ||
      ((hasActiveClaudeTask || claudeHealth.running) && (claudeHealth.activeStartedAtMs || claudeTaskStartedAtMs)) ||
      (agHealth.running && agHealth.activeStartedAtMs) ||
      (mode !== "rollout" && swarmRoomSignals.get(collabRoomId)?.working.length)
    ) {
      updateProgressStrip();
    }
  }, 1000);
  schedulePolling();
}

const bootFadeMs = 320;
const bootDeadlineMs = 7000;

function dismissBootSplash(): void {
  const splash = els.bootSplash;
  if (splash.hidden || splash.classList.contains("is-leaving")) return;
  splash.setAttribute("aria-hidden", "true");
  splash.classList.add("is-leaving");
  delete document.documentElement.dataset.booting;
  els.appShell.inert = false;
  if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
    splash.hidden = true;
  } else {
    window.setTimeout(() => { splash.hidden = true; }, bootFadeMs);
  }
}

async function startMonitor(): Promise<void> {
  // The deadline is independent of the host handshake and the initial room read.
  const timeUntilFade = Math.max(0, bootDeadlineMs - bootFadeMs - performance.now());
  const fallback = window.setTimeout(dismissBootSplash, timeUntilFade);
  try {
    await new Promise<void>(resolve => {
      // Let the static splash paint before starting sync. An offscreen iframe may not get a frame.
      const frameFallback = window.setTimeout(resolve, 120);
      window.requestAnimationFrame(() => window.requestAnimationFrame(() => {
        window.clearTimeout(frameFallback);
        resolve();
      }));
    });
    await boot();
  } catch (error) {
    console.warn("协同台启动失败", error);
    showTransientHint("协同台启动失败，请刷新重试");
  } finally {
    window.clearTimeout(fallback);
    dismissBootSplash();
  }
}

void startMonitor();
