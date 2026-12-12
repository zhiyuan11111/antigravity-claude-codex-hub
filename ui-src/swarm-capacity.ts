import type { SwarmBlueprint, SwarmMember } from "./swarm-ui";

export const DEFAULT_SWARM_SEATS = 32;
export const MAX_SWARM_SEATS = 64;

export function seatLimit(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value)
    ? Math.max(1, Math.min(MAX_SWARM_SEATS, Math.floor(value))) : DEFAULT_SWARM_SEATS;
}

export function occupiesSeat(role: string): boolean {
  return role === "worker" || role === "verifier";
}

// Keep the occupancy and reuse rules aligned with add_workers and kickoff_default_swarm.
export function swarmCapacity(members: SwarmMember[], limit: number, bp?: SwarmBlueprint) {
  const seated = members.filter(m => m.state !== "killed" && occupiesSeat(m.role));
  const used = seated.length;
  const available = Math.max(0, limit - used);
  const hasPlanner = seated.some(m => m.role === "worker" && m.permMode === "readonly_plan" &&
    (m.name === "planner" || m.name.startsWith("planner-")));
  const planner = bp?.kickoffMode === "meeting_then_spawn" && bp.planner?.enabled && !hasPlanner ? 1 : 0;
  const count = bp?.implementer?.count || 0;
  const wanted = bp?.verifier?.enabled ? Math.ceil(count / 4) : 0;
  const reused = Math.min(wanted, seated.filter(m => m.role === "verifier").length);
  const minimum = wanted && !reused ? 1 : 0;
  const verifier = Math.max(minimum, Math.min(wanted - reused, available - planner - count));
  const implementers = Math.max(0, available - planner - minimum);
  const required = used + planner + verifier + count;
  return { used, limit, available, planner, verifier, implementers, required, reviewers: reused + verifier, wanted };
}

export function countOptions(select: HTMLSelectElement, format: (n: number) => string): void {
  if (select.options.length === MAX_SWARM_SEATS) return;
  const previous = select.value || "1";
  select.replaceChildren(...Array.from({ length: MAX_SWARM_SEATS }, (_, i) => new Option(format(i + 1), String(i + 1))));
  select.value = previous;
}

export function batchTasks(text: string, count: number): string[] {
  if (count <= 1 || !text.trim()) return [];
  const tasks = text.split(/\r?\n/).map(t => t.trim()).filter(Boolean);
  if (tasks.length !== count) throw new Error(`已选 ${count} 人，请填写 ${count} 行独立分工（当前 ${tasks.length} 行）。`);
  if (new Set(tasks.map(t => t.toLowerCase())).size !== count) throw new Error("分工有重复，请明确各自负责的范围。");
  return tasks;
}
