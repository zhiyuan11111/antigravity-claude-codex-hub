type Room = { id: string; name: string; tabOpen?: boolean };
type Page = { beforeSeq: number; query: string; includeLogs: boolean };
type Entry = {
  seq: number; tsMs: number; senderName: string; sender: string;
  kind: string; title: string; text: string;
};
type HistorySource = {
  current: () => Room;
  rooms: () => Room[];
  read: (roomId: string, page: Page) => Promise<Record<string, unknown>>;
};

function renderEntry(entry: Entry, term: string): HTMLElement {
  const article = document.createElement("article");
  const heading = document.createElement("div");
  const author = document.createElement("strong");
  const stamp = document.createElement("time");
  const body = document.createElement("div");
  author.textContent = entry.senderName || entry.sender;
  stamp.textContent = new Date(entry.tsMs).toLocaleString("zh-CN", { hour12: false });
  heading.append(author, stamp);
  if (entry.kind === "tool" || entry.kind === "reasoning") {
    heading.append(entry.kind === "tool" ? "工具" : "推理");
  }
  if (entry.title && entry.title !== author.textContent && entry.title !== entry.text) {
    heading.append(entry.title);
  }
  // Historical text may contain arbitrary markup, images or stale approval controls.
  const text = entry.text || "";
  const hit = term ? text.toLowerCase().indexOf(term.toLowerCase()) : -1;
  if (hit >= 0) {
    const mark = document.createElement("mark");
    mark.textContent = text.slice(hit, hit + term.length);
    body.append(text.slice(0, hit), mark, text.slice(hit + term.length));
  } else {
    body.textContent = text;
  }
  article.append(heading, body);
  return article;
}

export function setupRoomHistory(source: HistorySource): void {
  const dialog = document.querySelector<HTMLDialogElement>("#roomHistory")!;
  const room = dialog.querySelector<HTMLSelectElement>("#roomHistoryChannel")!;
  const query = dialog.querySelector<HTMLInputElement>("#roomHistoryQuery")!;
  const logs = dialog.querySelector<HTMLInputElement>("#roomHistoryLogs")!;
  const results = dialog.querySelector<HTMLElement>("#roomHistoryResults")!;
  const status = dialog.querySelector<HTMLElement>("#roomHistoryStatus")!;
  const newer = dialog.querySelector<HTMLButtonElement>("#roomHistoryNewer")!;
  const older = dialog.querySelector<HTMLButtonElement>("#roomHistoryOlder")!;
  let generation = 0;
  let cursors: number[] = [];
  let next = 0;
  let term = "";

  async function load(path: number[]) {
    const request = ++generation;
    const id = room.value;
    const current = () => dialog.open && request === generation && id === room.value;
    newer.disabled = older.disabled = true;
    status.textContent = "正在查询…";
    results.replaceChildren();
    try {
      const data = await source.read(id, {
        beforeSeq: path[path.length - 1], query: term, includeLogs: logs.checked,
      });
      if (!current()) return;
      if (!Array.isArray(data.records)) {
        throw new Error("后台尚未更新。请在任务结束后从托盘退出协同台，再重新打开。");
      }
      if (data.roomId !== id) throw new Error("频道已变更，请重新搜索。");
      const rows = data.records as Entry[];
      // Anchor page one so that later arrivals cannot shift the page boundaries.
      if (!path[0] && rows.length) path[0] = rows[0].seq + 1;
      cursors = path;
      next = Number(data.nextBeforeSeq) || 0;
      results.replaceChildren(...rows.map(row => renderEntry(row, term)));
      results.scrollTop = 0;
      if (!rows.length) {
        results.textContent = term ? "没有匹配的记录，请更换关键词或勾选日志。" : "此频道暂无符合条件的记录。";
      }
      status.textContent = "第 " + path.length + " 页 · " + rows.length + " 条" + (rows.length && !next ? " · 已到最早" : "");
      newer.disabled = path.length <= 1;
      older.disabled = !next;
    } catch (error) {
      if (!current()) return;
      results.textContent = error instanceof Error ? error.message : String(error);
      status.textContent = "读取失败，请重试";
    }
  }

  function search() {
    term = query.value.trim();
    void load([0]);
  }
  older.onclick = () => { if (next) void load([...cursors, next]); };
  newer.onclick = () => { if (cursors.length > 1) void load(cursors.slice(0, -1)); };
  room.onchange = logs.onchange = search;
  query.addEventListener("search", () => { if (!query.value && term) search(); });
  dialog.querySelector("form")!.onsubmit = event => { event.preventDefault(); search(); };
  function closeHistory() {
    generation++;
    dialog.close();
    results.replaceChildren();
    query.value = term = "";
    logs.checked = false;
    cursors = [];
    next = 0;
  }
  dialog.querySelector<HTMLButtonElement>("#roomHistoryClose")!.onclick = closeHistory;
  dialog.oncancel = event => { event.preventDefault(); closeHistory(); };
  document.querySelector<HTMLButtonElement>("#roomHistoryOpen")!.onclick = () => {
    const active = source.current();
    const all = [active, ...source.rooms().filter(r => r.id !== active.id)];
    room.replaceChildren(...all.map(r => new Option((r.name || r.id) + (r.tabOpen === false ? "（已收起）" : ""), r.id)));
    dialog.showModal();
    search();
  };
}
