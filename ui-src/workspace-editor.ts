import type { GitPanelHost } from "./git-panel";

interface FileEntry {
  name: string;
  path: string;
  isDirectory: boolean;
}

function child<K extends keyof HTMLElementTagNameMap>(
  parent: HTMLElement, tag: K, className = "", text = "",
): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  node.className = className;
  if (text) node.textContent = text;
  parent.appendChild(node);
  return node;
}

function button(parent: HTMLElement, text: string, click: () => void, className = "sw-control"): HTMLButtonElement {
  const node = child(parent, "button", className, text);
  node.type = "button";
  node.onclick = click;
  return node;
}

function parentPath(path: string): string {
  const slash = path.lastIndexOf("/");
  return slash < 0 ? "" : path.slice(0, slash);
}

function gitToWorkspace(root: string, cwd: string, name: string): string {
  const normalize = (s: string) => s.replace(/\\/g, "/").replace(/\/+$/, "") + "/";
  const full = normalize(root) + name;
  const prefix = normalize(cwd);
  if (!full.startsWith(prefix)) throw new Error("该文件不在当前频道的工作目录内。");
  return full.slice(prefix.length);
}

export async function openWorkspaceEditor(
  host: GitPanelHost, isCurrent: () => boolean, onSave: () => void, repoRoot = "", gitPath = "", line = 1,
): Promise<void> {
  const roomId = host.getRoomId();
  const rich = typeof document.createRange === "function";
  const cm = rich ? await import("./review-code") : null;
  const previewer = rich ? await import("./review-preview") : null;
  if (!isCurrent() || roomId !== host.getRoomId()) return;
  let editor: ReturnType<typeof import("./review-code").createEditor> | undefined;
  let workspace = "", directory = "", file = "", revision = "", original = "", format = "";
  let busy = false, closed = false, editable = false, showingPreview = false;
  let release: (() => void) | undefined;
  let archive: {entries: ZipEntry[]; truncated: boolean; revision: string} | undefined;
  type ZipEntry = {index:number;name:string;size:number;isDirectory:boolean};
  const dialog = child(document.body, "dialog", "hub-editor");
  dialog.setAttribute("aria-label", "本机工作区编辑器");
  const top = child(dialog, "div", "hub-editor-top");
  const heading = child(top, "strong", "", "本机工作区 · 读取中…");
  const close = button(top, "关闭", () => { if (canDiscard()) dialog.close(); });
  const main = child(dialog, "div", "hub-editor-main");
  const sidebar = child(main, "div", "hub-editor-side");
  const searchBar = child(sidebar, "div", "hub-editor-controls");
  const query = child(searchBar,"input","input-sm");
  query.type = "search";
  query.placeholder = "搜索整个工作区";
  query.setAttribute("aria-label","搜索文件名或路径");
  const searchButton = button(searchBar,"搜索",()=>void search());
  query.onkeydown = e => { if (e.key === "Enter" && !e.isComposing) {e.preventDefault();void search();} };
  query.addEventListener?.("search", () => { if (!query.value) void list(directory); });
  const nav = child(sidebar, "div", "hub-editor-controls");
  const back = button(nav, "上一级", () => { void list(query.value.trim() ? directory : parentPath(directory)); });
  const directoryName = child(nav, "span");
  const tree = child(sidebar, "div", "hub-editor-tree");
  const pane = child(main, "div", "hub-editor-content");
  const controls = child(pane, "div", "hub-editor-controls");
  const fileName = child(controls, "span");
  const go = child(controls, "input", "input-sm");
  go.type = "number"; go.min = "1"; go.placeholder = "行号";
  go.setAttribute("aria-label", "跳转到行号");
  const jump = button(controls, "定位", () => goToLine(Number(go.value)));
  const reload = button(controls, "重读", () => { void openFile(file); });
  const preview = button(controls,"预览",()=>{ if (!busy) switchPreview(!showingPreview); });
  const archiveBack = button(controls,"返回 ZIP",()=>{ if (!busy && archive) showArchive(); });
  const save = button(controls, "保存", () => { void write(); }, "sw-control sw-primary");
  const area = child(pane, "textarea");
  area.setAttribute("aria-label", "文件内容");
  area.placeholder = "选择工作区文件。文本编辑上限 1 MiB，支持 Markdown、HTML、表格、图片、PDF 和 ZIP 只读预览。";
  area.spellcheck = false; area.wrap = "off";
  const source = child(pane,"div","hub-editor-source");
  const media = child(pane,"div","hub-editor-preview");
  const info = child(pane, "div", "hub-editor-info");
  const notice = child(info, "span");
  notice.setAttribute("role", "status");
  const cursor = child(info, "small");

  function value() { return editor?.text() ?? area.value; }
  function dirty(): boolean {
    return editable && (editor ? !editor.revision().eq(editor.clean) : original !== area.value);
  }
  function canDiscard(): boolean {
    return !busy && (!dirty() || window.confirm("仍有未保存的修改，确认放弃这份草稿？"));
  }
  function status(message: string, error = false): void {
    notice.className = error ? "editor-error" : "";
    notice.textContent = message;
    notice.title = message;
  }
  function update(): void {
    if (closed) return;
    close.disabled = busy;
    query.disabled = searchButton.disabled = busy;
    back.disabled = busy || (!directory && !query.value.trim());
    area.hidden = !!editor || showingPreview;
    area.readOnly = !editable || busy;
    source.hidden = !editor || showingPreview;
    media.hidden = !showingPreview;
    editor?.readOnly(!editable || busy);
    go.disabled = jump.disabled = busy || !editable || showingPreview;
    reload.disabled = busy || !file;
    preview.hidden = !editable || !previewer?.previewMode(file);
    preview.textContent = showingPreview ? "源代码" : "预览";
    archiveBack.hidden = !archive || !media.querySelector?.("iframe,img,pre");
    save.disabled = busy || !dirty() || !isCurrent();
    fileName.textContent = file ? (dirty() ? "● " : "") + file : "选择文件";
    fileName.title = file;
    if (!editable || showingPreview) cursor.textContent = "";
    else if (editor) cursor.textContent = editor.cursor();
    else {
      const before = area.value.slice(0, area.selectionStart);
      cursor.textContent = `行 ${before.split("\n").length} · 列 ${before.length - before.lastIndexOf("\n")}`;
    }
  }
  function goToLine(number: number): void {
    if (!editable || showingPreview) return;
    if (editor) go.value = String(editor.jump(number));
    else {
      const lines = area.value.split("\n");
      const index = Math.max(0, Math.min(lines.length - 1, Math.trunc(number || 1) - 1));
      const offset = lines.slice(0, index).reduce((sum, text) => sum + text.length + 1, 0);
      area.focus();
      area.setSelectionRange(offset, offset + lines[index].length);
      area.scrollTop = Math.max(0, index * 20 - area.clientHeight / 3);
      area.scrollLeft = 0;
      go.value = String(index + 1);
    }
    update();
  }
  function cleanup() {
    release?.(); release = undefined;
    editor?.destroy(); editor = undefined;
    archive = undefined;
    media.replaceChildren();
    area.value = "";
    editable = showingPreview = false;
  }
  function switchPreview(next: boolean) {
    if (!previewer || !editable) return;
    try {
      if (next) status(previewer.renderTextPreview(media,file,value()));
      else { media.replaceChildren(); status(format); }
      showingPreview = next;
      update();
    } catch (err) { status(String(err),true); }
  }
  async function request(
    operation: "list" | "read" | "save" | "preview" | "search", path: string,
    apply: (result: Record<string, unknown>) => void, extra: Record<string,unknown> = {},
  ): Promise<void> {
    if (busy || closed) return;
    const checkRoom = () => {
      if (closed || !isCurrent() || host.getRoomId() !== roomId) {
        throw new Error("频道或工作目录已改变。请复制未保存的内容并重新打开编辑器。");
      }
    };
    busy = true;
    update();
    try {
      checkRoom();
      status(operation === "save" ? "核对文件版本并保存…" : "正在读取…");
      const result = await host.callTool("collab_set_pipeline", {
        action: "workspace_editor", roomId, operation, path, workspace, ...extra,
        ...(operation === "save" ? { revision, text: value() } : {}),
      });
      checkRoom();
      if (result.ok !== true) {
        throw new Error((result.conflict ? "版本冲突。请先复制草稿。" : "") + String(result.error || "操作失败"));
      }
      if (!result.workspace || result.path !== path || (workspace && result.workspace !== workspace)) {
        throw new Error("工作区与请求不一致，请重新打开编辑器。");
      }
      workspace = String(result.workspace);
      heading.textContent = heading.title = "本机工作区 · " + workspace;
      apply(result);
    } catch (error) {
      status(String(error), true);
    } finally {
      busy = false;
      update();
    }
  }
  async function search() {
    const text = query.value.trim();
    if (!text) return list(directory);
    await request("search","",result=>entries(result, true),{query:text});
  }
  function entries(result: Record<string,unknown>, searching: boolean) {
    if (!Array.isArray(result.entries)) throw new Error("未返回有效文件清单。");
    if (!searching) { directory = String(result.path || ""); query.value = ""; }
    back.textContent = searching ? "返回目录" : "上一级";
    directoryName.textContent = directoryName.title = searching ? `${result.entries.length} 个匹配` : directory || "工作区";
    tree.replaceChildren();
    for (const entry of result.entries as FileEntry[]) {
      const btn = button(tree, (entry.isDirectory ? "▸ " : "") + (searching ? entry.path : entry.name), () => {
        if (entry.isDirectory) void list(entry.path);
        else void openFile(entry.path);
      }, entry.path === file ? "active" : "");
      btn.title = entry.path;
    }
    if (!result.entries.length) child(tree, "div", "git-empty", searching ? "没有匹配项" : "目录为空");
    if (result.truncated) child(tree,"div","git-empty","仅显示部分结果，请细化搜索。");
    status(format);
  }
  async function list(path: string): Promise<void> {
    await request("list", path, result => entries(result,false));
  }
  function accept(result: Record<string, unknown>, path: string): void {
    if (!result.revision) throw new Error("没有收到有效的文件版本。");
    file = path;
    revision = String(result.revision);
    format = [result.encoding,result.newline].filter(Boolean).join(" · ");
    if (editor) editor.clean = editor.revision();
    else original = area.value;
  }

  function showArchive() {
    if (!archive) return;
    release?.(); release = undefined;
    media.replaceChildren();
    const rows = child(media,"div","hub-archive");
    for (const entry of archive.entries) {
      const btn = button(rows, (entry.isDirectory ? "▸ " : "") + entry.name, () => {
        if (!busy && archive && !entry.isDirectory) void openFile(file,1,entry);
      },"hub-archive-entry");
      btn.disabled = entry.isDirectory;
      child(btn,"small","",entry.isDirectory ? "目录" : Math.ceil(entry.size/1024) + " KiB");
    }
    format = "ZIP 只读 · " + archive.entries.length + " 项" + (archive.truncated ? " · 仅显示部分条目" : "");
    status(format); update();
  }

  async function openFile(path: string, atLine = 1, member?: ZipEntry): Promise<void> {
    if (!canDiscard()) return;
    const operation = member || /\.(png|jpe?g|gif|bmp|webp|avif|ico|pdf|zip)$/i.test(path) ? "preview" : "read";
    await request(operation, path, (result) => {
      if (member && (!archive || (result.revision && result.revision !== archive.revision))) {
        throw new Error("压缩包版本已变化，请重新读取。");
      }
      if (operation === "read") {
        if (typeof result.text !== "string" || !result.revision) throw new Error("未读取到完整的文件内容。");
        cleanup(); editable = true;
        if (cm) editor = cm.createEditor(source,path,result.text,update);
        else area.value = result.text;
        accept(result, path);
        status(format + " · Ctrl+S 保存 · Ctrl+F 搜索");
        update(); goToLine(atLine);
      } else {
        if (!previewer || !result.revision) throw new Error("未读取到有效的预览版本。");
        const name = member?.name || path;
        if (!member && result.kind === "zip" && Array.isArray(result.entries)) {
          cleanup();
          archive = {entries: result.entries as ZipEntry[],truncated:!!result.truncated,revision:String(result.revision)};
          showArchive();
        } else if (result.kind === "text" && typeof result.text === "string") {
          if (!member) cleanup();
          media.replaceChildren();
          child(media, "pre","hub-archive-text", result.text);
          status(format = "只读 · " + name + " · " + (result.encoding || ""));
        } else if (["pdf","image"].includes(String(result.kind)) && typeof result.dataUrl === "string") {
          const tmp = document.createElement("div");
          const dispose = previewer.renderMedia(tmp,name,String(result.kind),result.dataUrl);
          if (!member) cleanup();
          media.replaceChildren(...tmp.childNodes);
          release = dispose;
          status(format = "只读 · " + name + (result.kind === "pdf" ? " · 使用浏览器 PDF 查看器" : " · 点击图片缩放"));
        } else throw new Error("暂不支持此文件的预览。");
        editable = false; showingPreview = true; file = path;
      }
      tree.querySelectorAll("button").forEach(btn => btn.classList.toggle("active", btn.title === path));
    }, member ? {archiveIndex:member.index,revision:archive?.revision} : {});
  }
  async function write(): Promise<void> {
    if (!file || !dirty()) return;
    await request("save", file, (result) => {
      accept(result, file);
      status("已保存 · " + format);
      onSave();
    });
  }

  go.onkeydown = (ev) => { if (ev.key === "Enter") goToLine(Number(go.value)); };
  area.oninput = area.onselect = area.onclick = area.onkeyup = update;
  dialog.onkeydown = (ev) => {
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "s") {
      ev.preventDefault();
      void write();
    }
  };
  dialog.oncancel = (ev) => { if (!canDiscard()) ev.preventDefault(); };
  dialog.onclose = () => { closed = true; cleanup(); dialog.remove(); };
  dialog.showModal();
  await list("");
  if (gitPath && workspace && !closed) {
    try {
      const path = gitToWorkspace(repoRoot, workspace, gitPath);
      if (parentPath(path)) await list(parentPath(path));
      await openFile(path, line);
    } catch (error) {
      status(String(error), true);
    }
  }
}
