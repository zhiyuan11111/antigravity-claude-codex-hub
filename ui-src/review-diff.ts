import type { GitFileEntry } from "./git-panel";
import { tokensFor } from "./review-code";

export type Side = "old" | "new";
export interface ReviewCard {
  source: string; path: string; side: Side; start: number; end: number;
  quote: string; comment: string; checked: boolean;
}
interface Line {
  text: string; old?: number; new?: number; kind: "add" | "del" | "same" | "header" | "hunk";
}
interface Host {
  files: GitFileEntry[]; path: string; source: string; cards: ReviewCard[];
  load(path: string): Promise<string>; current(): boolean; close(): void;
  edit?(path: string, line: number): void; submit?(text: string): boolean;
}

export function parsePatch(patch: string): Line[] {
  let left = 0, right = 0, remainingOld = 0, remainingNew = 0;
  return patch.trimEnd().length ? patch.replace(/\r?\n$/, "").split(/\r?\n/).map(text => {
    const h = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/.exec(text);
    if (h) {
      left = Number(h[1]); right = Number(h[3]);
      remainingOld = Number(h[2] ?? 1); remainingNew = Number(h[4] ?? 1);
      return {kind: "hunk", text};
    }
    const body = text.slice(1);
    if (text.startsWith("-") && remainingOld > 0) {
      remainingOld--; return {kind: "del", old: left++, text: body};
    }
    if (text.startsWith("+") && remainingNew > 0) {
      remainingNew--; return {kind: "add", new: right++, text: body};
    }
    if (text.startsWith(" ") && remainingOld > 0 && remainingNew > 0) {
      remainingOld--; remainingNew--; return {kind: "same", old: left++, new: right++, text: body};
    }
    return {kind: "header", text};
  }) : [];
}

type Pair = {left?: Line; right?: Line; meta?: Line};

export function layoutPatch(lines: Line[], split: boolean, ignoreSpace: boolean): Pair[] {
  const rows: Pair[] = [];
  const strip = (line: Line) => line.text.replace(/\s+/g, "");
  for (let i = 0; i < lines.length;) {
    const line = lines[i];
    if (line.kind === "header" || line.kind === "hunk") { rows.push({meta:line}); i++; continue; }
    if (line.kind === "same") { rows.push({left:line,right:line}); i++; continue; }
    const del: Line[] = [], add: Line[] = [];
    while (lines[i]?.kind === "del") del.push(lines[i++]);
    while (lines[i]?.kind === "add") add.push(lines[i++]);
    const pairs: Pair[] = [];
    for (let j = 0; j < Math.max(del.length,add.length); j++) {
      const left = del[j], right = add[j];
      if (ignoreSpace && left && right && strip(left) === strip(right)) {
        pairs.push({left:{...left,kind:"same"},right:{...right,kind:"same"}});
      } else pairs.push({left,right});
    }
    if (split) rows.push(...pairs);
    else {
      // Unified patches show all deletions before additions, preserving original offsets.
      for (const p of pairs) if (p.left?.kind === "del") rows.push({left:p.left});
      for (const p of pairs) if (p.right) rows.push({left:p.left?.kind === "same" ? p.left : undefined,right:p.right});
    }
  }
  return rows;
}

export function quotedRange(lines: Line[], side: Side, a: number, b: number) {
  const start = Math.min(a,b), end = Math.max(a,b);
  if (end - start >= 160) throw new Error("每条批注最多选择 160 行，请拆分范围。");
  const selected = lines.filter(l => l[side] !== undefined && l[side]! >= start && l[side]! <= end);
  if (!selected.length || selected.length !== end - start + 1) throw new Error("选择跨越未显示的代码，请在同一段内选择连续行。");
  const quote = selected.map(l => l[side] + "  " + l.text).join("\n");
  if (quote.length > 24000) throw new Error("所选代码过长，请缩小范围。");
  return {start,end,quote};
}

function location(card: ReviewCard) {
  return card.path + ":" + card.start + (card.end !== card.start ? "–" + card.end : "") + (card.side === "old" ? "（旧版）" : "（新版）");
}

export function selectedFeedback(cards: ReviewCard[]) {
  return cards.filter(c => c.checked).map(c =>
    "【Git 审阅 · " + c.source + "】" + location(c) + "\n" +
    c.quote.split("\n").map(line => "> " + line).join("\n") + "\n\n" + c.comment
  ).join("\n\n");
}

function node<K extends keyof HTMLElementTagNameMap>(tag: K, css = "", text = "") {
  const n = document.createElement(tag);
  n.className = css;
  n.textContent = text;
  return n;
}
function button(text: string, run: () => void, css = "") {
  const b = node("button","sw-control " + css,text);
  b.type = "button";
  b.onclick = run;
  return b;
}

export function openReview(host: Host) {
  const dialog = node("dialog","rv-dialog");
  dialog.setAttribute("aria-label","多文件审阅");
  document.body.append(dialog);
  let path = "", lines: Line[] = [], serial = 0, closed = false;
  let split = window.innerWidth > 700, space = false, contrast = false, wrap = true;
  let selection: {side: Side; start: number; end: number} | null = null;
  let editing: ReviewCard | undefined;
  const folds = new Set<number>();
  const header = node("header","rv-bar"), options = node("div","rv-bar");
  const body = node("main","rv-body"), rail = node("aside","rv-rail"), panel = node("section","rv-panel");
  const list = node("div","rv-file-list"), cards = node("div","rv-cards"), code = node("div","rv-code");
  const title = node("strong","rv-grow"), message = node("div","rv-message");
  const composer = node("div","rv-compose"), comment = node("textarea","input-sm");
  const range = node("span","rv-grow","点击行号开始批注，按 Shift 再选结束行");
  const locationOf = (side: Side) => side === "old" ? host.files.find(f => f.path === path)?.previousPath || path : path;
  const valid = () => !closed && dialog.open && host.current();
  const warn = (text: string) => { message.textContent = text; };
  message.setAttribute("role","status");
  const safeLeave = () => !comment.value.trim() || window.confirm("尚有未加入卡片的批注，放弃这段草稿？");
  const close = () => { if (safeLeave()) dialog.close(); };
  dialog.oncancel = e => { if (!safeLeave()) e.preventDefault(); };
  dialog.onclose = () => { closed = true; serial++; dialog.remove(); host.close(); };
  const send = button("", () => {
    if (!valid() || !host.submit || !safeLeave()) return;
    const feedback = selectedFeedback(host.cards);
    if (feedback && host.submit(feedback)) {
      for (const card of host.cards) card.checked = false;
      dialog.close();
    }
  },"primary");
  header.append(node("strong","","审阅"),node("span","rv-grow",host.source),send,button("关闭",close));
  const mode = button("", () => { split = !split; render(); });
  const spaces = button("忽略空白", () => { space = !space; render(); });
  const colors = button("色盲模式", () => { contrast = !contrast; render(); });
  const wrapping = button("换行", () => { wrap = !wrap; render(); });
  const fold = button("折叠全部", () => {
    if (folds.size) folds.clear();
    else lines.filter(line => line.kind === "hunk").forEach((_,i) => folds.add(i));
    render();
  });
  options.append(title,mode,spaces,colors,wrapping,fold);
  const edit = button("编辑此行", () => {
    if (valid() && host.edit && selection?.side === "new") host.edit(path, Math.min(selection.start,selection.end));
  });
  if (host.edit) options.append(edit);
  const add = button("加入批注", () => {
    if (!valid()) return warn("当前审阅已失效，请重新打开。");
    if (!comment.value.trim()) return warn("请填写批注内容。");
    if (editing) editing.comment = comment.value.trim();
    else if (selection) {
      const {side,start,end} = selection;
      try {
        const q = quotedRange(lines,side,start,end);
        host.cards.push({...q,source:host.source,path:locationOf(side),side,comment:comment.value.trim(),checked:true});
      } catch(e) { return warn(String(e)); }
    } else return warn("请先选择代码行。");
    resetComment(); renderCards(); highlight();
  },"primary");
  const resetComment = () => {
    editing = undefined; selection = null; comment.value = ""; add.textContent = "加入批注";
    range.textContent = "点击代码选行，按 Shift 再选结束行"; warn("");
  };
  comment.rows = 2;
  comment.placeholder = "当前选区的反馈 · Ctrl + Enter 加入批注";
  comment.setAttribute("aria-label","审阅批注");
  comment.onkeydown = e => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey) && !e.isComposing) { e.preventDefault(); add.click(); } };
  const bar = node("div","rv-bar");
  bar.append(range,button("清除",()=>{if(safeLeave()){resetComment();highlight();}}),add);
  composer.append(bar,comment);
  const basket = node("div","rv-bar");
  basket.append(node("strong","rv-grow","批注卡片"),button("全选",()=>{host.cards.forEach(c=>c.checked=true);renderCards();}),
    button("清空选择",()=>{host.cards.forEach(c=>c.checked=false);renderCards();}));
  rail.append(node("strong","rv-list-title","文件 · " + host.files.length),list,basket,cards);
  panel.append(options,code,composer,message); body.append(rail,panel); dialog.append(header,body);

  function renderCards() {
    const picked = host.cards.filter(c => c.checked).length;
    send.textContent = "加入聊天草稿 · " + picked;
    send.disabled = !host.submit || !picked;
    cards.replaceChildren();
    if (!host.cards.length) cards.append(node("div","rv-empty","可跨文件添加批注，勾选后一起加入聊天草稿。"));
    for (const card of host.cards) {
      const box = node("article","rv-card"), label = node("label"), check = node("input");
      check.type = "checkbox"; check.checked = card.checked;
      check.onchange = () => { card.checked = check.checked; renderCards(); };
      label.append(check,node("strong","",location(card)));
      const preview = node("details"), summary = node("summary","",card.source + " · 查看上下文");
      preview.append(summary,node("pre","",card.quote));
      box.append(label,preview,node("p","",card.comment),button("修改",()=>{
        if (!safeLeave()) return;
        editing = card; selection = null; comment.value = card.comment;
        range.textContent = location(card); add.textContent = "更新批注"; highlight(); comment.focus();
      }),button("移除",()=>{
        if (card === editing) resetComment();
        const i = host.cards.indexOf(card);
        if (i >= 0) host.cards.splice(i,1);
        renderCards();
      }));
      cards.append(box);
    }
  }
  function highlight() {
    for (const row of code.querySelectorAll<HTMLElement>("[data-line]")) {
      const n = Number(row.dataset.line);
      row.classList.toggle("rv-selected", !!selection && row.dataset.side === selection.side &&
        n >= Math.min(selection.start,selection.end) && n <= Math.max(selection.start,selection.end));
    }
    edit.disabled = !selection || selection.side !== "new";
  }

  const tokens = new Map<number, ReturnType<typeof tokensFor>[number]>();
  const prepare = (side: Side) => {
    const visible = lines.filter(l => l[side] != null);
    const parts = tokensFor(locationOf(side),visible.map(l => l.text));
    visible.forEach((line,i) => tokens.set(side === "old" ? -line.old! : line.new!,parts[i]));
  };
  function cell(line: Line | undefined, side: Side, old?: number) {
    if (!line) return node("div","rv-cell rv-blank");
    const n = line[side]!;
    const row = node("div","rv-cell " + line.kind);
    row.tabIndex = 0;
    row.dataset.side = side;
    row.dataset.line = String(n);
    const marker = line.kind === "add" ? "+" : line.kind === "del" ? "−" : " ";
    const number = split ? String(n) : String(old ?? "").padStart(4) + " " + String(line.new ?? "").padStart(4);
    row.append(node("span","rv-no",number + " " + marker));
    const snippet = node("code");
    const parts = tokens.get(side === "old" ? -n : n);
    if (!parts?.length) snippet.textContent = line.text || " ";
    else for (const [css,part] of parts) snippet.append(css ? node("span",css,part) : document.createTextNode(part));
    row.append(snippet);
    const select = (shift: boolean) => {
      if (!valid()) return;
      if (editing && !safeLeave()) return;
      if (editing) resetComment();
      const start = shift && selection?.side === side ? selection.start : n;
      try {
        const q = quotedRange(lines,side,start,n);
        selection = {side,start,end:n};
        range.textContent = locationOf(side) + " · " + (side === "old" ? "旧版 " : "新版 ") + q.start + (q.end !== q.start ? "–" + q.end : "");
        warn(""); highlight();
      } catch (e) { warn(String(e)); }
    };
    row.title = "点击选择此行 · 按住 Shift 点击另一行选取范围";
    row.onclick = e => select(e.shiftKey);
    row.onkeydown = e => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); select(e.shiftKey); }
    };
    return row;
  }

  function render() {
    const pos = code.scrollTop;
    mode.textContent = split ? "切换统一视图" : "左右分栏";
    fold.textContent = folds.size ? "展开全部" : "折叠全部";
    spaces.setAttribute("aria-pressed",String(space));
    colors.setAttribute("aria-pressed",String(contrast));
    wrapping.setAttribute("aria-pressed",String(wrap));
    code.className = "rv-code" + (split ? " split" : "") + (wrap ? " wrap" : "") + (contrast ? " contrast" : "");
    const fragment = document.createDocumentFragment();
    if (split) {
      const labels = node("div","rv-row rv-heads");
      labels.append(node("b","","旧版 · " + locationOf("old")),node("b","","新版 · " + path));
      fragment.append(labels);
    }
    let hunk = -1;
    for (const pair of layoutPatch(lines,split,space)) {
      if (pair.meta?.kind === "hunk") {
        const ix = ++hunk;
        const label = (folds.has(ix) ? "▸ " : "▾ ") + pair.meta.text;
        const b = button(label, () => {
          if (folds.has(ix)) folds.delete(ix); else folds.add(ix);
          render();
        },"rv-hunk");
        b.setAttribute("aria-expanded",String(!folds.has(ix)));
        fragment.append(b);
      } else if (folds.has(hunk)) continue;
      else if (pair.meta) fragment.append(node("div","rv-meta",pair.meta.text));
      else {
        const row = node("div","rv-row");
        if (split) row.append(cell(pair.left,"old"),cell(pair.right,"new"));
        else row.append(cell(pair.right || pair.left,pair.right ? "new" : "old",pair.left?.old));
        fragment.append(row);
      }
    }
    code.replaceChildren(fragment);
    code.scrollTop = pos;
    highlight();
  }

  async function show(next: string) {
    if (!valid() || !safeLeave()) return;
    const request = ++serial;
    path = next;
    lines = [];
    folds.clear(); tokens.clear(); resetComment();
    title.textContent = title.title = path;
    code.scrollTop = code.scrollLeft = 0;
    render(); renderFiles();
    warn("读取差异…");
    try {
      const patch = await host.load(next);
      if (!valid() || request !== serial) return;
      lines = parsePatch(patch);
      prepare("old"); prepare("new"); render(); warn("");
    } catch (error) {
      if (!closed && request === serial) warn(String(error));
    }
  }
  const filter = node("input","input-sm rv-filter");
  filter.type = "search"; filter.placeholder = "按路径筛选"; filter.setAttribute("aria-label","筛选变更文件");
  list.before(filter);
  function renderFiles() {
    list.replaceChildren();
    const query = filter.value.toLowerCase().trim();
    for (const f of host.files) {
      if (!f.path.toLowerCase().includes(query)) continue;
      const b = button(f.path,()=>void show(f.path),"rv-file");
      b.title = f.path;
      b.setAttribute("aria-pressed",String(f.path === path));
      list.append(b);
    }
  }
  filter.oninput = renderFiles;
  dialog.showModal();
  renderCards(); renderFiles();
  if (host.files.length) void show(host.files.some(f => f.path === host.path) ? host.path : host.files[0].path);
  else warn("无可用差异");
}
