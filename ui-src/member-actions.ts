import type { SwarmMember, SwarmStateBundle, SwarmUiHost } from "./swarm-ui";
import { el, button, records } from "./swarm-view-data";

const moved: Record<string,string> = {
  awaiting_approval:"等待审批", queued:"排队中", approved:"已批准", dispatched:"已转交", failed:"补位失败", rejected:"已拒绝"
};

export function memberActions(host: SwarmUiHost, state: SwarmStateBundle, member: SwarmMember,
                              actions: HTMLElement, detail: HTMLElement, alive: () => boolean) {
  const {roomId, name} = member;
  if (member.ownedFiles?.length) {
    const list = el("details","sw-member-log");
    list.append(el("summary","","独占文件或目录 · " + member.ownedFiles.length));
    for (const path of member.ownedFiles) list.append(el("p","sw-member-path",path));
    detail.append(list);
  }
  for (const conflict of state.fileConflicts || []) {
    if (conflict.members.includes(name)) detail.append(el("p","sw-member-warning",
      "文件归属冲突 · " + conflict.path + " · " + conflict.members.join("、")));
  }
  const council = state.council;
  const transfer = council?.replacements?.find(item => item.from === name);
  if (transfer) detail.append(el("p","sw-member-info",
    [moved[transfer.phase] || transfer.phase, transfer.to, transfer.note].filter(Boolean).join(" · ")));
  if (!state.swarmEnabled || state.swarmDone || !["worker","verifier"].includes(member.role)) return;
  const current = () => alive() && host.getRoomId() === roomId;
  const chat = button("私聊");
  chat.dataset.rosterControl = "private";
  chat.onclick = () => { if (current()) openDialog(host, member, false, current); };
  actions.append(chat);
  if (council?.workers?.includes(name) && member.state !== "working" && !transfer &&
      !["in_review","approved","merged","superseded"].includes(member.reviewStatus || "")) {
    const move = button("重新指派");
    move.dataset.rosterControl = "reassign";
    move.onclick = () => { if (current()) openDialog(host, member, true, current); };
    actions.append(move);
  }
}

function openDialog(host: SwarmUiHost, member: SwarmMember, move: boolean, alive: () => boolean) {
  const {roomId, name} = member;
  const dialog = el("dialog", "sw-direct-dialog");
  const title = (move ? "重新指派" : "私聊") + " · " + name;
  dialog.setAttribute("aria-label",title);
  const head = el("header");
  const close = button("关闭");
  close.onclick = () => dialog.close();
  head.append(el("strong","",title), close);
  const help = el("p","sw-member-info",move ?
    "按原有职责和权限新增一名替补，保留原工作区。每个分片限一次，需要一个空席。" :
    "只读答疑，成员空闲时回复。对话不发到共享看板。请求会发送给该成员所用的模型。");
  const feed = el("div","sw-direct-feed");
  const input = el("textarea");
  input.rows = 3;
  input.maxLength = move ? 1000 : 12000;
  input.placeholder = move ? "写明已完成的工作、剩余任务与交接要求" : "写下想问的问题";
  input.setAttribute("aria-label",input.placeholder);
  const status = el("div","sw-member-info");
  status.setAttribute("role","status");
  const send = button(move ? "确认重新指派" : "发送私聊", "sw-control primary");
  const foot = el("footer");
  foot.append(status,send);
  dialog.append(head,help,feed,input,foot);
  document.body.append(dialog);
  let busy = false;
  let latest = 0;
  let loading = false;
  let digest = "";
  const current = () => dialog.open && alive();
  const request = async (args:Record<string,unknown>) => {
    const result = await host.callTool("hub_swarm",{...args,roomId,name});
    if (result.ok !== true) throw new Error(String(result.error || "操作未成功，请重试。"));
    return result;
  };
  const refresh = async () => {
    const id = ++latest;
    loading = true;
    try {
      const result = await request({action:"private_history"});
      if (!current() || id !== latest) return;
      const messages = records(result.messages);
      const next = JSON.stringify(messages);
      if (digest === next) return;
      digest = next;
      const bottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 40;
      feed.replaceChildren();
      if (!messages.length) feed.append(el("p","sw-empty","暂无私聊记录。"));
      for (const item of messages) {
        const stamp = new Date(Number(item.createdAtMs)).toLocaleTimeString();
        const reply = item.reply || item.error || (item.status === "running" ? "正在回答…" : "等待成员空闲…");
        feed.append(el("small","","我 · " + stamp), el("p","sw-direct-sent",String(item.request || "")),
                    el("small","",name), el("p",item.error ? "sw-member-warning" : "",String(reply)));
      }
      if (bottom) feed.scrollTop = feed.scrollHeight;
    } catch (err) {
      if (current() && id === latest) status.textContent = "读取失败 · " + String(err);
    } finally {
      if (id === latest) loading = false;
    }
  };
  send.onclick = async () => {
    const text = input.value.trim();
    if (!current() || busy || !text) return;
    busy = input.disabled = send.disabled = true;
    try {
      const result = await request(move ? {action:"reassign",brief:text} : {action:"private",text});
      if (!current()) return;
      if (move) {
        dialog.close();
        host.showHint(result.phase === "awaiting_approval" ? "补位申请等待审批。" : "已提交转交，请核对新成员状态。",3800);
        void host.refreshRoom().catch(() => host.showHint("成员刷新失败。",2800));
      } else {
        input.value = "";
        status.textContent = "已提交";
        await refresh();
      }
    } catch (err) {
      if (current()) status.textContent = "发送失败 · " + String(err);
    } finally {
      busy = input.disabled = send.disabled = false;
      if (current()) input.focus();
    }
  };
  if (member.reviewStatus === "superseded") {
    input.hidden = true;
    foot.hidden = true;
  }
  dialog.showModal();
  input.focus();
  if (move) feed.append(el("p","",member.brief || "原分工"));
  else void refresh();
  const watch = window.setInterval(() => {
    if (!current()) dialog.close();
    else if (!move && !busy && !loading) void refresh();
  }, 1800);
  dialog.onclose = () => { window.clearInterval(watch); dialog.remove(); };
}
