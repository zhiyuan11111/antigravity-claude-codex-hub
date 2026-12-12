// UI boundary tests with no network or real profiles.
import { test } from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import vm from "node:vm";

const ui = new URL("../ui-src/", import.meta.url);
const { buildSync } = createRequire(new URL("package.json", ui))("esbuild");
function fixture() {
  const calls = [], ids = new Map();
  const control = () => ({
    value:"", options:[{value:"meeting"},{value:"direct"},{value:"native"},{value:"council"}], children:[],
    dataset:{}, classList:{add(){},remove(){},toggle(){}}, setAttribute(){}, focus(){},
    reset(){}, showModal(){this.open=true}, close(){this.open=false;this.onclose?.()}, remove(){},
    append(...items){this.children.push(...items)},replaceChildren(...items){this.children=items}
  });
  const get = id => { if (!ids.has(id)) ids.set(id,control()); return ids.get(id); };
  const exports = {}, body = control();
  const env = {module:{exports}, window:{confirm:()=>true,setInterval:()=>1,clearInterval:()=>{}},
               document:{getElementById:get,createElement:control,body},Option:class{}};
  const source = buildSync({
    stdin:{contents:'export * from "./swarm-flow";export * from "./member-actions"',resolveDir:decodeURIComponent(ui.pathname.replace(/^\/(\w:)/, "$1"))},
    bundle:true,format:"cjs",write:false,target:"es2022"
  }).outputFiles[0].text;
  vm.runInNewContext(source,env);
  const host = {getRoomId:()=>"A", getSeatLimit:()=>32,getRoomContext:()=>({name:"A",cwd:"tmp",commander:"Codex"}),
    callTool:async (_,args)=>{calls.push(args);return {ok:true,messages:[]}}, showHint(){}, refreshRoom:async()=>{}};
  return {get,host,calls,control,body,...env.module.exports};
}

test("council shows progress and strips stale direct tasks", async () => {
  const {SwarmFlow,get,host,calls}=fixture();
  const flow=new SwarmFlow(host);
  flow.sync({roomId:"A",members:[],blueprint:{effective:{planner:{enabled:true},implementer:{count:2},verifier:{enabled:true}}},
    council:{phase:"pending",round:2,received:1,expected:3,panel:["one","two","three"]}});
  assert.match(get("swarmKickoffBtn").textContent,/互评 1\/3/);
  get("swarmKickoffBtn").onclick();
  get("swarmFlowMode").value="council";
  get("swarmFlowMode").onchange();
  assert.equal(get("swarmFlowAssignments").hidden,true);
  get("swarmFlowGoal").value="check";
  get("swarmFlowTasks").value="stale";
  get("swarmFlowForm").onsubmit({preventDefault(){}});
  assert.equal(calls[0].council,true);
  assert.equal(calls[0].forceDirect,false);
  assert.equal(calls[0].tasks.length,0);
});

test("private questions never use board post and old dialog cannot send across rooms", async () => {
  const {host,calls,memberActions,control,body}=fixture();
  const actions=control(), detail=control();
  let current=true;
  memberActions(host,{swarmEnabled:true,council:{workers:["a"]}},{roomId:"A",name:"a",role:"worker",state:"waiting",ownedFiles:["src/x"]},
                actions,detail,()=>current);
  assert.equal(actions.children[1].textContent,"重新指派");
  actions.children[0].onclick();
  const dialog=body.children[0];
  const input=dialog.children[3], send=dialog.children[4].children[1];
  input.value="private";
  await send.onclick();
  assert.equal(calls.find(c=>c.action==="private").text,"private");
  current=false;
  input.value="late";
  await send.onclick();
  assert.equal(calls.filter(c=>c.action==="private").length,1);
  assert.ok(calls.every(c=>["private","private_history"].includes(c.action)));
});
