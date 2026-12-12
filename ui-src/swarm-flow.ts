import type { SwarmStateBundle, SwarmUiHost } from "./swarm-ui";
import { countOptions, MAX_SWARM_SEATS, swarmCapacity } from "./swarm-capacity";
import { button, el } from "./swarm-view-data";

export interface SwarmApproval {
  id: string; action: string; goal?: string; brief?: string; n?: number; tasks?: string[];
  acceptanceCriteria?: string; commander?: string; name?: string; names?: string[];
  vendor?: string; workspace?: string; cwd?: string; permMode?: string; createdAtMs?: number;
  model?: string; role?: string; forceDirect?: boolean; council?: boolean;
  reviewers?: string[]; warning?: string;
  targetBranch?: string; targetHead?: string; mergeMode?: string;
  entries?: Array<{name:string; branch:string; headSha:string; reviewer:string; reviewSeq:number;
    reviewTicket:number; unmergedCount:number; diffStat:string}>;
}

export function swarmAssignments(text: string, n: number, mode: string): string[] {
  if (!Number.isInteger(n) || n < 1 || n > MAX_SWARM_SEATS) throw new Error("请选择有效的实施人数。");
  if (mode === "meeting" || mode === "council") return [];
  const tasks = text.split(/\r?\n/).map(t => t.trim()).filter(Boolean);
  if (!tasks.length) return [];
  if (tasks.length !== n) throw new Error(`请填写 ${n} 行独立分工，当前有 ${tasks.length} 行。`);
  if (new Set(tasks.map(t => t.toLowerCase())).size !== n) throw new Error("分工有重复，请明确各自负责的范围。");
  return tasks;
}

function workspaceLabel(workspace?: string): string {
  if (workspace === "inherit") return "共用主目录，请避免同时改写同一文件";
  if (workspace === "share" || workspace === "branch") return "每人一份独立工作树，请检查磁盘空间";
  return workspace || "按当前蓝图";
}

export function swarmResultLabel(result: Record<string, unknown>, fallback: string): string {
  if (result.phase === "merged") return "已在本地合入 " + result.mergedCommits + " 个提交 · " +
    result.targetBranch + " · " + String(result.targetHead).slice(0,12) + "，未推送。";
  if (result.phase === "awaiting_approval") return "已提交审批，等待确认后派发。";
  if (result.queued) return "请求已排队，等待蜂群主节点处理，请勿重复提交。";
  if (result.phase === "council") return "三名只读代表已入场，提案和协商记录可在留言板查看。";
  if (result.phase === "meeting") return "已提交只读规划，收到有效分工后将按本频道的审批设置派单。";
  if (result.warning) return String(result.warning);
  if (result.launchStatus === "registered") return "成员已登记，等待启动。请在成员页核对状态。";
  if (result.launchStatus === "starting") return "成员启动中，请在成员页核对状态。";
  if (result.phase === "dispatched") return "分工已派发，请在成员页查看实际运行状态。";
  return fallback;
}

const byId = <T extends HTMLElement>(id: string) => document.getElementById(id) as T;

export class SwarmFlow {
  private state?: SwarmStateBundle;
  private epoch = 0;
  private busy = false;
  private merging?: SwarmApproval;
  private approvalsOpen = false;
  private approvalsDigest = "";
  private handled = new Set<string>();
  private readonly dialog = byId<HTMLDialogElement>("swarmFlowDialog");
  private readonly form = byId<HTMLFormElement>("swarmFlowForm");
  private readonly title = byId("swarmFlowTitle");
  private readonly room = byId("swarmFlowRoom");
  private readonly policy = byId("swarmFlowPolicyText");
  private readonly policyBtn = byId<HTMLButtonElement>("swarmFlowPolicyBtn");
  private readonly mode = byId<HTMLSelectElement>("swarmFlowMode");
  private readonly count = byId<HTMLSelectElement>("swarmFlowCount");
  private readonly plan = byId("swarmFlowPlan");
  private readonly goal = byId<HTMLTextAreaElement>("swarmFlowGoal");
  private readonly tasks = byId<HTMLTextAreaElement>("swarmFlowTasks");
  private readonly criteria = byId<HTMLTextAreaElement>("swarmFlowCriteria");
  private readonly submit = byId<HTMLButtonElement>("swarmFlowSubmit");
  private readonly message = byId("swarmFlowMessage");
  private readonly approvals = byId("swarmFlowApprovals");
  private readonly badge = byId<HTMLButtonElement>("swarmApprovalBtn");

  constructor(private host: SwarmUiHost) {
    byId("swarmKickoffBtn").onclick = () => this.open(false);
    this.badge.onclick = () => this.open(true);
    this.policyBtn.onclick = () => {
      if (this.busy || this.state?.roomId !== this.host.getRoomId()) return;
      this.dialog.close();
      this.host.openPolicySettings(this.approvalsOpen ? this.badge : byId("swarmKickoffBtn"));
    };
    byId("swarmFlowClose").onclick = () => this.dialog.close();
    countOptions(this.count, n => n + " 人");
    this.mode.onchange = this.count.onchange = () => { this.message.textContent = ""; this.describe(); };
    this.form.onsubmit = event => {
      event.preventDefault();
      if (this.busy || this.submit.disabled || !this.dialog.open || this.approvalsOpen) return;
      try {
        const goal = this.goal.value.trim();
        if (!goal) throw new Error("请填写本轮目标。");
        const mode = this.mode.value;
        const n = Number(this.count.value);
        const tasks = swarmAssignments(this.tasks.value, n, mode);
        const acceptanceCriteria = this.criteria.value.trim();
        void this.run({ action: mode === "native" ? "native_swarm" : "kickoff", goal, n, tasks,
          ...(mode === "native" ? {} : { forceDirect: mode === "direct" }), ...(mode === "council" ? { council: true } : {}), acceptanceCriteria });
      } catch (err) {
        this.message.textContent = String(err);
      }
    };
  }

  reset() {
    this.epoch++;
    this.state = undefined;
    this.merging = undefined;
    this.busy = false;
    this.handled.clear();
    this.dialog.close();
    this.form.reset();
    this.approvals.replaceChildren();
    this.approvalsDigest = "";
    this.badge.classList.add("hidden");
    byId("swarmKickoffBtn").textContent = "✦ 派群";
  }

  sync(state: SwarmStateBundle) {
    const initial = !this.state;
    this.state = state;
    if (initial) this.defaults();
    const status = state.council;
    const kickoff = byId("swarmKickoffBtn");
    const progress = status?.phase === "pending" ?
      [ "", "提案", "互评", "汇总" ][status.round] + " " + status.received + "/" + status.expected : "";
    kickoff.textContent = progress || (status?.phase === "failed" ? "协商失败 · 派群" : "✦ 派群");
    kickoff.title = status?.note || (progress ? "协商中 · " + status?.panel.join("、") : "选择分工方式和实施人数");
    const list = (state.pendingApprovals || []).filter(a => a.id && !this.handled.has(a.id));
    // The server consumes the approval before running Git. Keep the in-flight operation
    // visible through intermediate polls, including when the user closes this dialog.
    if (this.merging && !list.some(a => a.id === this.merging!.id)) list.unshift(this.merging);
    this.badge.classList.toggle("hidden", !list.length);
    this.badge.textContent = `待批 ${list.length}`;
    if (this.merging) {
      const entries = this.merging.entries || [];
      const done = entries.filter(e => state.members?.some(m =>
        m.name === e.name && m.reviewHead === e.headSha && m.reviewStatus === "merged")).length;
      this.badge.textContent = "合入中 " + done + "/" + entries.length;
      this.message.textContent = done ? "已合入 " + done + "/" + entries.length + " 席，正在核对结果…" :
        "正在复核回执和分支，按顺序执行本地操作。请勿重复提交。";
    }
    if (!this.dialog.open) return;
    this.describe();
    if (this.approvalsOpen) this.renderApprovals(list);
  }

  private defaults() {
    const bp = this.state?.blueprint?.effective;
    this.mode.value = bp?.kickoffMode === "meeting_then_spawn" && bp.planner?.enabled ? "meeting" : "direct";
    this.count.value = String(bp?.implementer?.count || 1);
  }

  private open(approvals: boolean) {
    if (this.busy) return this.host.showHint("上次请求仍在处理，请稍候。", 2600);
    if (!this.state || this.state.roomId !== this.host.getRoomId()) {
      this.host.showHint("正在读取本频道蜂群配置，请稍后再试。", 2600);
      void this.host.refreshRoom().catch(() => this.host.showHint("读取蜂群配置失败。", 3000));
      return;
    }
    if (!approvals && !this.goal.value && !this.tasks.value && !this.criteria.value) this.defaults();
    this.approvalsOpen = approvals;
    this.title.textContent = approvals ? "频道审批" : "派群";
    this.message.textContent = "";
    this.form.hidden = approvals;
    this.approvals.hidden = !approvals;
    this.dialog.showModal();
    this.sync(this.state);
    if (!approvals) this.goal.focus();
  }

  private describe() {
    const state = this.state;
    if (!state) return;
    const ctx = this.host.getRoomContext();
    this.room.textContent = [ctx.name, "指挥 " + (ctx.commander || "未设置"), ctx.cwd || "使用默认目录"].join("  ·  ");
    this.policyBtn.disabled = this.busy;
    const pending = this.approvalsOpen && state.pendingApprovals?.some(a => a.action !== "merge" && !this.handled.has(a.id));
    this.policy.textContent = ctx.confirm
      ? `本频道 · ${ctx.policyLabel}。可在审批设置中切换为自动批准。`
      : pending ? "新派单已启用自动批准。切换前的申请仍需手动处理，合入另行确认。"
        : "本频道 · 自动批准新派单。合入和推送另行确认。";
    if (this.approvalsOpen) return;
    const bp = state.blueprint?.effective;
    const canPlan = bp?.kickoffMode === "meeting_then_spawn" && !!bp.planner?.enabled;
    this.mode.options[0].disabled = !canPlan;
    if (!canPlan && this.mode.value === "meeting") this.mode.value = "direct";
    const councilOption = Array.from(this.mode.options).find(o => o.value === "council");
    if (councilOption) councilOption.disabled = !bp?.planner?.enabled;
    if (this.mode.value === "council" && !bp?.planner?.enabled) this.mode.value = "direct";
    const council = this.mode.value === "council";
    const native = this.mode.value === "native", meeting = this.mode.value === "meeting";
    const n = Number(this.count.value);
    byId("swarmFlowAssignments").hidden = meeting || council;
    this.tasks.placeholder = native ? "每人一行，写明负责的文件或模块" : "每人一行。例如 修复登录 [files] src/login.ts | src/form.ts";
    byId("swarmFlowTaskLabel").textContent = `逐人分工 · ${n} 行${native || n === 1 ? "（选填）" : "（留空按项目路径自动分片）"}`;
    const seats = swarmCapacity(state.members || [], this.host.getSeatLimit(), bp && {
      ...bp, kickoffMode: meeting ? "meeting_then_spawn" : "direct_spawn", implementer: { ...bp.implementer, count: n }
    });
    const reused = Math.max(0, seats.reviewers - seats.verifier);
    const fresh = council && seats.wanted ? Math.max(reused ? 0 : 1, Math.min(seats.wanted - reused, seats.available - 1 - n)) : seats.verifier;
    const approvedReviewers = reused + fresh;
    const needs = council ? Math.max(3, 1 + n + fresh) : seats.planner + n + seats.verifier;
    const blocked = !native && (!bp || needs > seats.available);
    const impl = bp?.implementer;
    this.plan.textContent = native
      ? "向 Antigravity 提交独立验收要求。外部成员和权限由 AG 管理，协同台无法强制隔离。"
      : [
        bp?.label || "当前蓝图",
        `拟安排 ${n} 名执行员，各成员分别消耗模型用量`,
        council && "三名只读代表先提案、互评，再由主持人汇总，释放两席",
        council && (ctx.confirm ? "分工和补位均需审批" : "按分工派单，执行遇阻时每片最多补位一次，需有空席"),
        meeting && (ctx.confirm ? "只读规划完成后需再批准分工" : "只读规划完成后自动派单"),
        impl && `${impl.vendor} · ${impl.permMode === "readonly_plan" ? "只读" : "按频道权限执行"} · ${workspaceLabel(impl.workspace)}`,
        "派单者不参加验收",
        seats.wanted ? `独立只读验收 ${approvedReviewers} 人${approvedReviewers < seats.wanted ? "，建议 " + seats.wanted + " 人" : ""}` : "未自动分配验收员，合入前须手动交验",
        `本次新增 ${needs} 席，剩余 ${seats.available} 席`,
        blocked ? (bp ? "席位不足，请减少人数或调整上限" : "未获取蓝图") : ""
      ].filter(Boolean).join(" · ");
    this.plan.classList.toggle("sw-flow-warning", blocked);
    for (const field of [this.mode, this.count, this.goal, this.tasks, this.criteria]) field.disabled = this.busy;
    this.submit.disabled = this.busy || blocked;
    this.submit.textContent = this.busy ? "正在提交…" : ctx.confirm ? "提交审批" :
      native ? "准备 AG 原生派群" : council ? "发起多人协商" : meeting ? "发起规划" : `派发给 ${n} 人`;
  }

  private mergeCard(card: HTMLElement, request: SwarmApproval) {
    const entries = request.entries || [];
    const commits = entries.reduce((sum,s) => sum + s.unmergedCount, 0);
    const op = request.mergeMode === "cherry-pick" ? "拣选" : "合入";
    card.append(el("strong","","本地" + op + " · " + entries.length + " 席 · " + commits + " 个提交"),
      el("p","","目标分支 " + request.targetBranch + " · " + request.targetHead?.slice(0,12)),
      el("div","sw-flow-meta",request.cwd));
    const list = el("ol","sw-merge-order");
    for (const entry of entries) {
      const row = el("li");
      row.append(el("strong","","@" + entry.name + " · " + entry.headSha.slice(0,12)),
        el("div","sw-flow-meta",entry.branch + "\n验收 @" + entry.reviewer + " · 交验 #" +
          entry.reviewTicket + " · 回执 #" + entry.reviewSeq));
      const files = el("details");
      files.append(el("summary","",entry.unmergedCount + " 个提交 · 查看文件变更"),
        el("pre","sw-flow-meta",entry.diffStat || "暂无变更摘要"));
      row.append(files);
      list.append(row);
    }
    card.append(list,el("p","sw-flow-warning","按上方顺序执行。遇到冲突会停止，已完成的操作会保留。只更新本地频道分支，保留各席工作树，不推送。"));
  }

  private renderApprovals(list: SwarmApproval[]) {
    const ctx = this.host.getRoomContext();
    const digest = JSON.stringify([list, this.busy, ctx.policyLabel]);
    if (this.approvalsDigest === digest) return;
    this.approvalsDigest = digest;
    this.approvals.replaceChildren();
    if (!list.length) this.approvals.append(el("p", "", "当前没有待批申请。"));
    const labels: Record<string, string> = {
      kickoff: "按蓝图派群", native_swarm: "AG 原生 /swarm", add: "添加成员", retry: "重试启动",
      merge: "合入工作树", review: "发起验收", turn: "成员本轮执行",
    };
    for (const request of list) {
      const card = el("article", "sw-flow-request");
      const merge = request.action === "merge";
      if (merge) {
        this.mergeCard(card,request);
      } else {
        const names = Array.isArray(request.names) ? request.names.join("、") : "";
        const native = request.action === "native_swarm";
        const meeting = request.action === "kickoff" && !request.forceDirect && !request.tasks?.length &&
          this.state?.blueprint?.effective?.kickoffMode === "meeting_then_spawn" && this.state?.blueprint?.effective?.planner?.enabled;
        const afterPlan = ctx.confirm ? "分工后再次审批" : "本次需确认，分工后自动派发";
        const actionLabel = request.council ? "三名代表只读协商 · " + afterPlan : meeting ? "只读规划 · " + afterPlan :
          request.action === "kickoff" ? "直接派单" : labels[request.action] || request.action;
        card.append(el("strong", "", [actionLabel, request.commander, request.createdAtMs ? new Date(request.createdAtMs).toLocaleString() : ""].filter(Boolean).join(" · ")));
        card.append(el("p", "", request.goal || request.brief || request.name || ""));
        const planner = meeting && this.state?.blueprint?.effective?.planner;
        const role = request.role === "verifier" ? "验收员" : request.role === "worker" ? "执行员" : request.role;
        const permission = request.permMode === "readonly_plan" ? "只读" : request.permMode === "full_access" ? "可写" : request.permMode;
        const bp = this.state?.blueprint?.effective;
        const target = request.council && bp ? [bp.planner, bp.implementer, bp.verifier?.enabled ? bp.verifier : bp.planner]
          .map(s => [s.vendor, s.model].filter(Boolean).join("/")).join(" · ") : native ? "由 AG 分配人员、权限和工作区" : planner ?
          ["本次仅启动只读规划", planner.vendor, planner.model, workspaceLabel(planner.workspace)].filter(Boolean).join(" · ") :
          [request.vendor, request.model, role, permission, workspaceLabel(request.workspace)].filter(Boolean).join(" · ");
        card.append(el("div", "sw-flow-meta", [target, request.cwd].filter(Boolean).join("\n")));
        const roster = native ? "建议 " + (request.n || 1) + " 人" : names || request.name || (request.n ? request.n + " 人" : "");
        if (roster) card.append(el("p", "", "预计成员 · " + roster));
        if (request.reviewers?.length) card.append(el("p", "", "验收员 · " + request.reviewers.join("、")));
        if (request.warning) card.append(el("p", "sw-flow-warning", request.warning));
        if (request.tasks?.length) {
          const tasks = el("ol");
          for (const task of request.tasks) tasks.append(el("li", "", task));
          card.append(tasks);
        } else if (!native && !meeting && !request.council && Number(request.n) > 1) {
          card.append(el("p", "", "按项目路径自动分片"));
        }
        if (request.acceptanceCriteria) card.append(el("p", "", "验收 · " + request.acceptanceCriteria));
      }
      const actions = el("footer");
      for (const action of ["reject", "approve"]) {
        const approve = action === "approve";
        const label = merge ? (request.mergeMode === "cherry-pick" ? "确认本地拣选" : "确认本地合入") : "批准";
        const control = button(approve ? label : "拒绝", "icon-btn compact-btn" + (approve ? " primary" : ""));
        control.disabled = this.busy || (approve && merge && (!request.entries?.length || !request.targetHead || !request.targetBranch));
        control.onclick = () => {
          if (this.approvals.contains(control) && this.dialog.open && !this.handled.has(request.id)) {
            void this.run({ action, approvalId: request.id });
          }
        };
        actions.append(control);
      }
      card.append(actions);
      this.approvals.append(card);
    }
  }

  private async run(args: Record<string, unknown>) {
    const epoch = this.epoch;
    const roomId = this.host.getRoomId();
    const current = () => epoch === this.epoch && roomId === this.host.getRoomId();
    const approval = String(args.approvalId || "");
    const request = this.state?.pendingApprovals?.find(a => a.id === approval);
    if (this.busy || this.state?.roomId !== roomId || (approval && (!request || this.handled.has(approval)))) return;
    this.busy = true;
    this.merging = request?.action === "merge" && args.action === "approve" ? request : undefined;
    this.message.textContent = "";
    this.sync(this.state);
    try {
      const result = await this.host.callTool("hub_swarm", { ...args, roomId });
      if (!current()) return;
      if (result.ok !== true) throw new Error(String(result.error ||
        (result.launchErrors && "启动失败 " + JSON.stringify(result.launchErrors)) || "后台未确认请求，请核对成员状态。"));
      if (approval) this.handled.add(approval);
      let message: string;
      if (result.deliverViaIdeHost || result.terminalCommand) {
        try {
          message = await this.host.deliverNative(result, roomId);
        } catch (err) {
          if (current() && request?.action === "native_swarm") {
            this.mode.value = "native";
            this.count.value = String(request.n || 1);
            this.goal.value = request.goal || "";
            this.tasks.value = (request.tasks || []).join("\n");
            this.criteria.value = request.acceptanceCriteria || "";
          }
          throw err;
        }
      } else {
        message = swarmResultLabel(result, args.action === "reject" ? "已拒绝本次申请。" : "请求已受理，请查看成员状态。");
      }
      if (!current()) return;
      if (!approval) {
        this.form.reset();
        this.defaults();
      }
      this.dialog.close();
      this.host.showHint(message, 4600);
    } catch (err) {
      if (!current()) return;
      const message = "处理失败 · " + String(err);
      if (this.dialog.open) this.message.textContent = message;
      else this.host.showHint(message, 5000);
    } finally {
      if (current() && this.state) {
        this.busy = false;
        this.merging = undefined;
        this.sync(this.state);
        try { await this.host.refreshRoom(); }
        catch { if (current()) this.host.showHint("状态刷新失败，请刷新频道核对结果。", 3500); }
      }
    }
  }
}
