import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import vm from "node:vm";

const ui = new URL("../ui-src/", import.meta.url);
const { transformSync } = createRequire(new URL("package.json", ui))("esbuild");
const src = readFileSync(new URL("swarm-ui.ts", ui), "utf8");
function slice(start, end) {
  const from = src.indexOf(start), to = src.indexOf(end, from + 1);
  assert.ok(from >= 0 && to > from);
  return src.slice(from, to);
}
function fixture() {
  const calls = [], hints = [], dialogs = [];
  function el(tag, cls, text) {
    return { tag, cls, text, textContent:text, children: [], dataset: {}, classList: {toggle(){}},
      replaceChildren(...items){this.children=items;},click(){if(!this.disabled) return this.onclick?.();},
      append(...items) { this.children.push(...items); },
      setAttribute() {}, focus() {}, remove() {}, querySelector(s){return walk(this).find(c=>c.cls===s.slice(1));},
      showModal() {this.open = true;}, close() {this.open = false; setImmediate(() => this.onclose?.());} };
  }
  const env = { el, reviewLabels:{approved:"验收通过",changes_requested:"需修改",blocked:"验收受阻"},
    button: text => el("button", "", text), document: {body:{append: d => dialogs.push(d)}},
    swarmResultLabel: (_, label) => label, swarmWorking: items => items.filter(m => m.state === "working"),
    workTotals: () => ({}), hasMemberWarning: m => !!m.lastError };
  const methods = slice("  private async runMemberAction(", "  private buildMemberDetail(")
    + slice("  private renderLiveStrip()", "    const metrics = [") + "}";
  vm.runInNewContext(transformSync("class Panel {" + methods + "} globalThis.panel = new Panel();",
    {loader:"ts",target:"es2022"}).code, env);
  const result = {ok:true, branch:"swarm/one", headSha:"a".repeat(40), files:["M  file.txt"], previewId:"p"};
  const m = {role:"worker", state:"waiting", name:"impl-1", roomId:"A", workspaceBranch:result.branch, reviewStatus:"pending",
    reviewer:"qa",worktreeStatus:{dirtyCount:1,dirtyFiles:["M  file.txt"],headSha:result.headSha}};
  const panel = Object.assign(env.panel, {roomGeneration:1, memberActionsInFlight:new Set(), memberDiffs:new Map(),
    members:new Map([[m.name, m]]), state:{swarmEnabled:true}, threads:[], boardHead:()=>100,
    liveStrip:el(), liveWorkers:el(), subbar:el(), liveStatus:el(), liveTitle:el(), workspaceStatus:el(),
    host:{getRoomId:()=>"A", createDialogCommitField:()=>el("div","sw-commit-policy","提交设置"),
      releaseDialogCommitField:()=>{}, showHint:text=>hints.push(text), refreshRoom:async()=>{},
      callTool:async(tool, args)=>{ calls.push({tool,...args});
        if(args.action==="review")return {ok:true,receipts:args.targets.map((t,i)=>({...t,reviewHead:t.headSha,reviewTicket:i+10}))};
        return args.action==="commit_preview" ? result : {ok:true, commitSha:"b".repeat(40)}; }}});
  return {panel,m,result,calls,hints,dialogs};
}

const tick = () => new Promise(resolve=>setImmediate(resolve));
const walk = item => [item, ...item.children.flatMap(walk)];
const find = (root,s) => walk(root).find(c=>c.textContent===s);
test("inline preview and confirmation submit exactly once without closing or reordering", async () => {
  const {panel,m,calls,dialogs} = fixture();
  panel.openCommitQueue([m],m.name);
  const [dialog]=dialogs;
  assert.ok(find(dialog,"提交设置"));
  assert.ok(find(dialog,"核对中…"));
  await tick();
  assert.deepEqual(calls,[{tool:"hub_swarm",roomId:"A",name:"impl-1",action:"commit_preview"}]);
  assert.ok(find(dialog,"M  file.txt"));
  walk(dialog).find(c=>c.tag==="input").value="  test scoped commit  ";
  const submit=find(dialog,"仅提交 1 个文件");
  submit.click();
  submit.click();
  assert.ok(find(dialog,"提交中…"));
  await tick();
  assert.equal(calls.length,2);
  assert.deepEqual(calls[1],{tool:"hub_swarm",roomId:"A",name:"impl-1",action:"commit_worker",previewId:"p",commitMessage:"test scoped commit"});
  assert.ok(dialog.open && dialogs.length===1);
  assert.ok(find(dialog,"送独立验收 · 1 席"));
  assert.ok(walk(dialog).some(c=>c.textContent?.includes("bbbbbbbbbbbb")));
});

test("late previews never reopen a dialog, stale branches reject and cancel stays in list", async () => {
  const {panel,m,calls,dialogs,result} = fixture();
  panel.openCommitQueue([m],m.name);
  panel.roomGeneration++;
  panel.closeCommitDialog();
  result.branch="swarm/other";
  panel.openCommitQueue([m],m.name);
  await tick();
  assert.equal(panel.commitDialog,dialogs[1]);
  assert.ok(find(dialogs[1],"重新核对"));
  result.branch=m.workspaceBranch;
  await find(dialogs[1],"重新核对").click();
  const save = find(dialogs[1],"仅提交 1 个文件");
  find(dialogs[1],"取消").click();
  save.click();
  assert.ok(find(dialogs[1],"核对提交"));
  assert.ok(calls.every(c=>c.action==="commit_preview"));
});

test("combined confirmation only reviews the new commit and surfaces its independent receipt",async()=>{
  const {panel,m,calls,dialogs}=fixture();
  panel.openCommitQueue([m],m.name);
  await tick();
  find(dialogs[0],"提交并送验").click();
  await tick();
  assert.deepEqual(calls.map(c=>c.action),["commit_preview","commit_worker","review"]);
  assert.equal(calls[2].targets[0].headSha,"b".repeat(40));
  assert.equal(calls[2].targets[0].reviewer,"qa");
  assert.ok(find(dialogs[0],"@impl-1 · 验收中 · #10"));
  panel.members.set(m.name,{...m,reviewTicket:10,reviewSeq:20,reviewStatus:"approved",reviewNote:"verified"});
  panel.syncCommitDialog();
  assert.ok(find(dialogs[0],"@impl-1 · 验收通过 · 回执 #20"));
});

test("overlapping commit and review clicks do not discard a second seat or hide a failed receipt",async()=>{
  const {panel,m,calls,dialogs}=fixture();
  panel.members.set("two",{...m,name:"two"});
  const rpc=panel.host.callTool;
  let release;
  const slow=new Promise(resolve=>{release=resolve;});
  panel.host.callTool=async(tool,args)=>{
    const r=await rpc(tool,args);
    if(args.action==="review" && args.targets[0].name===m.name) await slow;
    else if(args.action==="review") throw new Error("reviewer offline");
    return r;
  };
  panel.openCommitQueue([...panel.members.values()]);
  const rows=walk(dialogs[0]).filter(c=>c.tag==="section");
  for(const row of rows) await find(row,"核对提交").click();
  for(const row of rows) find(row,"提交并送验").click();
  await tick();
  assert.deepEqual(calls.filter(c=>c.action==="review").map(c=>c.targets[0].name),[m.name,"two"]);
  release(); await tick();
  assert.ok(find(rows[0],"@impl-1 · 验收中 · #10"));
  assert.ok(find(dialogs[0],"送独立验收 · 1 席"));
  assert.match(rows[1].querySelector(".sw-commit-progress").textContent,/reviewer offline/);
  panel.members.set(m.name,{...m,reviewTicket:10,reviewSeq:20,reviewHead:"b".repeat(40),reviewStatus:"changes_requested"});
  panel.syncCommitDialog();
  assert.ok(find(rows[0],"@impl-1 · 需修改 · 回执 #20"));
});

test("one click submits three eligible heads to the bound reviewer with no duplicate", async()=>{
  const {panel,m,calls,dialogs}=fixture();
  m.worktreeStatus={dirtyCount:0,unmergedCount:1,headSha:"a".repeat(40)};
  for(const name of ["two","three"])panel.members.set(name,{...m,name});
  panel.renderLiveStrip();
  panel.liveStatus.click();
  const review=find(dialogs[0],"送独立验收 · 3 席");
  review.click();review.click();
  await tick();
  assert.equal(calls.length,1);
  assert.equal(calls[0].targets.length,3);
  assert.ok(find(dialogs[0],"@three · 验收中 · #12"));
});

test("live status distinguishes outstanding files, unmerged commits and independent review", () => {
  const {panel,m} = fixture();
  const status = () => {panel.renderLiveStrip();return panel.liveStatus.textContent;};
  m.worktreeStatus = {dirtyCount:4,unmergedCount:0};
  assert.equal(status(),"1 席待提交 · 4 个文件");
  m.worktreeStatus = {dirtyCount:0,unmergedCount:1};
  assert.equal(status(),"1 席待交验");
  m.reviewStatus = "approved";
  assert.equal(status(),"待命");
  m.reviewStatus = "blocked";
  m.lastError = "[handoff] blocked";
  assert.equal(status(),"交接待处理");
  m.state = "working";
  assert.equal(status(),"运行中");
});

test("a rework handoff stays visible beside active workers and opening it never stages files", async () => {
  const {panel,m,calls,dialogs} = fixture();
  m.reviewStatus = "blocked";
  m.lastError = "[handoff] original files";
  m.localCommitState = "pending";
  m.worktreeStatus = {dirtyCount:3,dirtyFiles:[" M a.gd"," M b.gd"," M c.gd"],unmergedCount:1,headSha:"a".repeat(40)};
  for (const name of ["impl-2","impl-3"]) panel.members.set(name,{...m,name});
  panel.members.set("busy",{...m,name:"busy",state:"working"});
  panel.renderLiveStrip();
  assert.equal(panel.liveStatus.textContent,"3 席待提交 · 9 个文件");
  assert.equal(panel.workspaceStatus.textContent,panel.liveStatus.textContent);
  panel.liveStatus.onclick();
  assert.equal(calls.length,0);
  const rows = walk(dialogs[0]).filter(c=>c.tag==="section");
  assert.equal(rows.length,3);
  assert.match(rows[0].children[2].children[0].text,/c.gd/);
  dialogs[0].children[0].children[1].onclick();
  assert.equal(calls.length,0);
  panel.liveStatus.onclick();
  find(dialogs[1],"核对提交").click();
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(calls.map(c=>c.action),["commit_preview"]);
  assert.equal(dialogs.length,2);
  assert.ok(dialogs[1].open);
});

test("the pending list rejects replaced seats and never offers a read-only worker", () => {
  const {panel,m,calls,dialogs} = fixture();
  m.worktreeStatus={dirtyCount:3};
  panel.members.set("viewer",{...m,name:"viewer",localCommitAllowed:false});
  panel.renderLiveStrip();
  assert.equal(panel.liveStatus.textContent,"1 席待提交 · 3 个文件");
  panel.liveStatus.onclick();
  panel.members.set(m.name,{...m,createdAtMs:99});
  find(dialogs[0],"核对提交").click();
  assert.equal(calls.length,0);
});
