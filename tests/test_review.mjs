// Isolated production-module tests. No repository, RPC or DOM is needed.
import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const ui = new URL("../ui-src/",import.meta.url);
const {buildSync} = createRequire(new URL("package.json",ui))("esbuild");
function load(file) {
  const bundle = buildSync({entryPoints:[fileURLToPath(new URL(file,ui))],bundle:true,write:false,platform:"node",format:"cjs"});
  const m = {exports:{}};
  new Function("module","exports",bundle.outputFiles[0].text)(m,m.exports);
  return m.exports;
}
const {parsePatch,layoutPatch,quotedRange,selectedFeedback} = load("review-diff.ts");
const {readTable,previewMode,renderMedia} = load("review-preview.ts");
const {tokensFor} = load("review-code.ts");

test("unified and split retain old and new offsets across hunks, including zero-length ranges",()=>{
  const patch = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -7,2 +10,3 @@\n-something\n+new\n+extra\n same\n@@ -50,0 +75 @@\n+last";
  const lines = parsePatch(patch);
  const split = layoutPatch(lines,true,false).filter(p=>!p.meta);
  assert.deepEqual(split.map(p=>[p.left?.old,p.right?.new]),[[7,10],[undefined,11],[8,12],[undefined,75]]);
  assert.equal(layoutPatch(lines,false,false).filter(p=>!p.meta).length,5);
  assert.deepEqual(quotedRange(lines,"new",12,10),{start:10,end:12,quote:"10  new\n11  extra\n12  same"});
  assert.throws(()=>quotedRange(lines,"new",11,75),/未显示/);
  assert.throws(()=>quotedRange(lines,"new",1,201),/160/);
});

test("whitespace filtering changes presentation without modifying the source lines used for feedback",()=>{
  const lines = parsePatch("@@ -1,2 +3,2 @@\n-const x= 1;\n-old\n+const x = 1;\n+new");
  assert.equal(layoutPatch(lines,true,true)[1].right.kind,"same");
  assert.equal(layoutPatch(lines,true,false)[1].right.kind,"add");
  assert.equal(quotedRange(lines,"old",1,1).quote,"1  const x= 1;");
});

test("selected feedback retains paths, old/new side, source, code, and card order across files",()=>{
  const common = {start:3,end:4,side:"new",source:"PR #23",comment:"review",quote:"3  code\n4  end",checked:true};
  const text = selectedFeedback([{...common,path:"a.ts"},{...common,path:"omitted",checked:false},{...common,path:"before.py",side:"old"}]);
  assert.match(text,/PR #23.*a\.ts:3–4（新版）[\s\S]*> 4  end[\s\S]*before\.py:3–4（旧版）/);
  assert.doesNotMatch(text,/omitted/);
});

test("syntax highlighting preserves every character including multiline comments and markup",()=>{
  const lines = ["const title = '<svg>';","/* first","","last */","  return title;"];
  const parts = tokensFor("demo.ts",lines);
  assert.deepEqual(parts.map(tokens => tokens.map(([,s])=>s).join("")),lines);
  assert.ok(parts[0].some(([name])=>name.includes("tok-keyword")));
});

test("table preview handles CSV quoting, line breaks, escaped quotes, TSV and caps",()=>{
  assert.deepEqual(readTable('a,b,c\r\n"left,right","quotes ""x""","two\nlines"\n',",").rows,
    [["a","b","c"],["left,right",'quotes "x"',"two\nlines"]]);
  assert.deepEqual(readTable("a\tb\tc","\t",3,2),{rows:[["a","b"]],truncated:true,unclosed:false});
  assert.equal(readTable('a,"unfinished',",").unclosed,true);
  assert.equal(previewMode("TABLE.CSV"),"csv");
  assert.equal(previewMode("x.html.ts"),"");
});

test("media renderer refuses markup and untrusted media types before DOM insertion",()=>{
  assert.throws(()=>renderMedia({},"bad.html","image","data:text/html;base64,PGgxPg=="));
  assert.throws(()=>renderMedia({},"bad.svg","image","data:image/svg+xml;base64,PHN2Zz4="));
  assert.throws(()=>renderMedia({},"bad.pdf","pdf","data:application/pdf;base64,PGgxPg=="));
});
