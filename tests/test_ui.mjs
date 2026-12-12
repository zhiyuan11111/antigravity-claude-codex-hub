// node --test tests/test_ui.mjs  (uses the existing ui-src dependencies)
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import vm from "node:vm";

const ui = new URL("../ui-src/", import.meta.url);
const { transformSync } = createRequire(new URL("package.json", ui))("esbuild");
const source = readFileSync(new URL("app.ts", ui), "utf8");
const section = (start, end) => {
  const a = source.indexOf(start);
  const b = source.indexOf(end, a + 1);
  assert.ok(a !== -1 && b > a, `Missing app section ${start}`);
  return source.slice(a, b);
};
const transpile = text => transformSync(text, { loader: "ts", target: "es2022" }).code;
const capacityCode = transpile(readFileSync(new URL("swarm-capacity.ts", ui), "utf8").replaceAll("export ", ""));
const capacity = vm.runInNewContext(capacityCode + "\n({seatLimit,swarmCapacity,batchTasks,countOptions})", {
  Option: class { constructor(text, value) { this.text = text; this.value = value; } },
});
const fakeElement = () => ({
  children: [], classList: { add() {} },
  append(...nodes) { this.children.push(...nodes); },
  appendChild(node) { this.children.push(node); },
  querySelectorAll() { return []; },
});
const document = { createElement: fakeElement };
const turn = () => new Promise(resolve => setImmediate(resolve));
const success = async () => ({ ok: true });
const noop = () => {};

const gitCode = transpile(readFileSync(new URL("git-panel.ts", ui), "utf8").replace("export class", "class"));
const GitPanel = vm.runInNewContext(gitCode + "\nGitDiffPanelController", { document, window: { confirm: () => true } });
function makePanel() {
  const requests = [], hints = [];
  const host = {
    room: "A", getRoomId: () => host.room, showHint: msg => hints.push(msg), refreshRoom: noop,
    callTool: (_, args) => new Promise((resolve, reject) => requests.push({ ...args, resolve, reject })),
  };
  return { p: new GitPanel(fakeElement(), host), host, requests, hints };
}
function status(roomId, paths = []) {
  return { ok: true, roomId, git: { isGitRepo: true, files: paths.map(path => ({ path })) }, checkpoints: [{ id: roomId, roomId }] };
}

test("late status cannot overwrite a new room, including A -> B -> A", async () => {
  const { p, host, requests } = makePanel();
  const old = p.refresh();
  host.room = "B";
  const next = p.refresh(true);
  requests[1].resolve(status("B", ["b.txt"]));
  await next;
  requests[2].resolve({ diff: "B" });
  await turn();
  assert.equal(p.selectedDiffText, "B");
  host.room = "A";
  p.resetWorkspace();
  assert.equal(p.checkpoints.length, 0);
  assert.equal(p.selectedDiffText, "");
  const latest = p.refresh(true);
  requests[0].resolve(status("A", ["stale"]));
  await old;
  assert.equal(p.loading, true);
  assert.equal(p.checkpoints.length, 0);
  requests[3].resolve(status("A"));
  await latest;
  assert.equal(p.checkpoints[0].id, "A");
  await p.runRollback({ id: "B", roomId: "B" }, false);
  assert.equal(requests.length, 4);
});

test("diff responses and errors cannot overtake a newer selection", async () => {
  const { p, requests } = makePanel();
  const x = p.loadFileDiff("one.txt");
  const y = p.loadFileDiff("two.txt");
  const z = p.loadFileDiff("one.txt");
  requests[1].reject(Error("late failure"));
  requests[2].resolve({ diff: "new" });
  requests[0].resolve({ diff: "old" });
  await Promise.all([x, y, z]);
  assert.equal(p.selectedFile, "one.txt");
  assert.equal(p.selectedDiffText, "new");
  assert.equal(p.loadingDiff, false);
});

test("late Git mutation cannot affect a different room", async () => {
  for (const action of ["createManualCheckpoint", "runCommit", "runRollback", "mergeWorktree", "cleanupWorktree"]) {
    const { p, host, requests, hints } = makePanel();
    const writing = p[action](action === "runRollback" ? { roomId: "A", id: "a" } : "commit", true);
    assert.equal(requests[0].roomId, "A");
    host.room = "B";
    p.resetWorkspace();
    p.commitDraft = "B";
    requests[0].resolve(status("A"));
    await writing;
    assert.equal(p.commitDraft, "B");
    assert.equal(hints.length, 0);
    assert.equal(requests.length, 1);
    assert.equal(p.checkpoints.length, 0);
  }
});

test("rollback success requires a verified backup, failures refresh state", async () => {
  for (const ok of [false, true]) {
    const { p, requests, hints } = makePanel();
    const rollback = p.runRollback({ roomId: "A", id: "a" }, true);
    requests[0].resolve({ ok: true, restoredFiles: true, restoreResult: { ok: true, backupCheckpoint: { ok, id: "ref" } } });
    await turn();
    assert.equal(requests[1].action, "git_status");
    requests[1].resolve(status("A"));
    await rollback;
    assert.equal(hints[0].includes("已保存回滚前文件备份"), ok);
    assert.equal(hints[0].includes("失败"), !ok);
  }
});

// Exercise production handlers without bootstrapping MCP, a browser or a real hub.
const handlers = transpile([
  section("const AG_MENTION_PREFIX_RE", "function updateRouteChip"),
  section("function getEffectiveTarget", "function getCommanderShortTag"),
  section("function resetRollout", "function setSplitRoomIds"),
  section("function setCurrentRoom", "function formatCompactTokens"),
  section("function formatCompactTokens", "function renderTelemetry"),
  section("async function refreshAllQuotas", "let selectedContextProvider"),
  section("function extractCodexTurnId", "function loadHistoryItems"),
  section("const feedTextHashes", "function updateScrollButtonUI"),
  section("function normalizeAgentTaskId", "function resolveSenderModelTag"),
  section("function computePaneDigest", "function buildSplitPaneStructure"),
  section("async function pollRolloutOnce", "async function syncExternalThreadUpdatesIfNeeded"),
  section("function upsertItemInStore", "function upsertBridgeItem"),
  section("function addOptimisticUserBubble", "interface DotParsedStep"),
  section("function wasDispatched", "interface SenderGroup"),
  section("function currentDraft", "async function handleCreateThread"),
  section("function switchRoomCommander", "els.cmdAgBtn.onclick"),
  "function cliState(data) {" + section("const codexCliEv =", "const dotEv =") + "}",
].join("\n"));
function panel() {
  const env = {
    ...capacity,
    els: { promptInput: { value: "", focus: noop }, sendBtn: {}, refreshQuotaBtn: {}, refreshUsageBtn: {} },
    renderTelemetry: noop, quotaRefreshGeneration: 0, telemetryData: null, timeZoneMode: "utc8",
    rolloutPollGeneration: 0, rolloutFileId: "", rolloutMeta: {}, rolloutItems: [],
    taskTokenMap: {}, turnUsageByTurnId: new Map(), codexTurnModels: {},
    claudeHealth: {}, claudeLiveTaskId: "", claudeLiveRunning: false, claudeLiveStartedAtMs: 0,
    claudeLiveTurnUsage: null, claudeEffort: "", effectiveClaudeModelLabel: () => "Claude",
    agLiveTurnUsage: null, agLiveTaskId: "", agHealth: {}, dotLiveRunning: false, dotHealth: {},
    claudeEngine: "cli", claudePermMode: "", codexCliRunning: false, agIdeConversationId: "", configDefaults: {},
    personaStyle: "", personaWatermark: false, roomStatuses: {}, formatElapsedDuration: String,
    document, renderComposerAttachments: noop, autoResizeComposer: noop, resetRollout: noop, updateModeChrome: noop,
    renderFeed: noop, renderRouteTargetPopover: noop, pollCollabOnce: noop, pollOnce: noop, updateTopBadges: noop,
    renderMarkdown: () => ({ root: {} }), formatTimeClock: noop, formatFullDateTime: noop,
    getVerifiedOwnerIdeConvId: () => "", syncCodexServiceTierUi: noop, cleanLinkTarget: v => v, normalizeTsMs: v => v,
    mode: "collab", collabRoomId: "A", rooms: [{ id: "A" }, { id: "B" }], roomCommander: "claude", collabTarget: "claude",
    agExecutor: "auto", agEngine: "agy_cli", codexEngine: "app_server", selectedThreadId: "A1", collabCodexThreadId: "A1",
    codexEffort: "", codexModel: "", codexServiceTier: "", activeTurnId: null, wakeMode: "auto", roomCwd: "",
    gitPanelUi: null, swarmUi: { resetRoomControls: noop, getLiveMemberNames: () => ["worker"], getSelectedChannel: () => "team", getTab: () => "chat" },
    viewGeneration: 0, roomSelectionGeneration: 0, roomSettingsGeneration: 0, splitPollGeneration: 0, collabPollGeneration: 0,
    MAX_COMPOSER_IMAGES: 6, confirmedSettings: null, roomSettingsWrites: new Map(), approvedTaskIds: new Set(),
    dispatchedTaskIds: new Set(), roomDrafts: new Map(), sendingRooms: new Set(), optimisticUsersByRoom: new Map(),
    pendingLocalUsers: [], bridgeItems: [], bridgeItemIndex: new Map(), pendingImages: [], imagePreviewCache: new Map(),
    hints: [], calls: [], rpc: success, showTransientHint: msg => env.hints.push(msg),
    callTool: (name, args) => { env.calls.push([name, args]); return env.rpc(name, args); },
  };
  vm.runInNewContext(handlers, env);
  return env;
}

test("switching rooms during image upload recovers original draft only in A", async () => {
  for (const [mode, text] of [["collab", "@worker hi"], ["collab", "@dot hi"], ["bridge", "@codex hi"]]) {
    const e = panel();
    e.mode = mode;
    e.els.promptInput.value = text;
    e.pendingImages = [{ name: "a.png", id: "A1" }];
    const wait = Promise.withResolvers();
    e.rpc = () => wait.promise;
    const sending = e.handleSend();
    e.setCurrentRoom("B");
    e.els.promptInput.value = "B draft";
    e.pendingImages = [{ id: "B1" }];
    wait.resolve({ ok: true, path: "a.png" });
    await sending;
    assert.equal(e.calls.length, 1);
    assert.equal(e.calls[0][1].roomId, "A");
    assert.equal(e.els.promptInput.value, "B draft");
    assert.equal(e.pendingImages[0].id, "B1");
    assert.equal(e.bridgeItems.length, 0);
    assert.equal(e.optimisticUsersByRoom.size, 0);
    assert.match(e.hints.at(-1), /恢复.*A/);
    e.setCurrentRoom("A");
    assert.equal(e.els.promptInput.value, text);
    assert.equal(e.pendingImages[0].id, "A1");
    assert.equal(e.els.sendBtn.disabled, false);
  }
});

test("board send failure preserves the failed message and newer input", async () => {
  const e = panel();
  e.els.promptInput.value = "@worker hello";
  e.pendingImages = [{ id: "a" }];
  e.rpc = async name => name === "hub_post_message" ? { ok: false, error: "offline" } : { path: "a.png" };
  const sending = e.handleSend();
  e.els.promptInput.value = "new";
  await sending;
  assert.equal(e.calls[1][1].channel, "team");
  assert.equal(e.els.promptInput.value, "@worker hello\nnew");
  assert.equal(e.pendingImages[0].id, "a");
  assert.match(e.hints[0], /offline/);
});

test("five dispatch targets stay consistent in send feedback, approval and history", async () => {
  for (const [target, label] of Object.entries({ dot: "Dot", gemini: "Gemini", codex: "Codex", claude: "Claude", antigravity: "Antigravity" })) {
    const e = panel();
    e.els.promptInput.value = "@" + target + " hello";
    await e.handleSend();
    assert.equal(e.calls[0][1].target, target);
    assert.ok(e.hints[0].endsWith(label), e.hints[0]);
    const card = e.buildApprovalGateCard({ meta: "dispatch:" + target + ":task1", taskId: "task1" }, "B");
    const button = card.children[2].children[0];
    assert.ok(button.textContent.endsWith(label));
    await button.onclick();
    assert.equal(e.calls[1][1].roomId, "B");
    assert.equal(e.wasDispatched("dispatched_to_" + target), true);
    assert.equal(e.wasDispatched("awaiting_approval"), false);
  }
});

test("settings: rejection, missing data and offline never report a commander switch", async () => {
  for (const rpc of [async () => ({ ok: false }), success, async () => { throw Error("offline"); }]) {
    const e = panel();
    e.rpc = rpc;
    e.switchRoomCommander("codex");
    await turn();
    assert.equal(e.roomCommander, "claude");
    assert.equal(e.hints.length, 1);
    assert.match(e.hints[0], /保存失败/);
  }
  const e = panel();
  e.rpc = async (_, args) => ({ ok: true, room: { id: "A", ...args } });
  e.switchRoomCommander("codex");
  await turn();
  assert.equal(e.roomCommander, "codex");
  assert.match(e.hints[0], /已切换总指挥/);
});

test("CLI clock uses backend start and cannot leak into a different room", () => {
  const e = panel();
  const data = { codexCliEvents: { running: true, activeStartedAtMs: 1234567 } };
  e.cliState(data);
  assert.equal(e.codexCliStartedAtMs, 1234567);
  e.setCurrentRoom("B");
  assert.equal(e.codexCliRunning, false);
  assert.equal(e.codexCliStartedAtMs, 0);
  e.setCurrentRoom("A");
  e.cliState(data);
  assert.equal(e.codexCliStartedAtMs, 1234567);
});

test("handoff feedback follows both roles and pipeline, including legacy defaults", () => {
  const e = panel();
  for (const commander of ["claude", "codex", "antigravity"]) {
    for (const executor of ["codex", "antigravity", "claude", "auto"]) {
      Object.assign(e, { roomCommander: commander, agExecutor: executor, collabPipelineMode: "free" });
      assert.equal(e.handoffHint("claude"), "");
      assert.equal(e.handoffHint("codex"), "");
      e.collabPipelineMode = "plan_then_ag";
      for (const sender of ["claude", "codex"]) {
        const expected = commander === sender && executor === "antigravity" ? " → 确认交 AG" : "";
        assert.equal(e.handoffHint(sender), expected);
      }
      e.collabPipelineMode = "auto_relay";
      assert.equal(e.handoffHint("codex"), "");
      assert.equal(e.handoffHint("claude"), commander === "claude" && executor !== "antigravity" ? " → 自动交 Codex" : "");
    }
  }
  Object.assign(e, { roomCommander: "", collabTarget: "codex", collabPipelineMode: "plan_then_ag" });
  assert.equal(e.handoffHint("codex"), " → 确认交 AG");
});

test("late task rejection keeps B input and restores A, without an optimistic ghost", async () => {
  const e = panel();
  const wait = Promise.withResolvers();
  e.els.promptInput.value = "@gemini review";
  e.pendingImages = [{ id: "A" }];
  e.rpc = async (name) => name === "collab_assign_task" ? wait.promise : { ok: true, path: "A.png" };
  const sending = e.handleSend();
  await turn();
  assert.equal(e.calls[1][1].images[0], "A.png");
  e.setCurrentRoom("B");
  e.els.promptInput.value = "B draft";
  wait.resolve({ ok: false, error: "disabled" });
  await sending;
  assert.equal(e.els.promptInput.value, "B draft");
  assert.equal(e.optimisticUsersByRoom.size, 0);
  e.setCurrentRoom("A");
  assert.equal(e.els.promptInput.value, "@gemini review");
  assert.equal(e.pendingImages[0].id, "A");
});

test("a late settings response cannot change another room or its speed tier", async () => {
  const e = panel();
  const wait = Promise.withResolvers();
  e.rpc = () => wait.promise;
  e.codexServiceTier = "flex";
  const write = e.saveRoomSettings({ codexServiceTier: "default" });
  e.setCurrentRoom("B");
  wait.resolve({ ok: true, room: { id: "A", codexServiceTier: "default" } });
  assert.equal(await write, false);
  assert.equal(e.codexServiceTier, "");
  assert.equal(e.hints.length, 0);
});

test("room seats support every integer from 1 to 64 and retain explicit room choices", async () => {
  const { seatLimit, countOptions } = capacity;
  assert.equal(seatLimit(undefined), 32);
  assert.equal(seatLimit(99), 64);
  const select = { value: "2", options: [], replaceChildren(...options) { this.options = options; } };
  countOptions(select, String);
  assert.equal(select.value, "2");
  assert.equal(select.options.length, 64);
  for (let n = 1; n <= 64; n++) {
    assert.equal(seatLimit(n), n);
    assert.equal(select.options[n - 1].value, String(n));
  }
  const e = panel();
  e.applyRoomFields({id: "A", swarmMaxWorkers: 28}, false);
  e.rpc = async () => ({ok: true, room: {id: "A", swarmMaxWorkers: 32}});
  assert.equal(await e.saveRoomSettings({swarmMaxWorkers: 64}), false);
  assert.equal(e.swarmMaxWorkers, 28);
  e.rpc = async () => ({ok: true, room: {id: "A", swarmMaxWorkers: 64}});
  assert.equal(await e.saveRoomSettings({swarmMaxWorkers: 64}), true);
  assert.equal(e.swarmMaxWorkers, 64);
});

test("seat and count edits send minimal room patches and preserve read-only blueprints", async () => {
  const sent = [];
  const els = {swarmMaxWorkersSelect: {value: "28"}, bpImplCount: {value: "20"}};
  const env = {
    els: new Proxy(els, {get: (obj, prop) => obj[prop] ?? {value: "x", classList: {contains: () => true}}}),
    swarmBlueprintBundle: {effective: {
      implementer: {permMode: "readonly_plan"}, verifier: {workspace: "share"},
      helpers: {autoNarrator: false, autoMonitor: false},
    }},
    MAX_SWARM_SEATS: 64, swarmMaxWorkers: 28, showTransientHint: noop,
    saveRoomSettings: async patch => { sent.push(patch); return true; },
    updateSwarmBlueprint: patch => sent.push(patch),
  };
  vm.runInNewContext(transpile([
    section("function collectBlueprintFromForm", "let blueprintRequest"),
    section("els.swarmMaxWorkersSelect.onchange", "els.swarmAutoNarratorBtn.onclick"),
    section("els.bpImplCount.onchange", "els.bpImplWs.onchange"),
  ].join("\n")), env);
  await els.swarmMaxWorkersSelect.onchange();
  els.bpImplCount.onchange();
  assert.deepEqual(JSON.parse(JSON.stringify(sent)), [
    {swarmMaxWorkers: 28},
    {action: "save_swarm_blueprint", swarmBlueprint: {preset: "custom", implementer: {count: 20}}, saveAsGlobal: false},
  ]);
  const bp = env.collectBlueprintFromForm();
  assert.equal(bp.implementer.permMode, "readonly_plan");
  assert.equal(bp.verifier.workspace, "share");
  assert.equal(bp.helpers.autoNarrator, false);
  assert.equal(bp.helpers.autoMonitor, false);
});

test("one planner, one verifier and six reviewers leave 20 of 28 seats", () => {
  const members = [
    {name: "planner", role: "worker", state: "waiting", permMode: "readonly_plan"},
    {name: "check", role: "verifier", state: "stopped"},
    ...Array.from({length: 6}, (_, i) => ({name: "inspect-" + i, role: "worker", state: "working"})),
    ...["coordinator", "narrator", "monitor"].map(role => ({name: role, role, state: "working"})),
    {name: "retired", role: "worker", state: "killed"},
  ];
  const bp = {kickoffMode:"meeting_then_spawn", planner:{enabled:true}, verifier:{enabled:true}, implementer:{count:20}};
  const seats = capacity.swarmCapacity(members, 28, bp);
  assert.equal(seats.used, 8);
  assert.equal(seats.available, 20);
  assert.equal(seats.implementers, 20);
  assert.equal(seats.required, 28);
  assert.equal(capacity.swarmCapacity(members, 8, bp).available, 0);
  assert.equal(capacity.swarmCapacity(members, 32, bp).available, 24);
  assert.equal(capacity.swarmCapacity([], 22, bp).implementers, 20);
  assert.equal(capacity.swarmCapacity([], 22, {...bp,kickoffMode:"direct_spawn"}).implementers, 21);
});

test("batch assignments are numbered in order and a partial list cannot silently change n", () => {
  const tasks = Array.from({length: 20}, (_, i) => "task " + (i + 1));
  assert.deepEqual([...capacity.batchTasks(tasks.join("\r\n\n"), 20)], tasks);
  assert.throws(() => capacity.batchTasks("x\ny", 20), /20/);
  assert.equal(capacity.batchTasks("", 20).length, 0);
  assert.equal(capacity.batchTasks("stale", 1).length, 0);
});

function summary(total, asOfMs = 1, roomId = "A", threadId = "A1") {
  return { roomId, threadId, asOfMs, session: { totalTokens: total, cacheHitPct: 81 },
    currentTokPerSec: 33.6, todayTokens: total + 500, monthTokens: total + 1000 };
}

test("empty summaries cannot retain another room, thread, timezone or view's telemetry", () => {
  const e = panel();
  assert.ok(e.applyTelemetryData(summary(50, 100)));
  assert.equal(e.applyTelemetryData(summary(21, 90)), false);
  assert.equal(e.telemetryData.session.totalTokens, 50);
  e.setCurrentRoom("B");
  assert.equal(e.applyTelemetryData({}), false);
  assert.equal(e.telemetryData, null);
  assert.equal(e.applyTelemetryData(summary(10, 120)), false);
  e.setBoundCodexThread("B1");
  assert.equal(e.applyTelemetryData(summary(10, 120, "B", "B2")), false);
  assert.ok(e.applyTelemetryData(summary(10, 120, "B", "B1")));
  e.applyRoomFields({id:"B", timeZoneMode:"local"}, false);
  assert.equal(e.telemetryData, null);
  e.applyTelemetryData(summary(10, 120, "B", "B1"));
  e.setViewMode("bridge");
  assert.equal(e.telemetryData, null);
  e.setSelectedThread("B2");
  assert.ok(e.applyTelemetryData(summary(13, 120, "B", "B2")));
  e.setSelectedThread("B3");
  assert.equal(e.telemetryData, null);
});

test("rollout stats follow the actual session file, including refresh without a selected thread", async () => {
  const e = panel();
  e.setSelectedThread("");
  e.setViewMode("rollout");
  e.rpc = async (name, args) => {
    assert.equal(args.roomId, "A");
    if (name === "codex_tail_rollout") {
      return {fileId:"file1", sessionMeta:{id:"r1"}, telemetry: summary(87, 3, "A", "r1")};
    }
    assert.equal(args.threadId, "r1");
    return {ok:true, telemetry:summary(99, 4, "A", "r1")};
  };
  await e.pollRolloutOnce();
  assert.equal(e.telemetryData.session.totalTokens, 87);
  await e.refreshAllQuotas();
  assert.equal(e.telemetryData.session.totalTokens, 99);
  e.rpc = async () => ({fileId:"file2",sessionMeta:{id:"r2"},telemetry:summary(888, 5, "A", "r1")});
  await e.pollRolloutOnce();
  assert.equal(e.telemetryData, null);
});

test("old quota refresh cannot clobber another room's totals, hint or in-flight button", async () => {
  const e = panel();
  const a = Promise.withResolvers(), b = Promise.withResolvers();
  e.rpc = (_, args) => args.roomId === "A" ? a.promise : b.promise;
  const old = e.refreshAllQuotas();
  e.setCurrentRoom("B");
  e.setBoundCodexThread("B1");
  assert.equal(e.els.refreshQuotaBtn.disabled, false);
  e.applyTelemetryData(summary(100, 1, "B", "B1"));
  const next = e.refreshAllQuotas();
  a.resolve({ok: true, telemetry: summary(270400, 20)});
  await old;
  assert.equal(e.telemetryData.session.totalTokens, 100);
  assert.equal(e.telemetryData.todayTokens, 600);
  assert.equal(e.els.refreshQuotaBtn.disabled, true);
  assert.equal(e.els.refreshUsageBtn.disabled, true);
  assert.deepEqual(e.hints, []);
  b.resolve({ok: true, telemetry: summary(105, 2, "B", "B1")});
  await next;
  assert.equal(e.els.refreshQuotaBtn.disabled, false);
  assert.equal(e.telemetryData.monthTokens, 1105);
  assert.equal(e.els.refreshUsageBtn.disabled, false);
  for (const reply of [{ok:false,error:"offline"}, {ok:true,telemetry:{}}]) {
    e.rpc = async () => reply;
    await e.refreshAllQuotas();
    assert.match(e.hints.at(-1), /刷新失败/);
    assert.equal(e.telemetryData.session.totalTokens, 105);
  }
});

function groupUsage(e, sender, taskId, turnId = "", item = {}, ctx, index = 1) {
  const group = {sender, taskId, turnId, firstTs: 10, items: [{taskId, ...item}]};
  return e.resolveGroupUsage(group, index, new Map([[turnId, 1]]), new Map([[sender + ":" + taskId, 1]]), ctx);
}

test("Claude never borrows another worker's session total, speed or cache hit", () => {
  const e = panel();
  Object.assign(e, {claudeLiveRunning: true, claudeLiveTaskId: "task_c", claudeLiveStartedAtMs: 999});
  for (const total of [225400, 270400]) {
    e.applyTelemetryData(summary(total));
    const {usage} = groupUsage(e, "claude", "task_c");
    assert.equal(usage.totalTokens, 0);
    assert.equal(usage.tokPerSec, 0);
    assert.equal(usage.cacheHitPct, undefined);
    assert.equal(usage.startedAtMs, 999);
  }
  e.claudeLiveTurnUsage = {provider:"claude",turnId:"task_c",totalTokens:123,tokPerSec:10,cacheHitPct:0};
  assert.equal(groupUsage(e, "claude", "task_c").usage.totalTokens, 123);
  assert.equal(groupUsage(e, "claude", "task_c").usage.cacheHitPct, 0);
  assert.equal(groupUsage(e, "claude", "task_other", "", {running:true}), null);
  e.taskTokenMap.task_c = {provider:"claude",totalTokens:160,tokPerSec:7,estimated:false};
  const done = groupUsage(e, "claude", "task_c");
  assert.equal(done.isLive, false);
  assert.doesNotMatch(e.formatTurnUsageTooltip(done.usage), /估算|Desktop|~/);
});

test("Codex CLI resolves task receipts once, only in the appropriate room and provider", () => {
  const e = panel();
  e.applyTelemetryData({...summary(500),liveTurn:{provider:"codex",turnId:"turnA",totalTokens:4700,tokPerSec:17,running:true}});
  assert.equal(groupUsage(e, "codex", "task_cli", "", {running:true}), null);
  assert.equal(groupUsage(e, "codex", "", "turnB", {running:true}), null);
  e.taskTokenMap.task_cli = e.parseTurnUsage({provider:"codex",model:"m",totalTokens:25,tokPerSec:5});
  assert.equal(groupUsage(e, "codex", "task_cli").usage.totalTokens, 25);
  assert.equal(groupUsage(e, "codex", "task_cli", "", {}, undefined, 0), null);
  assert.equal(groupUsage(e, "claude", "task_cli"), null);
  const ctx = {isActiveRoom:false,taskTokens:{},turnUsages:new Map()};
  assert.equal(groupUsage(e, "codex", "task_cli", "", {}, ctx), null);
  ctx.taskTokens.task_cli = {provider:"codex",totalTokens:99,tokPerSec:6};
  assert.equal(groupUsage(e, "codex", "task_cli", "", {}, ctx).usage.totalTokens, 99);
});

test("final receipts replace estimated live Codex and AG turns even before cache expiry", () => {
  const e = panel();
  const live = {provider:"codex",turnId:"turnA",totalTokens:720,tokPerSec:33.6,running:true,estimated:true};
  e.applyTelemetryData({...summary(500),liveTurn: live});
  e.activeTurnId = "turnA";
  const shown = groupUsage(e, "codex", "", "turnA");
  assert.match(e.formatTurnUsageTooltip(shown.usage), /~720.*估算/);
  assert.doesNotMatch(e.formatTurnUsageTooltip(shown.usage), /Desktop/);
  const receipt = {provider:"codex",turnId:"turnA",totalTokens:99999,tokPerSec:7.1,running:false};
  assert.equal(groupUsage(e, "codex", "", "turnA", {turnUsage:receipt}).usage.totalTokens, 99999);
  e.turnUsageByTurnId.set("turnA", receipt);
  assert.equal(groupUsage(e, "codex", "", "turnA").isLive, false);
  e.agLiveTaskId = "task_ag";
  e.agLiveTurnUsage = {...live,provider:"antigravity",turnId:"task_ag"};
  assert.equal(groupUsage(e, "antigravity", "task_ag").usage.totalTokens, 720);
  assert.equal(groupUsage(e, "antigravity", "task_other", "", {running:true}), null);
  e.taskTokenMap.task_ag = {provider:"antigravity",totalTokens:930,tokPerSec:10};
  assert.equal(groupUsage(e, "antigravity", "task_ag").usage.totalTokens, 930);
});

test("same-key updates invalidate active and split pane digests, including speed and cache-only changes", () => {
  const e = panel();
  const rows = [{key:"hub:1",taskId:"task_c",text:"hi",sender:"claude"}];
  const usage = {provider:"claude",totalTokens:10,tokPerSec:5};
  e.taskTokenMap.task_c = usage;
  e.getOrCreatePaneCache = () => ({taskTokenMap:e.taskTokenMap,turnUsageByTurnId:new Map(),codexTurnModels:{}});
  for (const patch of [{totalTokens:100},{tokPerSec:17},{estimated:true},{cachedInputTokens:10}]) {
    const active = e.computeDigest(rows);
    const split = e.computePaneDigest("B",rows);
    Object.assign(usage, patch);
    assert.notEqual(e.computeDigest(rows),active);
    assert.notEqual(e.computePaneDigest("B",rows),split);
  }
});
