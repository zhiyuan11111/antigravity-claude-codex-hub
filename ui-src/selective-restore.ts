import type { GitPanelHost } from "./git-panel";

type Checkpoint = { id: string; label: string; branch: string; msgSeq: number; createdAtMs: number };
type Change = { path: string; status: string; added: number; deleted: number };

export function openSelectiveRestore(host: GitPanelHost, current: () => boolean): void {
  const roomId = host.getRoomId();
  function el<K extends keyof HTMLElementTagNameMap>(parent: HTMLElement, tag: K, cls: string, text = "") {
    const element = document.createElement(tag);
    element.className = cls;
    element.textContent = text;
    parent.appendChild(element);
    return element;
  }
  const modal = el(document.body, "dialog", "hub-forge");
  modal.setAttribute("aria-label", "选择性恢复文件");
  const top = el(modal, "div", "forge-tools forge-top");
  el(top, "strong", "", "从时光机恢复单个文件");
  const close = el(top, "button", "sw-control", "关闭");
  const body = el(modal, "div", "forge-body");
  const nav = el(body, "div", "forge-stack forge-nav");
  const detail = el(body, "div", "forge-stack forge-detail");
  const status = el(modal, "div", "forge-status forge-note");
  status.setAttribute("role", "status");
  let busy = false, closed = false;

  function button(parent: HTMLElement, label: string, action: () => void, cls = "forge-row") {
    const node = el(parent, "button", cls, label);
    node.type = "button";
    node.onclick = () => { if (!busy && !closed) action(); };
    return node;
  }
  async function rpc(operation: string, args: Record<string, unknown>, callback: (res: Record<string, unknown>) => void) {
    if (busy || closed) return;
    const check = () => {
      if (!current() || roomId !== host.getRoomId() || closed) throw new Error("频道发生变化，请关闭后重新打开。");
    };
    body.inert = busy = true;
    status.className = "forge-status forge-note";
    status.textContent = operation === "apply" ? "核对版本、保存安全备份并还原…" : "读取快照与工作区状态…";
    try {
      check();
      const res = await host.callTool("collab_set_pipeline", { action:"selective_restore", roomId, operation, ...args });
      check();
      if (res.ok !== true) throw new Error(String(res.error || "服务端未确认操作结果。"));
      status.textContent = "仅恢复选定的工作区文件，保持暂存区、其他文件和对话不变。";
      callback(res);
    } catch (error) {
      status.textContent = String(error);
      status.className = "forge-status forge-error";
    } finally {
      body.inert = busy = false;
    }
  }
  function preview(checkpointId: string, path: string) {
    detail.replaceChildren();
    void rpc("preview", { checkpointId, path }, result => {
      if (!result.preview || !result.token || !result.diff || result.path !== path) throw new Error("未获得完整差异。");
      const verb = result.remove ? "移除" : "恢复";
      el(detail, "strong", "forge-label", verb + " · " + path);
      el(detail, "div", "forge-note", "当前工作区 → " + result.branch + " · " + result.label +
        "。确认后先保存工作区备份，验证通过才会写入。");
      el(detail, "pre", "forge-log", String(result.diff));
      const actions = el(detail, "div", "forge-tools");
      button(actions, "返回文件清单", () => files(checkpointId), "sw-control");
      const apply = button(actions, "确认备份并" + verb + "此文件", () => {
        apply.disabled = true;
        void rpc("apply", { checkpointId, path, token: result.token }, saved => {
          if (!saved.backupId || saved.preview !== false) throw new Error("未确认恢复或备份结果，请检查工作区。");
          detail.replaceChildren();
          el(detail, "strong", "forge-label", "已" + verb + " · " + path);
          el(detail, "div", "forge-note", "工作区备份 " + saved.backupId + " 已登记到时光机。");
          button(detail, "重新加载快照", list);
        });
      }, "sw-control");
    });
  }
  function files(checkpointId: string) {
    detail.replaceChildren();
    void rpc("files", { checkpointId }, result => {
      const rows = result.files as Change[];
      el(detail, "strong", "forge-label", "还原后的净变化 · " + rows.length + " 项");
      el(detail, "div", "forge-note", "选择一项查看完整差异。支持不超过 1 MiB 的 UTF-8 普通文本文件。");
      for (const row of rows) {
        const op = row.status === "D" ? "移除" : row.status === "A" ? "重建" : "还原";
        button(detail, op + " · " + row.path + "   +" + row.added + "  −" + row.deleted,
          () => preview(checkpointId, row.path));
      }
    });
  }
  function list() {
    void rpc("list", {}, result => {
      nav.replaceChildren();
      detail.replaceChildren();
      el(nav, "strong", "forge-label", "最近快照");
      const items = result.checkpoints as Checkpoint[];
      el(detail, "div", "forge-note", items.length ? "先选择与当前工作区和分支一致的快照。" : "当前频道暂无快照。");
      for (const cp of items) {
        const node = button(nav, cp.branch + " · #" + cp.msgSeq + " " + cp.label + "\n" +
          new Date(cp.createdAtMs).toLocaleString(), () => {
          nav.querySelectorAll("button").forEach(b => b.classList.toggle("active", b === node));
          files(cp.id);
        });
      }
    });
  }
  close.onclick = () => { if (!busy) modal.close(); };
  modal.onclose = () => { closed = true; modal.remove(); };
  modal.oncancel = e => { if (busy) e.preventDefault(); };
  modal.showModal();
  list();
}
