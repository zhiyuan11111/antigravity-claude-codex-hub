import { Terminal } from "@xterm/xterm";
import { FitAddon } from "@xterm/addon-fit";

interface Host {
  room(): string;
  call(args: Record<string, unknown>): Promise<Record<string, unknown>>;
  hint(message: string, ms: number): void;
}

interface Session {
  term: Terminal;
  fit: FitAddon;
  el: HTMLElement;
  key: string;
  room: string;
  number: number;
  cwd: string;
  data: string;
  pending: string;
  size: boolean;
  busy: boolean;
  timer?: number;
}

interface Choice {terminalId: number; cwd: string}

export function setupTerminal(host: Host) {
  const dialog = document.createElement("dialog");
  dialog.className = "hub-pty";
  dialog.setAttribute("aria-label", "本地 PowerShell 终端");
  dialog.innerHTML = '<header><strong>PowerShell</strong><span></span><button type="button" data-hide>收起</button><button type="button" data-end>结束终端</button></header>' +
    '<nav><div class="pty-tabs"></div><button type="button" data-new>+ 新建</button><button type="button" data-resume>接回…</button></nav>' +
    '<div class="pty-notice" role="status" hidden></div><div class="hub-pty-screen"></div><footer hidden><label>即将在本地终端中运行，确认目标和工作目录后再启动<textarea readonly rows="3"></textarea></label><button type="button" data-run>启动原生蜂群</button><button type="button" data-cancel>取消</button></footer>';
  document.body.appendChild(dialog);
  const screen = dialog.querySelector<HTMLElement>(".hub-pty-screen")!;
  const title = dialog.querySelector("span")!;
  const tabs = dialog.querySelector<HTMLElement>(".pty-tabs")!;
  const notice = dialog.querySelector<HTMLElement>(".pty-notice")!;
  const preview = dialog.querySelector("footer")!;
  const command = dialog.querySelector("textarea")!;
  const sessions = new Map<string, Session>();
  const last = new Map<string,string>();
  let active = "", opening = false;

  function notify(message: string) {
    if (!dialog.open) host.hint(message, 5200);
    else { notice.textContent = message; notice.hidden = false; }
  }
  function hide() {
    dialog.close();
    active = "";
    command.value = "";
    preview.hidden = true;
  }
  function roomSessions(room: string) {
    return Array.from(sessions.values()).filter(s => s.room === room).sort((a,b)=>a.number-b.number);
  }
  function forget(s: Session) {
    sessions.delete(s.key);
    clearTimeout(s.timer);
    s.term.dispose();
    s.el.remove();
    if (last.get(s.room) === s.key) last.delete(s.room);
    if (active === s.key) {
      const next = roomSessions(s.room)[0];
      if (next && host.room() === s.room) show(next);
      else hide();
    } else if (dialog.open) renderTabs();
  }
  async function pump(s: Session) {
    if (sessions.get(s.key) !== s || s.busy) return;
    if (active === s.key && s.room !== host.room()) hide();
    clearTimeout(s.timer);
    s.busy = true;
    // Preserve a UTF-16 surrogate pair across input batches.
    const limit = /[\uD800-\uDBFF]/.test(s.data.charAt(15999)) ? 15999 : 16000;
    const data = s.data.slice(0,limit);
    s.data = s.data.slice(data.length);
    const size = s.size ? {cols:s.term.cols, rows:s.term.rows} : {};
    s.size = false;
    try {
      const res = await host.call({action:"terminal",op:"exchange",roomId:s.room,session:s.key,data,...size});
      if (sessions.get(s.key) !== s) return;
      if (!res.ok) throw new Error(String(res.error || "终端已断开"));
      if (res.output) s.term.write(String(res.output));
      if (res.exited) {
        void host.call({action:"terminal",op:"close",roomId:s.room,session:s.key}).catch(()=>{});
        throw new Error("PowerShell 已退出");
      }
      s.busy = false;
      s.timer = window.setTimeout(() => void pump(s), s.data ? 0 : active === s.key ? 120 : 2400);
    } catch (err) {
      if (sessions.get(s.key) !== s) return;
      const visible = s.room === host.room();
      forget(s);
      if (visible) notify("终端 " + s.number + " · " + String(err));
    }
  }
  function refit() {
    if (!dialog.open) return;
    const s = sessions.get(active);
    if (s && screen.clientWidth && screen.clientHeight) s.fit.fit();
  }
  function renderTabs() {
    tabs.replaceChildren();
    for (const s of roomSessions(host.room())) {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = "终端 " + s.number + (s.pending ? " · 待确认" : "");
      b.setAttribute("aria-pressed",String(active === s.key));
      b.onclick = () => show(s);
      tabs.append(b);
    }
    tabs.querySelector<HTMLElement>('[aria-pressed="true"]')?.scrollIntoView({block:"nearest",inline:"nearest"});
  }
  function show(s: Session) {
    if (host.room() !== s.room || sessions.get(s.key) !== s) return;
    active = s.key;
    last.set(s.room,s.key);
    for (const other of sessions.values()) other.el.hidden = other !== s;
    title.textContent = title.title = s.cwd;
    command.value = s.pending;
    preview.hidden = !s.pending;
    notice.hidden = true;
    if (!dialog.open) dialog.showModal();
    renderTabs();
    refit();
    if (!s.pending) s.term.focus();
    void pump(s);
  }

  function chooseTerminal(rows: Choice[], room: string): Promise<number | "new" | null> {
    return new Promise(resolve=>{
      const picker = document.createElement("dialog");
      picker.className = "hub-pty-picker";
      picker.setAttribute("aria-label","接回频道终端");
      const text = document.createElement("p");
      text.textContent = "选择本频道终端。接回后原窗口会断开，运行中的程序将保留。";
      picker.append(text);
      const choose = (label:string, value:number | "new" | null) => {
        const b = document.createElement("button");
        b.textContent = label;
        b.type = "button";
        b.onclick = () => { picker.close(); resolve(value); };
        picker.append(b);
      };
      for (const r of rows) {
        const local = roomSessions(room).some(s=>s.number===r.terminalId);
        choose((local ? "切换" : "接回") + "终端 " + r.terminalId + " · " + r.cwd,r.terminalId);
      }
      choose("+ 新建独立终端","new");
      choose("取消",null);
      picker.onclose = () => { picker.remove(); resolve(null); };
      document.body.append(picker);
      picker.showModal();
    });
  }

  new ResizeObserver(refit).observe(screen);
  dialog.querySelector<HTMLButtonElement>("[data-hide]")!.onclick = hide;
  dialog.oncancel = () => hide();
  dialog.querySelector<HTMLButtonElement>("[data-new]")!.onclick = () => void open("", "new");
  dialog.querySelector<HTMLButtonElement>("[data-resume]")!.onclick = () => void open("", "list");
  dialog.querySelector<HTMLButtonElement>("[data-end]")!.onclick = async () => {
    const s = sessions.get(active);
    if (!s || s.room !== host.room() || !window.confirm(`结束终端 ${s.number} 及其中运行的程序？\n${s.cwd}`)) return;
    try {
      const result = await host.call({action:"terminal",op:"close",roomId:s.room,session:s.key});
      if (result.ok !== true) throw new Error(String(result.error || "未确认关闭"));
      if (sessions.has(s.key)) forget(s);
    } catch (err) { if (sessions.has(s.key)) notify("结束终端失败 " + String(err)); }
  };
  dialog.querySelector<HTMLButtonElement>("[data-cancel]")!.onclick = () => {
    const s = sessions.get(active);
    if (s) { s.pending = ""; show(s); }
  };
  dialog.querySelector<HTMLButtonElement>("[data-run]")!.onclick = () => {
    const s = sessions.get(active);
    if (!s || s.room !== host.room() || !s.pending.startsWith("agy --prompt-interactive ")) return;
    if (/[\x00-\x1f\x7f]/.test(s.pending) || command.value !== s.pending) return;
    s.data += s.pending + "\r";
    s.pending = "";
    show(s);
  };

  async function open(initial = "", mode: "normal" | "new" | "list" = "normal"): Promise<boolean> {
    const id = host.room();
    if (opening || !id) return false;
    if (!(window as Window & {__HUB_STANDALONE__?:unknown}).__HUB_STANDALONE__ ||
        !["localhost","127.0.0.1"].includes(location.hostname)) {
      host.hint("交互终端仅在本机独立窗口提供。IDE 中可使用 Antigravity 原生 /swarm。", 5400);
      return false;
    }
    const existing = sessions.get(last.get(id) || "") || roomSessions(id)[0];
    if (!initial && mode === "normal" && existing) { show(existing); return true; }
    opening = true;
    let added: Session | undefined;
    try {
      const create = !!initial || mode === "new";
      const request = {action:"terminal",op:"open",roomId:id,cols:100,rows:28,newSession:create};
      let res = await host.call(mode === "list" ? {...request,op:"list"} : request);
      if (res.previousCwd) {
        const cwd = String(res.previousCwd);
        if (id !== host.room() || !window.confirm(`频道已改绑目录。确认结束原目录的 ${res.previousCount || 1} 个终端及运行中的程序？\n${cwd}`)) return false;
        const closed = await host.call({...request,closePreviousCwd:cwd});
        if (!closed.closedPrevious || id !== host.room()) return false;
        for (const s of roomSessions(id)) if (s.cwd === cwd) forget(s);
        res = await host.call(request);
      }
      if (res.canReconnect || (mode === "list" && Array.isArray(res.terminals))) {
        if (id !== host.room()) return false;
        if (create) throw new Error("后台未确认独立终端，请更新后台后重试。");
        const choices = Array.isArray(res.terminals) ? res.terminals as Choice[] : [];
        const chosen = await chooseTerminal(choices,id);
        if (chosen === null || id !== host.room()) return false;
        const local = roomSessions(id).find(s=>s.number===chosen);
        if (local) { show(local); return true; }
        res = await host.call(chosen === "new" ? {...request,newSession:true} : {...request,reconnect:true,terminalId:chosen});
      }
      if (!res.ok || !res.session || (create && res.resumed)) throw new Error(String(res.error || "无法启动独立终端，请确认后台已更新"));
      const key = String(res.session);
      if (host.room() !== id) {
        if (!res.resumed) await host.call({action:"terminal",op:"close",roomId:id,session:key});
        return false;
      }
      const term = new Terminal({cursorBlink:true, fontSize:14, scrollback:5000, allowProposedApi:false,
        fontFamily:'Consolas, "Microsoft YaHei UI", monospace', theme:{background:"#10151f",foreground:"#e7edf7"}});
      const fit = new FitAddon();
      term.loadAddon(fit);
      const el = document.createElement("div");
      screen.appendChild(el);
      const s: Session = {
        term,fit,el,key,room:id,number:Number(res.terminalId || 1),cwd:String(res.cwd),pending:initial,data:"",size:true,busy:false,
      };
      added = s;
      sessions.set(key,s);
      term.open(el);
      if (res.resumed) term.writeln("已接回原终端。程序可能仍在运行，先前的屏幕内容不会重放。");
      term.onData(text => {
        if (sessions.get(key) !== s || active !== key || s.room !== host.room() || s.pending) return;
        s.data += text;
        void pump(s);
      });
      term.onResize(() => {s.size = true;});
      show(s);
      return true;
    } catch (err) {
      if (added) forget(added);
      notify("终端启动失败  " + String(err));
      return false;
    } finally { opening = false; }
  }
  return {open};
}
