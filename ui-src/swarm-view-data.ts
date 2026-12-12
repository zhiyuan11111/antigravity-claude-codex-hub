import { PERSONA_ASSETS, type PersonaKey } from "./personas";
import type { SwarmBoardPost, SwarmMember } from "./swarm-ui";

export function el<K extends keyof HTMLElementTagNameMap>(tag: K, className = "", text?: string): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

export function button(text: string, className = "sw-control"): HTMLButtonElement {
  const node = el("button", className, text);
  node.type = "button";
  return node;
}

export function svg<K extends keyof SVGElementTagNameMap>(
  tag: K, attributes: Record<string, string | number> = {},
): SVGElementTagNameMap[K] {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, String(value));
  return node;
}

export function personaFor(name: string, vendor?: string): PersonaKey {
  if (vendor === "antigravity" || vendor === "claude" || vendor === "codex") return vendor;
  if (/^(?:claude|cl)(?:[-_]|$)/i.test(name)) return "claude";
  if (/^(?:codex|cx)(?:[-_]|$)/i.test(name)) return "codex";
  return "antigravity";
}

const glyphs: Record<PersonaKey, string> = {
  antigravity: "M12 2l2.6 7.4L22 12l-7.4 2.6L12 22l-2.6-7.4L2 12l7.4-2.6Z",
  claude: "M12 2v20M2 12h20M4.9 4.9l14.2 14.2m0-14.2L4.9 19.1M8.2 2.8l7.6 18.4m5.4-13-18.4 7.6",
  codex: "m4 6 6 6-6 6m8 0h8",
};

function glyph(vendor: PersonaKey) {
  return svg("path", { d: glyphs[vendor], fill: "none", stroke: "currentColor", "stroke-width": 1.65,
    "stroke-linecap": "round", "stroke-linejoin": "round" });
}

export function avatar(name: string, vendor?: string): HTMLElement {
  const persona = personaFor(name, vendor);
  const wrap = el("span", "sw-avatar");
  wrap.dataset.persona = persona;
  wrap.setAttribute("aria-hidden", "true");
  const photo = el("img", "sw-avatar-photo");
  photo.src = PERSONA_ASSETS[persona].avatar;
  photo.alt = "";
  const logo = svg("svg", { viewBox: "0 0 24 24", class: "sw-avatar-vector", focusable: "false" });
  logo.append(glyph(persona));
  wrap.append(photo, logo);
  return wrap;
}

let avatarClipIndex = 0;
export function graphAvatar(name: string, vendor: string | undefined, x: number, y: number, size: number): SVGGElement {
  const persona = personaFor(name, vendor);
  const wrap = svg("g", { class: "sw-graph-avatar", "data-persona": persona, transform: "translate(" + x + " " + y + ")", "aria-hidden": "true" });
  const r = size * 0.24;
  const clipId = "sw-avatar-clip-" + ++avatarClipIndex;
  const clip = svg("clipPath", { id: clipId });
  clip.append(svg("rect", { width: size, height: size, rx: r }));
  const tile = svg("rect", { width: size, height: size, rx: r, class: "sw-graph-avatar-tile" });
  const photo = svg("image", { href: PERSONA_ASSETS[persona].avatar, width: size, height: size,
    preserveAspectRatio: "xMidYMid slice", "clip-path": "url(#" + clipId + ")", class: "sw-avatar-photo" });
  const inset = size * 0.21;
  const logo = svg("g", { class: "sw-avatar-vector",
    transform: "translate(" + inset + " " + inset + ") scale(" + (size - 2 * inset) / 24 + ")" });
  logo.append(glyph(persona));
  wrap.append(clip, tile, photo, logo);
  return wrap;
}

export function summaryText(text: string): string {
  return text.replace(/\[done\]/gi, "").replace(/[*\x60]/g, "").replace(/\s+/g, " ").trim();
}

const timeFormat = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});

export function postTime(post: SwarmBoardPost): string {
  return post.tsMs > 0 ? timeFormat.format(post.tsMs) : "";
}

export function elapsed(ms: number): string {
  const seconds = Math.max(0, Math.floor(ms / 1000));
  if (seconds < 60) return seconds + "s";
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor(seconds / 60) % 60;
  return (hours ? hours + "h" + String(minutes).padStart(2, "0") : minutes) + "m" +
    String(seconds % 60).padStart(2, "0") + "s";
}

export type WorkState = "done" | "active" | "queued" | "blocked" | "review" | "failed";
export const stateLabels: Record<WorkState, string> = {
  done: "已完成", active: "进行中", queued: "排队中", blocked: "已阻塞", review: "待验收", failed: "失败",
};
export const roleLabels: Record<string, string> = {
  coordinator: "总指挥", worker: "执行成员", verifier: "验收员", narrator: "叙事员", monitor: "巡检员",
};

export interface Workstream {
  id: string;
  title: string;
  note: string;
  owners: string[];
  refs: number[];
  reviewedAt?: number;
  state: WorkState;
  done: number;
  total: number;
}

export interface SwarmThread {
  id: string;
  title: string;
  subtitle: string;
  work: Workstream[];
}

export function record(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

export function records(value: unknown): Record<string, unknown>[] {
  return Array.isArray(value) ? value.map(record) : [];
}

const workState = (state: unknown): WorkState => {
  switch (state) {
    case "done": case "active": case "blocked": case "review": case "failed": return state;
    default: return "queued";
  }
};

function count(value: unknown, fallback: number): number {
  const n = Number(value);
  return Number.isSafeInteger(n) && n >= 0 ? n : fallback;
}

function streamFrom(raw: Record<string, unknown>, index: number): Workstream {
  const short = record(raw.short);
  const progress = record(raw.progress);
  const state = workState(raw.state);
  const total = count(progress.total, 1);
  const done = state === "done" ? total : Math.min(total, count(progress.done, 0));
  return {
    id: String(raw.id || "work-" + index),
    title: String(short.title || raw.title || "工作流"),
    note: String(short.line || raw.note || ""),
    owners: Array.isArray(raw.owners) ? [...new Set(raw.owners.map(String).filter(Boolean))] : [],
    refs: records(raw.refs).map(r => count(r.seq, 0)).filter(n => n > 0),
    state, done, total,
  };
}

export function threadsFrom(
  view: Record<string, unknown>, members: SwarmMember[], posts: SwarmBoardPost[],
): SwarmThread[] {
  const work = records(view.workstreams).map(streamFrom);
  if (!work.length) {
    const completed = new Set(posts.filter(p => p.isDone).map(p => p.author));
    const assigned = new Set(members.map(m => m.reviewer).filter(Boolean));
    for (const m of members) {
      if (m.role !== "worker" && m.role !== "verifier") continue;
      if (m.reviewStatus === "superseded" || (m.role === "verifier" && assigned.has(m.name))) continue;
      if (m.state === "killed" && !completed.has(m.name) && !m.lastPostSeq) continue;
      work.push(streamFrom({
        id: m.name, title: m.name, note: m.brief, owners: [m.name],
        state: completed.has(m.name) ? "done" : hasMemberWarning(m) ? "blocked" : m.state === "working" ? "active" : "queued",
      }, work.length));
    }
  }
  // A delivery or narrator summary cannot replace the assigned verifier's signed result.
  for (const item of work) {
    const owners = new Set(item.owners.map(o => o.replace(/^@/, "").toLowerCase()));
    const reviewed = members.filter(m => m.role === "worker" && m.reviewStatus && m.reviewStatus !== "none" &&
      (owners.has(m.name) || (!!m.groupName && owners.has(m.groupName))));
    if (!reviewed.length) continue;
    const passed = reviewed.every(m => m.reviewStatus === "approved" || m.reviewStatus === "merged");
    item.reviewedAt = passed ? Math.max(...reviewed.map(m => m.reviewSeq || 0)) : 0;
    if (passed) {
      item.state = "done";
      item.done = item.total;
    } else {
      item.done = Math.min(item.done, Math.max(0, item.total - 1));
      if (reviewed.some(m => m.state === "working")) item.state = "active";
      else if (reviewed.some(m => ["changes_requested","blocked","superseded"].includes(m.reviewStatus!) ||
               m.state === "killed" || hasMemberWarning(m))) item.state = "blocked";
      else if (reviewed.some(m => m.reviewStatus === "in_review") || item.state === "done") item.state = "review";
    }
  }
  const byId = new Map(work.map(item => [item.id, item]));
  const used = new Set<string>();
  const threads = records(view.threads).map((raw, i): SwarmThread => {
    const items = Array.isArray(raw.workstreams) ? raw.workstreams.flatMap(id => {
      const item = byId.get(String(id));
      if (!item || used.has(item.id)) return [];
      used.add(item.id);
      return [item];
    }) : [];
    if (!items.length && (raw.state || raw.progress)) items.push(streamFrom(raw, i));
    return {
      id: String(raw.id || "thread-" + i),
      title: String(raw.title || "工作线程"),
      subtitle: String(raw.goal || raw.now || ""),
      work: items,
    };
  });

  const ownerGroups = new Map(members.map(m => [m.name, m.groupName]));
  const grouped = new Map<string, Workstream[]>();
  for (const item of work) {
    if (used.has(item.id)) continue;
    const key = threads.length ? "其他工作流" : ownerGroups.get(item.owners[0]) || item.owners[0] || "其他工作流";
    const bucket = grouped.get(key) ?? [];
    bucket.push(item);
    grouped.set(key, bucket);
  }
  for (const [key, items] of grouped) {
    threads.push({ id: "fallback-" + key, title: key, subtitle: items.length === 1 ? items[0].note : "", work: items });
  }
  return threads;
}

export function workTotals(work: Workstream[]): { done: number; total: number; state: WorkState } {
  const done = work.reduce((sum, item) => sum + item.done, 0);
  const total = work.reduce((sum, item) => sum + item.total, 0);
  if (total > 0 && done === total) return { done, total, state: "done" };
  const priority = (["failed", "blocked", "active", "review"] as const).find(state => work.some(item => item.state === state));
  const state = priority ?? (done > 0 ? "active" : "queued");
  return { done, total, state };
}

export function swarmWorking(members: SwarmMember[]): SwarmMember[] {
  return members.filter(m => m.state === "working" && ["worker", "verifier", "narrator", "monitor"].includes(m.role));
}

const MONTH_MAP: Record<string, number> = {
  jan: 1, january: 1, feb: 2, february: 2, mar: 3, march: 3, apr: 4, april: 4,
  may: 5, jun: 6, june: 6, jul: 7, july: 7, aug: 8, august: 8,
  sep: 9, sept: 9, september: 9, oct: 10, october: 10, nov: 11, november: 11, dec: 12, december: 12,
};

function tzWallParts(ms: number, timeZone?: string): { y: number; m: number; d: number; h: number; min: number } | null {
  try {
    const fmt = new Intl.DateTimeFormat("en-US", {
      ...(timeZone ? { timeZone } : {}),
      year: "numeric", month: "numeric", day: "numeric",
      hour: "numeric", minute: "numeric", hourCycle: "h23",
    });
    const out: Record<string, number> = {};
    for (const part of fmt.formatToParts(new Date(ms))) {
      if (part.type !== "literal") out[part.type] = Number(part.value);
    }
    if (!out.year || !out.month || !out.day) return null;
    return { y: out.year, m: out.month, d: out.day, h: (out.hour || 0) % 24, min: out.minute || 0 };
  } catch {
    return null;
  }
}

function wallPartsToUtcMs(y: number, m: number, d: number, h: number, min: number, timeZone?: string): number | null {
  let guess = Date.UTC(y, m - 1, d, h, min, 0, 0);
  for (let i = 0; i < 2; i++) {
    const got = tzWallParts(guess, timeZone);
    if (!got) return null;
    const desired = Date.UTC(y, m - 1, d, h, min, 0, 0);
    const actual = Date.UTC(got.y, got.m - 1, got.d, got.h, got.min, 0, 0);
    const diff = desired - actual;
    if (diff === 0) break;
    guess += diff;
  }
  return guess;
}

export function isWarningExpired(msg: string, updatedAtMs?: number, nowMs = Date.now()): boolean {
  const text = String(msg || "").trim();
  if (!text) return true;
  const anchorMs = updatedAtMs && updatedAtMs > 0 ? updatedAtMs : 0;

  // 1) Explicit reset clock time, e.g. "resets 1:40pm (America/New_York)" or "resets Dec 10, 1:40pm (UTC)"
  const resetMatch = text.match(
    /\bresets?\s+(?:at\s+)?(?:([A-Za-z]{3,9})\s+(\d{1,2})(?:,|\s+at)?\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?(?:\s*\(([^)]+)\))?/i,
  );
  if (resetMatch) {
    const monRaw = resetMatch[1]?.toLowerCase();
    const dayRaw = resetMatch[2] ? Number(resetMatch[2]) : 0;
    let hour = Number(resetMatch[3]);
    const minute = resetMatch[4] ? Number(resetMatch[4]) : 0;
    const ampm = resetMatch[5]?.toLowerCase();
    const tzRaw = resetMatch[6]?.trim() || undefined;
    if (ampm === "pm" && hour < 12) hour += 12;
    else if (ampm === "am" && hour === 12) hour = 0;
    if (hour >= 0 && hour <= 23 && minute >= 0 && minute <= 59) {
      const tz = tzRaw && tzWallParts(nowMs, tzRaw) ? tzRaw : undefined;
      const baseMs = anchorMs || nowMs;
      const base = tzWallParts(baseMs, tz);
      if (base) {
        let tY = base.y;
        let tM = base.m;
        let tD = base.d;
        if (monRaw && MONTH_MAP[monRaw] && dayRaw >= 1 && dayRaw <= 31) {
          tM = MONTH_MAP[monRaw];
          tD = dayRaw;
          if (tM < base.m - 6) tY += 1;
        } else if (hour * 60 + minute <= base.h * 60 + base.min && anchorMs > 0) {
          const nextDay = new Date(Date.UTC(tY, tM - 1, tD + 1));
          tY = nextDay.getUTCFullYear();
          tM = nextDay.getUTCMonth() + 1;
          tD = nextDay.getUTCDate();
        }
        const resetUtc = wallPartsToUtcMs(tY, tM, tD, hour, minute, tz);
        if (resetUtc !== null && nowMs >= resetUtc + 60_000) return true;
      }
    }
  }

  // 2) Relative duration, e.g. "try again in 45 minutes" or "resets in 2h 15m"
  if (anchorMs > 0) {
    const rel = text.match(
      /\b(?:resets?|try again|retry|wait)\s+in\s+(?:(\d+)\s*h(?:ours?|rs?)?\s*)?(?:(\d+)\s*m(?:in(?:ute)?s?)?\s*)?(?:(\d+)\s*s(?:ec(?:ond)?s?)?)?/i,
    );
    if (rel && (rel[1] || rel[2] || rel[3])) {
      const durMs = ((Number(rel[1] || 0) * 3600) + (Number(rel[2] || 0) * 60) + Number(rel[3] || 0)) * 1000;
      if (durMs > 0 && nowMs >= anchorMs + durMs + 60_000) return true;
    }
    // 3) Fallback 5-hour TTL for generic quota / rate-limit errors without parseable timestamp
    if (/5-hour limit|rate[\s_-]?limit|quota|429|too many requests|usage limit/i.test(text) && nowMs - anchorMs >= 5 * 3600 * 1000) {
      return true;
    }
  }
  return false;
}

export function hasMemberWarning(m: SwarmMember, nowMs = Date.now()): boolean {
  if (m.state === "killed") return false;
  const msg = String(m.quotaError || m.lastError || "").trim();
  if (!msg) return false;
  if (m.state !== "working" && isWarningExpired(msg, m.updatedAtMs, nowMs)) return false;
  return true;
}

export function earliestStart(members: SwarmMember[]): number {
  return members.reduce((start, m) => m.activeStartedMs > 0 && (!start || m.activeStartedMs < start) ? m.activeStartedMs : start, 0);
}
