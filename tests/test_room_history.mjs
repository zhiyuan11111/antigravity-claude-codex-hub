import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import vm from "node:vm";

const ui = new URL("../ui-src/", import.meta.url);
const { transformSync } = createRequire(new URL("package.json", ui))("esbuild");
const code = transformSync(readFileSync(new URL("room-history.ts", ui), "utf8").replace("export ", ""), {loader: "ts", target: "es2022"}).code;

function fixture() {
  const controls = {};
  const get = id => controls[id] ??= {
    value: "", checked: false, open: false, children: [],
    addEventListener() {}, showModal(){this.open=true;}, close(){this.open=false;},
    replaceChildren(...items){this.children=items;}, querySelector:get,
  };
  const env = {
    document: {querySelector:get, createElement:()=>({children:[], append(...items){this.children.push(...items);}})},
    Option: class {constructor(label,id){this.value=id;this.label=label;}},
  };
  vm.runInNewContext(code, env);
  const requests = [];
  env.setupRoomHistory({
    current: () => ({id:"A",name:"A"}), rooms:()=>[{id:"B",name:"B",tabOpen:false}],
    read: (roomId,options)=>new Promise(resolve=>requests.push({
      roomId,options,resolve,reply:seq=>resolve({roomId,records:[{seq,tsMs:1,text:"<img> "+seq}],nextBeforeSeq:seq}),
    })),
  });
  const field = name=>get("#roomHistory"+name);
  field("Channel").value="A";
  field("Open").onclick();
  return {field,requests};
}

const tick = () => new Promise(resolve=>setImmediate(resolve));

test("history keeps closed channels available and rejects late responses after switching or closing", async()=>{
  const {field,requests}=fixture();
  assert.equal(field("Channel").children[1].value,"B");
  field("Channel").value="B";
  field("Channel").onchange();
  requests[1].reply(50);
  requests[0].reply(99);
  await tick();
  assert.equal(field("Results").children[0].children[1].textContent,"<img> 50");
  field("Older").onclick();
  assert.equal(requests[2].roomId,"B");
  assert.equal(requests[2].options.beforeSeq,50);
  field("Close").onclick();
  requests[2].reply(25);
  await tick();
  assert.deepEqual(field("Results").children,[]);
});

test("new arrivals do not shift earlier pages and a new query resets pagination", async()=>{
  const {field,requests}=fixture();
  requests[0].reply(88);
  await tick();
  field("Older").onclick();
  requests[1].reply(40);
  await tick();
  field("Newer").onclick();
  assert.equal(requests[2].options.beforeSeq,89);
  field("Query").value="  查找%  ";
  field("Logs").checked=true;
  field("Logs").onchange();
  assert.equal(requests[3].options.beforeSeq,0);
  assert.equal(requests[3].options.query,"查找%");
  assert.equal(requests[3].options.includeLogs,true);
  requests[3].resolve({roomId:"A",records:[],nextBeforeSeq:0});
  requests[2].reply(60);
  await tick();
  assert.equal(field("Older").disabled,true);
  assert.equal(field("Newer").disabled,true);
  assert.match(field("Results").textContent,/没有匹配/);
});
