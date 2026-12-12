// node --test tests/test_ui_flow.mjs — no live services, credentials, or project checkouts.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import vm from "node:vm";

const ui = new URL("../ui-src/", import.meta.url);
const { transformSync } = createRequire(new URL("package.json", ui))("esbuild");
const read = file => readFileSync(new URL(file, ui), "utf8");
const source = read("app.ts");
function part(start, end, text = source) {
  const from = text.indexOf(start), to = text.indexOf(end, from + 1);
  assert.ok(from >= 0 && to > from, start);
  return text.slice(from, to);
}
const run = (text, env) => vm.runInNewContext(transformSync(text, {loader: "ts", target: "es2022"}).code, env);
const noop = () => {};

function composerFixture(native = true) {
  const frames = [], events = {}, classes = new Set();
  const counts = { reads: 0, routes: 0, sends: 0 };
  const input = {
    value: "", style: {}, placeholder: "", height: 94,
    addEventListener: (name, cb) => { events[name] = cb; },
    get scrollHeight() { counts.reads++; return this.height; }
  };
  const chip = {
    dataset: {}, getAttribute: key => chip[key] ?? null,
    classList: { toggle: (name, on) => on ? classes.add(name) : classes.delete(name) }
  };
  const env = {
    els: { promptInput: input, routeSummaryBtn: chip, sendBtnLabel: {} },
    window: { requestAnimationFrame: cb => frames.push(cb) }, CSS: { supports: () => native },
    handleSend: () => counts.sends++, mode: "collab", collabTarget: "codex",
    getEffectiveTarget: () => "codex", activeTurnId: "active", codexEngine: "app_server",
    agEngine: "cli", claudeEngine: "cli", agExecutor: "auto", agOrchestrateMode: "confirm_before_dispatch",
    effectiveAgModelLabel: () => { counts.routes++; return "AG"; },
    effectiveClaudeModelLabel: () => "Claude", effectiveCodexModelLabel: () => "CX",
    getEffectiveSplitCount: () => 1, getActiveRoomName: () => "Room", handoffHint: () => "",
    swarmUi: { getLiveMemberNames: () => ["impl-1"] },
    roomCwd: "", agHealth: {}, claudeHealth: {}, claudeModel: "", claudeEffort: "",
    codexModel: "CX", codexEffort: "", configDefaults: {}, threadPermissions: {}
  };
  run([
    part("function syncLabel(", "function setBadge("),
    part("const AG_MENTION_PREFIX_RE", "function isPersonaSender("),
    part("function updateComposerSendLabel(", "function updateProgressStrip("),
    part("const nativeComposerSizing", "const MAX_COMPOSER_IMAGES"),
    part('els.promptInput.addEventListener("compositionstart"', "els.interruptBtn.onclick")
  ].join("\n"), env);
  const type = value => { input.value = value; events.input({}); };
  return { input, chip, classes, events, type, env, counts, frames };
}

test("ordinary keystrokes do not measure layout, touch timers or rebuild the current route", () => {
  const { chip, classes, counts, frames, type, env } = composerFixture();
  type("   @Codex：");
  for (let i = 1; i <= 100; i++) type("  @codex：" + "字".repeat(i));
  assert.deepEqual(counts, { reads: 0, routes: 1, sends: 0 });
  assert.equal(frames.length, 0);
  assert.ok(classes.has("override-codex"));
  type("@impl-1 继续");
  assert.match(chip.textContent, /蜂群.*@impl-1/);
  type("@#audit 进度");
  assert.match(chip.textContent, /蜂群.*@#audit/);
  type("@codex-2 invalid");
  assert.equal(classes.size, 0);
  env.mode = "bridge";
  type("@codex 继续");
  assert.equal(env.els.sendBtnLabel.textContent, "插话");
  type("@ag ");
  assert.equal(env.els.sendBtnLabel.textContent, "发送");
  type("");
  assert.equal(env.els.sendBtnLabel.textContent, "插话");
  assert.match(read("styles.css"), /\.composer-input\s*\{[^}]*field-sizing:\s*content/);
});

test("IME composition cannot reroute a draft or send it before confirmation", () => {
  const { counts, type, events, chip, env } = composerFixture();
  const key = { key: "Enter", ctrlKey: true, preventDefault: noop };
  type("@Claude 开始");
  events.compositionstart();
  type("@dot nihao");
  events.keydown(key);
  env.updateRouteChip(); // background poll while the IME owns the candidate
  assert.match(chip.textContent, /@Claude/);
  type("@dot 你好");
  events.compositionend();
  assert.match(chip.textContent, /@Dot/);
  events.keydown({ ...key, keyCode: 229 });
  events.keydown({ ...key, isComposing: true });
  assert.equal(counts.sends, 0);
  events.keydown(key);
  assert.equal(counts.sends, 1);
});

test("legacy textarea sizing coalesces input and reads only the latest draft on the next frame", () => {
  const { frames, input, type, counts } = composerFixture(false);
  for (let i=0; i<60; i++) type("换行\n".repeat(i));
  assert.equal(counts.reads, 0);
  assert.equal(frames.length, 1);
  input.height = 200;
  frames.shift()();
  assert.equal(input.style.height, "130px");
  type("");
  input.height = 0;
  frames.shift()();
  assert.equal(input.style.height, "32px");
  assert.equal(counts.reads, 2);
});

test("repeated room polls preserve model option nodes and still apply custom options and label changes", () => {
  const env = { Option: class { constructor(label, id) { this.textContent = label; this.value = id; } } };
  run(part("function syncSelectChoices(", "function populateAgModelSelect("), env);
  const select = { options: [], value: "", replaceChildren(...opts) { this.options = opts; } };
  const choices = [{id:"", label:"默认"}, {id:"m1",label:"模型"}];
  env.syncSelectChoices(select, choices, "m1");
  const original = select.options;
  env.syncSelectChoices(select, structuredClone(choices), "");
  assert.equal(select.value, "");
  assert.equal(select.options, original);
  env.syncSelectChoices(select, choices, "m2", "新增模型");
  assert.equal(select.options.at(-1).textContent, "新增模型");
  assert.equal(choices.length, 2);
  choices[1].label = "已改名";
  env.syncSelectChoices(select, choices, "m2", "新增模型");
  assert.equal(select.options[1].textContent, "已改名");
});

test("delivery never substitutes for independent review in progress, narrator or replay", () => {
  const env = { hasMemberWarning: () => false };
  const helpers = part("export function record(", "export function swarmWorking(", read("swarm-view-data.ts")).replaceAll("export ", "");
  run(helpers + "\n" + part("function progressAt(", "function drawHive(", read("swarm-graph.ts")), env);
  const member = {name:"impl",role:"worker",state:"waiting",reviewer:"qa",reviewStatus:"in_review"};
  const posts = [{author:"impl",seq:4,isDone:true}];
  const people = [member,{name:"qa",role:"verifier",state:"waiting"}];
  const narrator = {workstreams:[{id:"x",owners:["@impl"],state:"done"}]};
  for (const view of [{},narrator]) {
    const status = () => env.threadsFrom(view,people,posts).flatMap(t=>t.work);
    member.reviewStatus="in_review";
    assert.equal(status().length,1);
    assert.equal(status()[0].state,"review");
    assert.equal(status()[0].done,0);
    member.reviewStatus="changes_requested";
    assert.equal(status()[0].state,"blocked");
    member.reviewStatus="approved";
    member.reviewSeq=9;
    assert.equal(status()[0].done,1);
    assert.equal(env.progressAt(status()[0],posts,false,8),0);
    assert.equal(env.progressAt(status()[0],posts,false,9),1);
  }
});
const turn = () => new Promise(resolve => setImmediate(resolve));

test("clear and delete confirmation cannot carry across rooms, settings dismissal or ABA", async () => {
  const timers = [], requests = [];
  const control = () => ({dataset:{}});
  const env = {
    window: {setTimeout: fn => timers.push(fn)},
    collabRoomId: "B", roomSelectionGeneration: 7,
    els: {deleteRoomBtn: control(), clearRoomMsgsBtn: control()},
    callTool: (_name, args) => new Promise(resolve => requests.push({ ...args, resolve })),
    paneCaches: new Map(), roomDrafts: new Map(), splitRoomIds: [], setSplitRoomIds: noop,
    collabItems: [{text:"active"}], showTransientHint: noop,
  };
  run([
    part("const roomConfirmations", "let cwdSavedTimer"),
    part("function cancelRoomConfirmations", "async function saveRoomSettings"),
    part("els.clearRoomMsgsBtn.onclick", "async function syncCodexPermissions")
  ].join("\n"), env);
  for (const [btn, action] of [[env.els.deleteRoomBtn,"delete_room"],[env.els.clearRoomMsgsBtn,"clear_room_messages"]]) {
    env.collabRoomId = "B";
    await btn.onclick();
    env.collabRoomId = "C";
    env.roomSelectionGeneration++;
    await btn.onclick();
    assert.equal(requests.length, 0);
    env.roomSelectionGeneration += 2;
    await btn.onclick();
    assert.equal(requests.length, 0);
    env.cancelRoomConfirmations();
    await btn.onclick();
    timers.shift()();  // Obsolete timeout must not cancel the latest confirmation.
    const sent = btn.onclick();
    const req = requests.shift();
    assert.equal(req.roomId, "C");
    assert.equal(req.action, action);
    env.collabRoomId = "D";
    env.roomSelectionGeneration++;
    req.resolve({ok:true, deletedRoomId:"C"});
    await sent;
    assert.equal(env.collabItems[0].text, "active");
  }
});

test("worktree prompt distinguishes cancellation from a deliberately empty label", async () => {
  const requests = [], switches = [];
  let label = null;
  const env = {
    wtBtn: {}, collabRoomId:"R", roomSelectionGeneration:5, window:{prompt:()=>label},
    callTool: async (_,args) => {requests.push(args); return {ok:true, room:{id:"new"}};},
    toggleTabAddPopover:noop, showTransientHint:noop, switchRoom:async id=>switches.push(id),
  };
  run(part("function isCurrentRoom", "async function saveRoomSettings") + part("wtBtn.onclick =", "els.tabAddPopover.appendChild(wtBtn)"), env);
  await env.wtBtn.onclick();
  assert.equal(requests.length,0);
  label = "";
  await env.wtBtn.onclick();
  assert.equal(requests[0].roomName,"");
  assert.deepEqual(switches,["new"]);
});

test("rewind isolates room and hides superseded IDE, CLI, live and pending items while preserving retained hub items", () => {
  const env = {optimisticUsersByRoom:new Map()};
  run([part("const rewoundRooms", "let cwdSavedTimer"), part("function noteRewind", "function applyCollabRoomState"),
    part("function buildMergedCollabItems", "function isVisibleInClaudeSolo")].join("\n"), env);
  const now = Date.now();
  const prior = key => ({key, tsMs: now - 1});
  const old = prior("external");
  const hub = {...prior("retained"),sender:"codex",taskId:old.key};
  const fresh = {key:"fresh",tsMs:now+1};
  const feed = id => env.buildMergedCollabItems([old],new Map([[old.key,0]]),[hub],[prior("codex")],[prior("ag")],
    [prior("ide"),fresh],[prior("claude")],id,[],[prior("gemini")]);
  env.optimisticUsersByRoom.set("A",[prior("pending")]);
  assert.equal(env.noteRewind("A",{rewindAtMs:now}),true);
  assert.equal(env.noteRewind("A",{rewindAtMs:now-2}),false);
  assert.deepEqual(Array.from(feed("A"),x=>x.key), ["retained","fresh"]);
  assert.equal(env.optimisticUsersByRoom.has("A"),false);
  assert.ok(feed("B").some(x=>x.key==="ide"));
});

test("commit policy stays per room, applies only after confirmation and never submits existing work", async () => {
  const field = () => {
    const buttons = ["manual","auto","auto_review"].map(commitPolicy=>({
      dataset:{commitPolicy},classList:{toggle:noop},getAttribute(k){return this[k]},setAttribute(k,v){this[k]=v}
    }));
    const hint = {};
    return {buttons,hint,querySelectorAll:()=>buttons,querySelector:()=>hint,removeAttribute:noop,cloneNode:field};
  };
  const settings=field(), writes=[];
  const env = {els:{workerCommitField:settings},collabRoomId:"A",roomSelectionGeneration:3,
    confirmedSettings:{id:"A",commitPolicy:"manual"},window:{confirm:()=>false},getActiveRoomName:()=>"A",
    syncLabel:(node,t)=>node.text=t,isCurrentRoom:(rid,gen)=>rid===env.collabRoomId&&gen===env.roomSelectionGeneration,
    showTransientHint:noop,saveRoomSettings:async (patch,quiet,rid,gen)=>{
      writes.push([patch.commitPolicy,rid,gen]);
      if(env.fail)return false;
      Object.assign(env.confirmedSettings,patch);
      return true;
    }};
  run(part("const commitPolicyNames =", "els.agPermReadonlyBtn.onclick"),env);
  const dialog=env.createDialogCommitField();
  const active = f=>f.buttons.find(b=>b["aria-pressed"]==="true")?.dataset.commitPolicy;
  await env.selectCommitPolicy("auto_review");
  assert.deepEqual(writes,[]);
  env.window.confirm=()=>true;
  await Promise.all([env.selectCommitPolicy("auto_review"),env.selectCommitPolicy("auto")]);
  assert.deepEqual(writes,[["auto_review","A",3]]);
  assert.equal(active(dialog),"auto_review");
  assert.equal(active(settings),"auto_review");
  assert.match(dialog.hint.text,/消耗模型用量/);
  env.fail=true;
  await env.selectCommitPolicy("manual");
  assert.equal(active(dialog),"auto_review");
  env.collabRoomId="B";
  env.syncCommitPolicy();
  assert.ok(settings.buttons.every(b=>b.disabled));
  env.confirmedSettings={id:"B",commitPolicy:"manual"};
  env.syncCommitPolicy();
  assert.equal(active(settings),"manual");
});

test("UI intent is restricted to protected panel actions", async () => {
  const requests = [];
  const env = {
    STANDALONE_CFG: {}, window:{ __HUB_UI_INTENT__:"fixture" },
    fetch: async (_, {body}) => {requests.push(JSON.parse(body).arguments);return {ok:true, json:async()=>({ok:true,result:{}})};},
  };
  run(part("async function callTool(", "function showTransientHint"), env);
  for (const action of ["approve","reject","native_swarm"]) await env.callTool("hub_swarm",{action});
  await env.callTool("hub_swarm",{action:"merge",mergeMode:"merge"});
  for (const action of ["git_publish","workspace_editor","terminal"]) await env.callTool("collab_set_pipeline",{action});
  await env.callTool("collab_set_pipeline",{dispatchPolicy:"critical",roomId:"A"});
  await env.callTool("collab_set_pipeline",{commitPolicy:"auto_review",roomId:"A"});
  assert.ok(requests.every(a=>a.uiIntent==="fixture"));
  await env.callTool("collab_set_pipeline",{swarmMaxWorkers:32,roomId:"A"});
  assert.equal("uiIntent" in requests.at(-1),false);
  await env.callTool("hub_swarm",{action:"review"});
  assert.equal("uiIntent" in requests.at(-1),false);
  for (const action of ["merge_preview","request_merge","merge"]) {
    await env.callTool("hub_swarm",{action,mergeMode:"diff"});
    assert.equal("uiIntent" in requests.at(-1),false);
  }
});

function fixture() {
  const ids = new Map(), requests = [], hints = [], delivered = [];
  const field = () => ({
    value:"", options:[{}], children:[], textContent:"",
    classList:{add:noop,remove:noop,toggle:noop}, focus:noop,
    showModal(){this.open=true},close(){this.open=false},reset:noop,
    append(...items){this.children.push(...items)},replaceChildren(...items){this.children=items},
    contains(item){return this.children.some(el=>el===item||el.contains(item))},
  });
  const get = key => { if (!ids.has(key)) ids.set(key,field()); return ids.get(key); };
  const env = {
    window:{confirm:()=>assert.fail("no duplicate dispatch prompt")}, document:{getElementById:get,createElement:field},
    Option:class{}, button:t=>Object.assign(field(),{textContent:t}), el:(_tag,_cls,t)=>Object.assign(field(),{textContent:t||""})
  };
  const api = run([read("swarm-capacity.ts"),read("swarm-flow.ts")].join("\n")
    .replace(/^import .*$/gm,"").replaceAll("export ","") + "\n({SwarmFlow,swarmAssignments,swarmCapacity})", env);
  const context = {name:"A",cwd:"mock",commander:"Claude",confirm:true,policyLabel:"派单前确认"};
  const flow = new api.SwarmFlow({
    getRoomId:()=>"A",getSeatLimit:()=>32,getRoomContext:()=>context,
    openPolicySettings:()=>hints.push("policy"),
    callTool:(name,args)=>new Promise(resolve=>requests.push({rpc:name,...args,resolve})),
    showHint:text=>hints.push(text),refreshRoom:async()=>{},deliverNative:async(_,room)=>delivered.push(room),
  });
  const bp = {kickoffMode:"meeting_then_spawn",planner:{enabled:true},implementer:{count:20,workspace:"share"},verifier:{enabled:true}};
  const state = {roomId:"A",members:[],blueprint:{effective:bp}};
  flow.sync(state);
  return {get, requests, hints, delivered, flow, state, bp, context,...api};
}

test("approval dialog separates a retained manual card from new automatic dispatches", () => {
  const {get, flow, state, requests, hints, context} = fixture();
  state.pendingApprovals = [{id:"prior", action:"kickoff", goal:"pending", n:1}];
  flow.sync(state);
  get("swarmApprovalBtn").onclick();
  const title = () => get("swarmFlowApprovals").children[0].children[0].textContent;
  assert.match(title(), /分工后再次审批/);
  Object.assign(context,{confirm:false,policyLabel:"自动批准"});
  flow.sync(state);
  assert.match(get("swarmFlowPolicyText").textContent,/切换前.*手动/);
  assert.match(title(), /分工后自动派发/);
  get("swarmFlowPolicyBtn").onclick();
  assert.equal(get("swarmFlowDialog").open,false);
  assert.deepEqual(hints,["policy"]);
  assert.equal(requests.length,0);
});

test("20 authors prefer five reviewers and can reuse fewer when seats are tight", () => {
  const {swarmCapacity,bp,swarmAssignments} = fixture();
  const planning = swarmCapacity([],32,bp);
  assert.equal(planning.reviewers,5);
  assert.equal(planning.required,26);
  const tight = swarmCapacity([],22,bp);
  assert.equal(tight.reviewers,1);
  assert.equal(tight.required,22);
  assert.equal(swarmAssignments("stale",20,"meeting").length,0);
  assert.throws(()=>swarmAssignments("a\nA",2,"direct"), /重复/);
  assert.throws(()=>swarmAssignments("a",2,"direct"), /2/);
  assert.equal(swarmAssignments("",20,"direct").length,0);
});

test("automatic group dispatch shows the cost inline and sends once without a second prompt", () => {
  const {get, context, requests} = fixture();
  Object.assign(context,{confirm:false,policyLabel:"自动批准"});
  get("swarmKickoffBtn").onclick();
  get("swarmFlowMode").value="direct";
  get("swarmFlowCount").value="2";
  get("swarmFlowMode").onchange();
  get("swarmFlowGoal").value="demo";
  assert.match(get("swarmFlowPlan").textContent,/消耗模型用量/);
  assert.match(get("swarmFlowSubmit").textContent,/2 人/);
  get("swarmFlowForm").onsubmit({preventDefault:noop});
  assert.equal(requests.length,1);
  assert.equal(requests[0].action,"kickoff");
});

test("dispatch sends structured work once, carries acceptance criteria and never uses chat routing", async () => {
  const {get,requests,hints} = fixture();
  get("swarmKickoffBtn").onclick();
  get("swarmFlowMode").value="direct";
  get("swarmFlowCount").value="2";
  get("swarmFlowMode").onchange();
  get("swarmFlowTasks").value="one\ntwo";
  get("swarmFlowGoal").value="scope";
  get("swarmFlowCriteria").value="tests";
  for(let i=0;i<2;i++) get("swarmFlowForm").onsubmit({preventDefault:noop});
  assert.equal(requests.length,1);
  assert.equal(requests[0].rpc,"hub_swarm");
  assert.equal(requests[0].roomId,"A");
  assert.equal(requests[0].action,"kickoff");
  assert.equal(requests[0].forceDirect,true);
  assert.deepEqual([...requests[0].tasks],["one","two"]);
  assert.equal(requests[0].acceptanceCriteria,"tests");
  requests[0].resolve({ok:true,phase:"awaiting_approval",queued:true});
  await turn();
  assert.match(hints[0],/等待确认/);
});

test("a pre-upgrade merge adds a single verified display receipt without changing the message cursor",()=>{
  const env={normalizeTsMs:t=>t};
  run(part("function upsertItemInStore(", "function upsertBridgeItem(")+part("function displayPriorMerge(", "function applyCollabRoomState("),env);
  const priorMerge={roomId:"A",phase:"merged",targetBranch:"slice/test",targetHead:"f".repeat(40),
    mergedCommits:6,names:["one","two","three"],tsMs:123456};
  const items=[{seq:99,text:"等待审批，尚未合入。"}],idx=new Map();
  const show=(roomId,fields={})=>env.displayPriorMerge({roomId,priorMerge:{...priorMerge,...fields}},roomId,items,idx);
  show("B"); show("A",{phase:"stopped"}); show("A",{targetHead:""});
  assert.equal(items.length,1);
  show("A");show("A");
  assert.equal(items.length,2);
  assert.equal(items[0].text,"等待审批，尚未合入。");
  assert.equal(items[1].seq,undefined);
  assert.equal(items[1].kind,"relay_notice");
  assert.match(items[1].title,/3 席 · 6 笔提交/);
  assert.match(items[1].text,/slice\/test · ffffffff/);
  assert.equal(items[1].tsMs,123456);
  idx.clear();
  show("A");
  assert.equal(items.length,2);
});

test("merge approvals show the exact ordered heads and submit only one opaque confirmation",async()=>{
  const {flow,get,state,requests,hints}=fixture();
  const entries=["two","one","three"].map((name,i)=>({name,branch:"swarm/"+name,headSha:String(i+1).repeat(40),
    reviewer:"qa",reviewSeq:442,reviewTicket:439+i,unmergedCount:2,diffStat:name+".txt"}));
  flow.sync({...state,pendingApprovals:[{id:"m",action:"merge",targetBranch:"slice/test",targetHead:"a".repeat(40),entries}]});
  get("swarmApprovalBtn").onclick();
  const card=get("swarmFlowApprovals").children[0];
  const all=e=>[e.textContent,...e.children.flatMap(all)];
  assert.match(all(card).join(" "),/3 席 · 6 个提交.*slice\/test.*@two · 111111111111.*回执 #442.*@one .*@three .*不推送/s);
  const yes=card.children.at(-1).children[1];
  assert.equal(yes.textContent,"确认本地合入");
  yes.onclick(); yes.onclick();
  assert.equal(requests.length,1);
  assert.deepEqual(Object.keys(requests[0]).sort(),["action","approvalId","resolve","roomId","rpc"]);
  flow.sync({...state,pendingApprovals:[],members:[{name:"two",reviewStatus:"merged",reviewHead:entries[0].headSha}]});
  assert.equal(get("swarmApprovalBtn").textContent,"合入中 1/3");
  assert.match(get("swarmFlowMessage").textContent,/已合入 1\/3/);
  assert.equal(get("swarmFlowApprovals").children[0].children.at(-1).children[1].disabled,true);
  requests[0].resolve({ok:true,phase:"merged",mergedCommits:6,targetBranch:"slice/test",targetHead:"b".repeat(40)});
  await turn();
  assert.match(hints[0],/本地合入 6 个提交.*slice\/test.*未推送/);
});

test("approval failure is visible, rejection is once-only and stale native responses cannot reach another room", async () => {
  const {get,flow,state,requests,delivered} = fixture();
  flow.sync({...state,swarmEnabled:false,pendingApprovals:[{id:"p",action:"add",name:"x",tasks:["one"]}]});
  get("swarmApprovalBtn").onclick();
  const button = i => get("swarmFlowApprovals").children[0].children.at(-1).children[i];
  button(1).onclick();
  requests[0].resolve({ok:false,error:"expired"});
  await turn();
  assert.match(get("swarmFlowMessage").textContent,/expired/);
  const reject=button(0);
  reject.onclick();
  reject.onclick();
  assert.equal(requests.length,2);
  assert.equal(requests[1].action,"reject");
  assert.equal(requests[1].approvalId,"p");
  requests[1].resolve({ok:true,phase:"rejected"});
  await turn();
  get("swarmKickoffBtn").onclick();
  get("swarmFlowMode").value="native";
  get("swarmFlowGoal").value="native";
  get("swarmFlowForm").onsubmit({preventDefault:noop});
  assert.equal(requests[2].action,"native_swarm");
  flow.reset();
  flow.sync(state);
  requests[2].resolve({ok:true,terminalCommand:"mock"});
  await turn();
  assert.deepEqual(delivered,[]);
});

test("a busy timer and a burst of standalone pushes need only one trailing room read", async () => {
  const pending = [];
  let requests = 0, inflight = 0, peak = 0;
  const env = {
    mode:"collab", pollingBusy:false, missedPush:false, activeRoomRead:0,
    viewGeneration:1, document:{hidden:false}, syncExternalThreadUpdatesIfNeeded:noop,
    pollCollabOnce: async () => {
      requests++; peak = Math.max(peak, ++inflight);
      await new Promise(resolve => pending.push(resolve));
      inflight--;
    }
  };
  run(part("async function pollOnce(", "function schedulePolling"),env);
  const first = env.pollOnce();
  for (let i = 0; i < 20; i++) await env.pollOnce(true);
  assert.equal(requests,1);
  pending.shift()();
  await first;
  assert.equal(requests,2);
  pending.shift()();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(peak,1);
  assert.equal(env.pollingBusy,false);
  env.activeRoomRead = 5;
  await env.pollOnce();
  assert.equal(requests,2);
});

test("session revisions cannot be reused across rooms and a live update keeps the approval state", () => {
  const src = read("swarm-ui.ts"), env = {};
  run("class TestUI {" + part("public revisions(", "public getSyncedBoardSeq", src) +
    "} globalThis.testUI = new TestUI()", env);
  const ui = env.testUI;
  ui.host = {getRoomId:()=>"A"};
  let paints = 0;
  ui.activeTab = "roster";
  ui.renderActive = () => paints++;
  ui.state = {roomId:"A",revision:"a",liveRevision:"a1",pendingApprovals:[1],liveItems:[]};
  assert.equal(ui.revisions("B").swarmRevision,undefined);
  assert.equal(ui.revisions("A").swarmRevision,"a");
  const stream = {roomId:"A",revision:"a",liveRevision:"a2",liveItems:[{text:"update"}]};
  ui.applyStream({...stream,roomId:"B"});
  ui.applyStream({...stream,revision:"stale"});
  assert.equal(ui.state.liveRevision,"a1");
  ui.applyStream(stream);
  assert.equal(ui.state.liveRevision,"a2");
  assert.equal(paints,0);
  assert.deepEqual(ui.state.pendingApprovals,[1]);
  ui.focusedMember="worker";
  ui.applyStream({...stream,liveRevision:"a3"});
  assert.equal(paints,1);
});

test("scrolling an already visible transcript does not rewrite the jump button every frame", () => {
  let listener, writes=0;
  const button={ classList:{toggle:()=>writes++}, textContent:"↓ 回到底部" };
  const env = {els:{appShell:{dataset:{}},scrollBottomBtn:button,
    feed:{scrollHeight:9000,scrollTop:8100,clientHeight:900,addEventListener:(_,fn)=>listener=fn}},
    shellLayout:"landscape", autoScroll:true, hasUnreadBelow:false, getEffectiveSplitCount:()=>1 };
  run(part("function syncLabel(", "function syncTooltip(") +
    part("function updateScrollButtonUI()", "\n}") + "\n}\n" +
    part("let scrollBottomLockUntil", "els.scrollBottomBtn.onclick"), env);
  for(let i=0;i<500;i++){ env.els.feed.scrollTop--; listener(); }
  assert.equal(env.autoScroll,false);
  assert.equal(writes,2);
  env.els.feed.scrollTop=8100;
  listener();
  assert.equal(env.autoScroll,true);
  assert.equal(writes,4);
});

test("appending a reply preserves the measured row under the reader, including a very tall reply", () => {
  const classify = part("let recent = 0;","feedDomSlotCache.set(containerEl");
  const make = () => {
    const flags = new Set(["wx-row"]);
    return { parentNode:null, classList:{contains:x=>flags.has(x), add:x=>flags.add(x)} };
  };
  const rows = Array.from({length:100},make);
  run(classify, {desiredNodes:rows});
  assert.ok(rows[0].classList.contains("wx-history-row"));
  const reading = rows[rows.length-10];
  assert.equal(reading.classList.contains("wx-history-row"),false);
  for(const row of rows) row.parentNode={};
  rows.push(...Array.from({length:15},make));
  run(classify, {desiredNodes:rows});
  assert.equal(reading.classList.contains("wx-history-row"),false);
});
