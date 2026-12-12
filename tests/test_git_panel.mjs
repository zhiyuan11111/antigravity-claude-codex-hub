// Offline UI checks. Only mocks receive publish or editor requests.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import vm from "node:vm";

const ui = new URL("../ui-src/", import.meta.url);
const { transformSync } = createRequire(new URL("package.json", ui))("esbuild");
function load(file, symbol, env) {
  const source = readFileSync(new URL(file, ui), "utf8").replaceAll("export ", "");
  return vm.runInNewContext(transformSync(source, { loader: "ts", target: "es2022" }).code + "\n" + symbol, env);
}
const tick = () => new Promise(resolve => setImmediate(resolve));
function node(tag) {
  return {
    tag, children: [], classList: { add() {}, toggle() {} }, value: "", selectionStart: 0,
    set innerHTML(value) { this.children = []; },
    append(...nodes) { this.children.push(...nodes); },
    appendChild(node) { this.children.push(node); },
    replaceChildren() { this.children = []; },
    setSelectionRange(a, b) { this.selectionStart = a; this.selectionEnd = b; },
    setAttribute() {}, showModal() {}, focus() {}, querySelectorAll() { return []; },
  };
}
function all(node) {
  return [node, ...(node.children || []).flatMap(all)];
}
function fixture(callTool) {
  const root = node("root");
  const env = { document: { createElement: node, body: root }, window: { prompt: () => "check", confirm: () => true } };
  const Panel = load("git-panel.ts", "GitDiffPanelController", env);
  const feedback = [], hints = [], requests = [];
  const host = {
    getRoomId: () => "A", insertFeedback: (...args) => feedback.push(args), showHint: text => hints.push(text),
    callTool: async (_, args) => { requests.push(args); return callTool(args); },
  };
  return { panel: new Panel(root, host), host, root, env, feedback, hints, requests };
}
const status = files => ({ ok: true, roomId: "A", git: { isGitRepo: true, files }, checkpoints: [] });

test("a silent refresh reloads the selected file and line feedback follows old/new hunk offsets", async () => {
  let version = 0;
  const { panel, requests, feedback } = fixture(({action}) => action === "git_status"
    ? status([{ path: "中文.txt" }])
    : { ok: true, diff: "@@ -5,2 +10,2 @@\n same\n-old\n+new " + (++version) });
  await panel.refresh();
  await tick();
  panel.commitDraft = "keep me";
  await panel.refresh(true);
  await tick();
  assert.equal(requests.filter(r => r.action === "git_file_diff").length, 2);
  assert.match(panel.selectedDiffText, /new 2/);
  assert.equal(panel.commitDraft, "keep me");
  const rows = panel.renderDiffBody(panel.selectedDiffText).children;
  rows[2].onclick({});
  rows[3].onclick({});
  assert.match(feedback[0][0], /中文.txt:6（旧版）/);
  assert.match(feedback[1][0], /中文.txt:11/);
  assert.equal(feedback[0][1], "A");
  panel.resetWorkspace();
  rows[3].onclick({});
  assert.equal(feedback.length, 2);
});

test("202 entries are paginated and commit requires an explicit file preview", async () => {
  const files = Array.from({length: 202}, (_, i) => ({ path: "file " + i }));
  const { panel, requests, root } = fixture(({action}) => action === "git_status" ? status(files) : { ok: true });
  await panel.refresh();
  await tick();
  assert.equal(all(root).filter(n => n.type === "checkbox").length, 50);
  all(root).find(n => n.textContent === "下一页").onclick();
  await tick();
  assert.equal(panel.selectedFile, "file 50");
  panel.picked.add("file 201");
  panel.commitDraft = "one";
  await panel.runCommit("one");
  assert.equal(requests.filter(r => r.action === "git_commit").length, 0);
  await panel.runCommit("one", true);
  const commit = requests.find(r => r.action === "git_commit");
  assert.deepEqual([...commit.files], ["file 201"]);
});

test("turn comparison uses adjacent automatic snapshots and carries both IDs to file reads", async () => {
  const cps = ["agent", "git", "agent"].map((sender, i) => ({ id: String(i), roomId: "A", sender }));
  const { panel, requests } = fixture(args => args.action === "git_status"
    ? { ...status([]), checkpoints: cps }
    : args.path ? { ok: true, diff: "history" } : { ok: true, files: [{path: "history.txt"}] });
  await panel.refresh();
  panel.selectReview(panel.turnChoice(panel.checkpoints[2]));
  await tick();
  const review = requests.filter(r => r.action === "git_review");
  assert.equal(review.length, 2);
  assert.ok(review.every(r => r.checkpointId === "2" && r.endCheckpointId === "0"));
  assert.equal(panel.selectedDiffText, "history");
});

test("publication requires fresh preview plus affirmative confirmation", async () => {
  const { panel, env, requests } = fixture(args => args.action === "git_status" ? status([])
    : args.operation === "preview_push" ? { ok: true, preview: true, confirmHead: "token" } : {ok:true, preview:false});
  env.window.confirm = () => false;
  await panel.publish("push");
  assert.equal(requests.length, 1);
  env.window.confirm = () => true;
  await panel.publish("push");
  assert.equal(requests[2].confirmHead, "token");
  assert.equal(requests[2].operation, "push");
});

test("editor opens a nested workspace line and retains its draft on a version conflict", async () => {
  const { env, root, host, requests } = fixture(({operation, path}) => {
    const result = { ok: true, workspace: "/root/sub", path };
    if (operation === "list") return {...result, entries: []};
    if (operation === "read") return {...result, text:"first\nsecond\nthird", revision:"version1"};
    return {ok:false, conflict:true, error:"已变化"};
  });
  const open = load("workspace-editor.ts", "openWorkspaceEditor", env);
  await open(host, () => true, assert.fail, "/root", "sub/file.txt", 2);
  const area = all(root).find(n => n.tag === "textarea");
  assert.equal(area.value.slice(area.selectionStart, area.selectionEnd), "second");
  area.value = "new draft";
  area.oninput();
  all(root).find(n => n.textContent === "保存").onclick();
  await tick();
  assert.equal(requests.at(-1).workspace, "/root/sub");
  assert.equal(requests.at(-1).path, "file.txt");
  assert.equal(requests.at(-1).revision, "version1");
  assert.equal(area.value, "new draft");
  assert.ok(all(root).some(n => n.className === "editor-error"));
});

test("PR review is click-only, uses cached patches and keeps feedback local", async () => {
  const pr = { number: 42, state:"OPEN", title:"my PR", headSha:"abcdef1234" };
  const target = "github.com/owner/repo";
  const { panel, requests, feedback } = fixture(args => {
    if (args.action === "git_status") return status([]);
    if (args.operation === "list_pr") return {ok:true, target, pullRequests:[pr]};
    if (args.operation === "review_pr") return {ok:true, target, pr, files:[
      {path:"one", diff:"@@ -1 +1 @@\n-old\n+new"},
      {path:"two", previousPath:"before", diff:"@@ -5 +7 @@\n-deleted\n+added"},
    ]};
    assert.fail("Unexpected request");
  });
  await panel.refresh();
  assert.equal(requests.length, 1);
  await panel.readPullRequests();
  await panel.readPullRequests(42);
  assert.match(panel.selectedDiffText, /\+new/);
  await panel.loadFileDiff("two");
  await panel.refresh(true);
  assert.match(panel.selectedDiffText, /\+added/);
  const lines = panel.renderDiffBody(panel.selectedDiffText).children;
  lines[1].onclick({});
  lines[2].onclick({});
  assert.match(feedback[0][0], /PR #42.*before:5/);
  assert.match(feedback[1][0], /two:7/);
  assert.deepEqual(requests.map(r => r.operation || r.action), ["git_status", "list_pr", "review_pr", "git_status"]);
  panel.resetWorkspace();
  assert.equal(panel.prList, null);
  assert.equal(panel.reviewed, null);
});
