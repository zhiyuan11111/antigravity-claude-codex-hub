import type { SwarmBoardPost, SwarmMember } from "./swarm-ui";
import { button, el, graphAvatar, svg, workTotals, type SwarmThread, type Workstream } from "./swarm-view-data";

type GraphMode = "hive" | "mentions";
type Point = { x: number; y: number };
type GraphLayout = { narrow: boolean; width: number };

const narrowWidth = 540;
const resizeStep = 6;
const narrowNameSize = 12;
const narrowOwnerSize = 10;

interface GraphData {
  members: SwarmMember[];
  posts: SwarmBoardPost[];
  threads: SwarmThread[];
  head: number;
}

function quietButton(symbol: string, label: string) {
  const b = button(symbol, "sw-control sw-graph-key");
  b.title = label;
  b.setAttribute("aria-label", label);
  return b;
}

function check(label: string, name: string) {
  const wrap = el("label", "sw-graph-check");
  const input = el("input");
  input.type = "checkbox";
  input.name = name;
  wrap.append(input, el("span", "", label));
  return { wrap, input };
}

function timelineSpan(posts: SwarmBoardPost[]): string {
  if (!posts.length) return "共 0 条";
  const minutes = Math.floor(Math.max(0, posts[posts.length - 1].tsMs - posts[0].tsMs) / 60_000);
  const hours = Math.floor(minutes / 60);
  return "共 " + posts.length + " 条 · " + (hours ? hours + "小时" : "") + (minutes % 60) + "分";
}

function shorten(value: string, maxWidth: number): string {
  let width = 0;
  let out = "";
  for (const char of value) {
    width += char.codePointAt(0)! > 255 ? 1.75 : 1;
    if (width > maxWidth) return out + "…";
    out += char;
  }
  return out;
}

function textWidth(value: string, context: CanvasRenderingContext2D | null, fallbackSize: number): number {
  const metrics = context?.measureText(value);
  return metrics ? Math.max(metrics.width, metrics.actualBoundingBoxRight) : [...value].length * fallbackSize;
}

function fitLabel(value: string, maxWidth: number, context: CanvasRenderingContext2D | null, fallbackSize: number, fromEnd = false): string {
  if (textWidth(value, context, fallbackSize) <= maxWidth) return value;
  const characters = [...value];
  if (fromEnd) characters.reverse();
  let fitted = "";
  for (const char of characters) {
    const next = fromEnd ? char + fitted : fitted + char;
    if (textWidth(fromEnd ? "…" + next : next + "…", context, fallbackSize) > maxWidth) break;
    fitted = next;
  }
  return fromEnd ? "…" + fitted : fitted + "…";
}

function formatHiveOwnerLabel(
  name: string,
  maxWidth: number,
  context: CanvasRenderingContext2D | null,
  fallbackSize: number,
): string {
  const lower = name.trim().toLowerCase();
  const roleAlias: Record<string, string> = {
    coordinator: "总指挥",
    verifier: "验收",
    narrator: "叙事",
    monitor: "巡检",
  };
  let compact = roleAlias[lower] || name.trim();
  if (compact === name.trim()) {
    // Avatar already indicates vendor; strip redundant vendor prefix so the role slug stays readable
    const stripped = compact.replace(/^(codex|claude|ag|antigravity|gemini|dot)[-_]+/i, "");
    if (stripped.length >= 2) compact = stripped;
  }
  if (textWidth(compact, context, fallbackSize) <= maxWidth) return compact;
  // Preserve distinct shard suffix (-a, -b, -1, -2) when truncating worker names in tight 3-owner rows
  const suffixMatch = compact.match(/^(.*?)(-[a-z0-9]{1,2})$/i);
  if (suffixMatch && suffixMatch[1].length >= 2) {
    const stem = [...suffixMatch[1]];
    const suf = suffixMatch[2];
    let head = "";
    for (const ch of stem) {
      const cand = head + ch + "…" + suf;
      if (textWidth(cand, context, fallbackSize) > maxWidth) break;
      head += ch;
    }
    if (head.length >= 2) return head + "…" + suf;
  }
  return fitLabel(compact, maxWidth, context, fallbackSize, false);
}

function wrapHiveTitle(
  rawTitle: string,
  context: CanvasRenderingContext2D | null,
  line1MaxPx: number,
  line2MaxPx: number,
): [string, string] {
  const clean = rawTitle.trim().replace(/\s+/g, " ");
  if (!clean) return ["", ""];
  const prevFont = context ? context.font : "";
  if (context) {
    const family = prevFont.replace(/^[^p]*px\s+/i, "") || "sans-serif";
    context.font = "650 13px " + family;
  }
  try {
    if (textWidth(clean, context, 11) <= line1MaxPx) return [clean, ""];
    const chars = [...clean];
    let split = 0;
    let lastBreak = 0;
    let acc = "";
    for (let i = 0; i < chars.length; i++) {
      const ch = chars[i];
      const next = acc + ch;
      if (textWidth(next, context, 11) > line1MaxPx) break;
      acc = next;
      split = i + 1;
      if (/[\s·・/()（）\-—]/.test(ch)) lastBreak = split;
    }
    // Prefer a clean word/punctuation boundary; avoid leaving a dangling '(' at the end of line 1
    let cut = lastBreak >= Math.ceil(split * 0.6) ? lastBreak : Math.max(1, split);
    while (cut > 1 && /[(\（]/.test(chars[cut - 1])) cut--;
    const line1 = chars.slice(0, cut).join("").trim();
    const rest = chars.slice(cut).join("").trim();
    const line2 = rest ? fitLabel(rest, line2MaxPx, context, 11, false) : "";
    return [line1, line2];
  } finally {
    if (context && prevFont) context.font = prevFont;
  }
}

function label(text: string, x: number, y: number, className: string, anchor = "middle"): SVGTextElement {
  const node = svg("text", { x, y, class: className, "text-anchor": anchor });
  node.textContent = text;
  return node;
}

function svgTitle(text: string) {
  const title = svg("title");
  title.textContent = text;
  return title;
}

function interact(node: SVGGElement, name: string, action: () => void) {
  node.setAttribute("role", "button");
  node.setAttribute("tabindex", "0");
  node.setAttribute("aria-label", name);
  node.classList.add("sw-graph-target");
  node.addEventListener("click", action);
  node.addEventListener("keydown", e => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      action();
    }
  });
}

function canvas(box: string, title: string) {
  return svg("svg", { viewBox: box, preserveAspectRatio: "xMidYMid meet", class: "sw-graph-svg",
    role: "group", "aria-label": title });
}

function legendLine(kind: string, description: string) {
  const item = el("span", "sw-legend-item");
  item.append(el("i", "sw-legend-mark is-" + kind), el("span", "", description));
  return item;
}

function axialRing(radius: number, pitch: number): Point[] {
  const out: Point[] = [];
  for (let q = -radius; q <= radius; q++) {
    for (let r = -radius; r <= radius; r++) {
      if (Math.max(Math.abs(q), Math.abs(r), Math.abs(q + r)) === radius) {
        out.push({ x: 1.5 * pitch * q, y: Math.sqrt(3) * pitch * (r + q / 2) });
      }
    }
  }
  return out.sort((a, b) => Math.atan2(a.y, a.x) - Math.atan2(b.y, b.x));
}

function hivePositions(count: number, pitch: number): Point[] {
  if (count === 1) return [{ x: -pitch, y: 0 }, { x: pitch, y: 0 }];
  if (count === 2) {
    const wingY = -Math.sqrt(3) * pitch / 2;
    return [{ x: 0, y: 0 }, { x: -1.5 * pitch, y: wingY }, { x: 1.5 * pitch, y: wingY }];
  }
  const centers: Point[] = [{ x: 0, y: 0 }];
  for (let radius = 1; centers.length <= count; radius++) {
    const ring = axialRing(radius, pitch);
    const take = Math.min(count + 1 - centers.length, ring.length);
    if (radius === 1 && take === 4) {
      // Keep the left and right pairs balanced when only four groups are present.
      centers.push(...ring.filter(p => p.x !== 0));
    } else {
      for (let i = 0; i < take; i++) centers.push(ring[Math.floor(i * ring.length / take)]);
    }
  }
  return centers;
}

function stackedHivePositions(count: number, pitch: number): Point[] {
  const rowHeight = Math.sqrt(3) * pitch;
  if (count < 2) return Array.from({ length: count + 1 }, (_, index) => ({ x: 0, y: index * rowHeight }));
  return Array.from({ length: count + 1 }, (_, index) => ({
    x: index % 2 ? 0.75 * pitch : -0.75 * pitch,
    y: index * rowHeight / 2,
  }));
}

function progressAt(item: Workstream, posts: SwarmBoardPost[], live: boolean, frame: number): number {
  if (live) return item.done;
  if (item.reviewedAt !== undefined) return item.reviewedAt && frame >= item.reviewedAt ? item.done : 0;
  const refs = new Set(item.refs);
  const matching = posts.filter(p => p.isDone && (refs.size ? refs.has(p.seq) : item.owners.includes(p.author)));
  return Math.min(item.total, matching.length);
}

function drawHive(
  data: GraphData, posts: SwarmBoardPost[], frame: number, focusMember: (name: string) => void,
  context: CanvasRenderingContext2D | null, layout: GraphLayout,
) {
  const radius = 93;
  const apothem = Math.sqrt(3) * radius / 2;
  const countThreads = data.threads.length;
  const centers = layout.narrow ? stackedHivePositions(countThreads, radius + 4) : hivePositions(countThreads, radius + 4);
  const margin = 15;
  const singleColumn = layout.narrow && countThreads < 2;
  const left = singleColumn ? -120 : Math.min(...centers.map(p => p.x)) - radius - margin;
  const top = Math.min(...centers.map(p => p.y)) - apothem - margin;
  const right = singleColumn ? 120 : Math.max(...centers.map(p => p.x)) + radius + margin;
  const bottom = Math.max(...centers.map(p => p.y)) + apothem + margin;
  const diagram = canvas([left, top, right - left, bottom - top].join(" "), "蜂巢工作流图");
  if (singleColumn) diagram.classList.add("sw-hive-single-column");
  const members = new Map(data.members.map(m => [m.name, m]));
  const live = frame >= data.head;
  const points = Array.from({ length: 6 }, (_, index) =>
    [radius * Math.cos(index * Math.PI / 3), radius * Math.sin(index * Math.PI / 3)].join(",")).join(" ");
  const total = workTotals(data.threads.flatMap(t => t.work)).total;
  let finished = 0;

  data.threads.forEach((thread, index) => {
    const point = centers[index + 1];
    const group = svg("g", { transform: "translate(" + point.x + " " + point.y + ")", class: "sw-hive-cell", "data-thread": thread.id });
    const owners = [...new Set(thread.work.flatMap(w => w.owners))];
    const done = thread.work.reduce((sum, w) => sum + progressAt(w, posts, live, frame), 0);
    const count = workTotals(thread.work).total;
    finished += done;
    const refs = new Set(thread.work.flatMap(w => w.refs));
    const touched = posts.some(p => owners.includes(p.author) || refs.has(p.seq));
    const fresh = posts.some(p => p.seq === frame && (owners.includes(p.author) || refs.has(p.seq)));
    const state = count > 0 && done === count ? "done" : fresh ? "fresh"
      : touched || (live && thread.work.some(w => w.state !== "done" && w.state !== "queued")) ? "wait" : "idle";
    group.setAttribute("data-state", state);
    group.setAttribute("data-progress", done + "/" + count);
    group.append(svgTitle(thread.title + " · " + done + "/" + count), svg("polygon", { points, class: "sw-hive-face" }));
    // Measure against exact inner hexagon chord widths so titles never touch the slanted walls.
    const [line1, line2] = wrapHiveTitle(thread.title, context, 96, 124);
    const twoLines = Boolean(line2);
    group.append(label(line1, 0, twoLines ? -45 : -39, "sw-hive-label"));
    if (twoLines) group.append(label(line2, 0, -28, "sw-hive-label"));
    group.append(label(done + "/" + count, 0, twoLines ? -11 : -19, "sw-graph-note"));

    const shown = owners.slice(0, 3);
    const n = shown.length;
    const overflow = owners.length - n;
    // Keep outer captions strictly within the lower hex chord with clean readable labels (no leading ...).
    const spacing = n === 3 ? 39 : 58;
    const captionWidth = n === 3 ? 37 : n === 2 ? 54 : 96;
    shown.forEach((name, i) => {
      const x = (i - (n - 1) / 2) * spacing;
      const member = members.get(name);
      const avatarGroup = graphAvatar(name, member?.vendor, x - 12, 4, 24);
      if (member?.state === "killed") avatarGroup.classList.add("is-retired");
      const caption = label(formatHiveOwnerLabel(name, captionWidth, context, layout.narrow ? narrowOwnerSize : 9),
        x, 42, "sw-graph-note sw-hive-owner-caption");
      caption.append(svgTitle(name));
      group.append(avatarGroup, caption);
    });
    if (overflow) {
      const countLabel = "+" + overflow;
      const width = Math.max(28, countLabel.length * 7 + 12);
      const badge = svg("g", { class: "sw-hive-overflow" });
      badge.append(svgTitle(owners.slice(n).join(", ")),
        svg("rect", { x: -width / 2, y: 52, width, height: 16, rx: 8 }),
        label(countLabel, 0, 63.5, "sw-graph-note"));
      group.append(badge);
    }
    if (owners.length && members.has(owners[0])) interact(group, thread.title + " · 查看 " + owners[0], () => focusMember(owners[0]));
    diagram.append(group);
  });

  const corePosition = centers[0];
  const center = svg("g", { class: "sw-hive-cell sw-hive-core", "data-state": total > 0 && finished === total ? "done" : "core",
    "data-progress": finished + "/" + total, transform: "translate(" + corePosition.x + " " + corePosition.y + ")" });
  const coordVendor = members.get("coordinator")?.vendor || "antigravity";
  center.append(svg("polygon", { points, class: "sw-hive-face" }), graphAvatar("coordinator", coordVendor, -23, -43, 46),
    label("总指挥", 0, 26, "sw-hive-label"), label("已完成 " + finished + " / " + total, 0, 45, "sw-graph-note"));
  if (members.has("coordinator")) interact(center, "查看 @coordinator", () => focusMember("coordinator"));
  diagram.append(center);
  return diagram;
}

interface MentionCapsule {
  name: string;
  displayName: string;
  width: number;
}

interface GraphNode extends Point, MentionCapsule {
  vendor?: string;
  retired: boolean;
  noMention: boolean;
}

const mentionTextOffset = 36;
const mentionRightInset = 16;
const mentionMinWidth = 110;
const mentionMaxWidth = 204;
const narrowTextOffset = 31;
const narrowRightInset = 10;
const narrowMentionHeight = 34;
const narrowAvatarSize = 20;

function sizeMentionCapsule(name: string, context: CanvasRenderingContext2D | null, columnWidth?: number): MentionCapsule {
  const fontSize = columnWidth === undefined ? 15 : narrowNameSize;
  const inset = columnWidth === undefined ? mentionTextOffset + mentionRightInset : narrowTextOffset + narrowRightInset;
  const displayName = fitLabel(name, (columnWidth ?? mentionMaxWidth) - inset, context, fontSize);
  const width = columnWidth ?? Math.max(mentionMinWidth, Math.ceil(textWidth(displayName, context, fontSize)) + inset);
  return { name, displayName, width };
}

interface MentionEdge {
  from: string;
  to: string;
  broadcast: boolean;
  count: number;
}

function collectMentions(data: GraphData, posts: SwarmBoardPost[], expandAll: boolean) {
  const roster = new Map(data.members.map(member => [member.name, member]));
  const names = new Set(roster.keys());
  const authored = new Set<string>();
  const interacting = new Set<string>();
  const edges = new Map<string, MentionEdge>();
  let broadcasts = 0;
  const countEdge = (from: string, to: string, broadcast: boolean) => {
    if (from === to) return;
    names.add(to);
    interacting.add(from);
    interacting.add(to);
    const key = [from, to, broadcast ? "all" : "direct"].join("|");
    const edge = edges.get(key) ?? { from, to, broadcast, count: 0 };
    edge.count++;
    edges.set(key, edge);
  };
  for (const post of posts) {
    names.add(post.author);
    authored.add(post.author);
    const direct = new Set<string>();
    const mentioned = new Set(post.mentions);
    if (mentioned.has("all")) {
      broadcasts++;
      interacting.add(post.author);
      if (expandAll) {
        for (const member of data.members) {
          if (!["worker", "verifier"].includes(member.role)) continue;
          if (member.createdAtMs && post.tsMs < member.createdAtMs) continue;
          if (member.state === "killed" && member.updatedAtMs && post.tsMs >= member.updatedAtMs) continue;
          countEdge(post.author, member.name, true);
        }
      }
    }
    for (const token of mentioned) {
      if (token === "all" || token === "#main") continue;
      if (roster.has(token) || token === "coordinator") direct.add(token);
      else if (token.startsWith("#")) {
        for (const m of data.members) if (m.channels?.includes(token.slice(1))) direct.add(m.name);
      } else {
        for (const m of data.members) if (m.groupName === token) direct.add(m.name);
      }
    }
    for (const to of direct) countEdge(post.author, to, false);
  }
  return { roster, names, authored, interacting, edges: [...edges.values()], broadcasts };
}

function nodeBoundary(node: GraphNode, dx: number, dy: number, halfHeight: number): Point {
  const scale = Math.min((node.width / 2 + 4) / Math.abs(dx), (halfHeight + 3) / Math.abs(dy));
  return { x: node.x + scale * dx, y: node.y + scale * dy };
}

type Bezier = [Point, Point, Point, Point];

function curvePoint([start, first, second, end]: Bezier, t: number): Point {
  const u = 1 - t;
  const a = u ** 3, b = 3 * u * u * t, c = 3 * u * t * t, d = t ** 3;
  return {
    x: a * start.x + b * first.x + c * second.x + d * end.x,
    y: a * start.y + b * first.y + c * second.y + d * end.y,
  };
}

function narrowCurve(makeCurve: (bend: number) => Bezier, bend: number, obstacles: GraphNode[], width: number): Bezier {
  let chosen = makeCurve(bend);
  let smallest = Infinity;
  // Prefer the usual bow, then try wider curves when another row lies in its path.
  for (const offset of [bend, bend / 2, bend + 18, bend + 40, -bend, -bend - 25]) {
    const curve = makeCurve(offset);
    let crossings = 0;
    for (let step = 1; step < 12; step++) {
      const p = curvePoint(curve, step / 12);
      if (p.x < 4 || p.x > width - 4) crossings += 2;
      if (obstacles.some(node => Math.abs(node.x - p.x) < node.width / 2 + 3 &&
        Math.abs(node.y - p.y) < narrowMentionHeight / 2 + 4)) crossings++;
    }
    if (crossings < smallest) {
      smallest = crossings;
      chosen = curve;
    }
    if (crossings === 0) break;
  }
  return chosen;
}

function drawMentions(
  data: GraphData, posts: SwarmBoardPost[], hideInactive: boolean, expandAll: boolean, focusMember: (name: string) => void,
  context: CanvasRenderingContext2D | null, layout: GraphLayout,
) {
  const { roster, names, authored, interacting, edges, broadcasts } = collectMentions(data, posts, expandAll);
  const others = [...names].filter(name => name !== "coordinator" && (!hideInactive || authored.has(name) || interacting.has(name)));
  const width = layout.narrow ? Math.max(140, Math.min(460, layout.width)) : Math.max(660, Math.min(920, others.length * 98));
  const padding = layout.narrow ? 9 : 24;
  const gap = layout.narrow ? 18 : 20;
  const capsuleHeight = layout.narrow ? narrowMentionHeight : 36;
  const halfHeight = capsuleHeight / 2;
  const nodes = new Map<string, GraphNode>();
  const addNode = (capsule: MentionCapsule, x: number, y: number) => {
    const { name } = capsule;
    nodes.set(name, { ...capsule, vendor: roster.get(name)?.vendor, x, y,
      retired: roster.get(name)?.state === "killed", noMention: authored.has(name) && !interacting.has(name) });
  };
  const showCoordinator = !hideInactive || authored.has("coordinator") || interacting.has("coordinator");
  let height: number;
  if (layout.narrow) {
    const columns = width >= 250 ? 2 : 1;
    const columnWidth = Math.floor((width - 2 * padding - (columns - 1) * gap) / columns);
    if (showCoordinator) addNode(sizeMentionCapsule("coordinator", context, columnWidth), width / 2, 34);
    const startY = showCoordinator ? 120 : 34;
    const rowGap = width >= 350 ? 92 : 100;
    others.forEach((name, index) => {
      const row = Math.floor(index / columns);
      const right = index % columns === 1;
      const alone = columns === 1 || (!right && index === others.length - 1);
      const x = alone ? width / 2 : right ? width - padding - columnWidth / 2 : padding + columnWidth / 2;
      addNode(sizeMentionCapsule(name, context, columnWidth), x, startY + row * rowGap + (right ? 18 : 0));
    });
    height = Math.max(220, ...[...nodes.values()].map(node => node.y + halfHeight + 18));
  } else {
    if (showCoordinator) addNode(sizeMentionCapsule("coordinator", context), width / 2, 48);
    const capsules = others.map(name => sizeMentionCapsule(name, context));
    const widest = Math.max(mentionMinWidth, ...capsules.map(capsule => capsule.width));
    const maxPerRow = others.length >= 7 ? 4 : 3;
    const rowCapacity = Math.max(2, Math.min(maxPerRow, Math.floor((width - 2 * padding + gap) / (widest + gap))));
    const bands = Math.max(1, Math.ceil(capsules.length / rowCapacity));
    const bandStart = 158;
    const bandStep = 148;
    const arcDepth = 30;
    height = bandStart + (bands - 1) * bandStep + arcDepth + halfHeight + 36;
    let offset = 0;
    for (let band = 0; band < bands; band++) {
      const size = Math.ceil((capsules.length - offset) / (bands - band));
      const row = capsules.slice(offset, offset + size);
      const occupied = row.reduce((sum, capsule) => sum + capsule.width, 0);
      const spacing = size > 1 ? (width - 2 * padding - occupied) / (size - 1) : 0;
      let left = size === 1 ? (width - occupied) / 2 : padding;
      row.forEach((capsule, i) => {
        const curve = size > 1 ? Math.sin(Math.PI * i / (size - 1)) : 1;
        addNode(capsule, left + capsule.width / 2, bandStart + band * bandStep + arcDepth * curve);
        left += capsule.width + spacing;
      });
      offset += size;
    }
  }
  const diagram = canvas("0 0 " + width + " " + height, "成员提及流向图");
  const defs = svg("defs");
  for (const kind of ["direct", "broadcast"]) {
    const marker = svg("marker", { id: "sw-arrow-" + kind, viewBox: "0 0 9 9", refX: 8,
      refY: 4.5, markerWidth: 8, markerHeight: 8, orient: "auto", markerUnits: "userSpaceOnUse" });
    marker.append(svg("path", { d: "M0 0L9 4.5 0 9 2.5 4.5Z", class: "sw-arrow-" + kind }));
    defs.append(marker);
  }
  diagram.append(defs);
  const placedNodes = [...nodes.values()];
  const edgeLabels = svg("g", { class: "sw-edge-labels", "aria-hidden": "true" });
  const numberSlots: Array<Point & { width: number }> = [];
  edges.forEach(edge => {
    const from = nodes.get(edge.from);
    const to = nodes.get(edge.to);
    if (!from || !to) return;
    const dx = to.x - from.x;
    const dy = to.y - from.y;
    const length = Math.hypot(dx, dy);
    if (!length) return;
    const start = nodeBoundary(from, dx, dy, halfHeight);
    const end = nodeBoundary(to, -dx, -dy, halfHeight);
    const bend = layout.narrow ? (edge.broadcast ? 34 : Math.min(28, length * 0.17))
      : edge.broadcast ? 48 : Math.min(34, length * 0.18);
    const makeCurve = (offset: number): Bezier => {
      const nx = -dy / length * offset, ny = dx / length * offset;
      const between = (t: number) => ({ x: start.x + (end.x - start.x) * t + nx, y: start.y + (end.y - start.y) * t + ny });
      return [start, between(0.26), between(0.74), end];
    };
    const curve = layout.narrow ? narrowCurve(makeCurve, bend, placedNodes.filter(node => node !== from && node !== to), width)
      : makeCurve(bend);
    const [a, c1, c2, b] = curve;
    const kind = edge.broadcast ? "broadcast" : "direct";
    const strokeWidth = layout.narrow ? Math.min(3.5, 0.95 + 0.74 * Math.log1p(edge.count))
      : Math.min(5.3, 1 + 1.07 * Math.log1p(edge.count));
    const path = svg("path", { d: "M" + a.x + " " + a.y + " C" + c1.x + " " + c1.y + " " + c2.x + " " + c2.y + " " + b.x + " " + b.y,
      class: "sw-mention-edge is-" + kind, "stroke-width": strokeWidth,
      "marker-end": "url(#sw-arrow-" + kind + ")", "data-from": edge.from, "data-to": edge.to, "data-count": edge.count });
    path.append(svgTitle(edge.from + " → " + edge.to + " · " + edge.count + (edge.broadcast ? " via @all" : "")));
    diagram.append(path);
    const value = String(edge.count);
    const box = 10 + value.length * 8;
    const placements = [0.5, 0.58, 0.42, 0.66, 0.34, 0.74, 0.26].map(t => curvePoint(curve, t));
    const fits = ({ x, y }: Point) =>
      x > box / 2 + 5 && x < width - box / 2 - 5 && y > 10 && y < height - 10 &&
      !numberSlots.some(slot => Math.abs(slot.x - x) < (slot.width + box) / 2 + 3 && Math.abs(slot.y - y) < 18) &&
      !placedNodes.some(node => Math.abs(node.x - x) < (node.width + box) / 2 + (layout.narrow ? 6 : 4) &&
        Math.abs(node.y - y) < (layout.narrow ? 31 : 28));
    const offsets = layout.narrow ? [13, -13, 23, -23, 34, -34, 46, -46] : [13, -13, 23, -23, 34, -34];
    let placement: (Point & { anchor?: Point }) | undefined = placements.find(fits) ?? offsets.flatMap(distance =>
      placements.map(anchor => ({ x:anchor.x - dy / length * distance, y:anchor.y + dx / length * distance, anchor }))).find(fits);
    if (!placement && layout.narrow) {
      // When both sides of the curve are occupied, look in the clear space between rows.
      placement = [18, 30, 44, 60, 78].flatMap(distance =>
        placements.flatMap(anchor => Array.from({ length: 8 }, (_, step) => {
          const angle = step * Math.PI / 4;
          return { x: anchor.x + Math.cos(angle) * distance, y: anchor.y + Math.sin(angle) * distance, anchor };
        }))).find(fits);
    }
    if (!placement) return;
    const { x, y } = placement;
    numberSlots.push({ x, y, width: box });
    if (placement.anchor) {
      const { anchor } = placement;
      edgeLabels.append(svg("line", { x1: anchor.x, y1: anchor.y, x2: x, y2: y, class: "sw-edge-label-guide" }));
    }
    edgeLabels.append(svg("rect", { x: x - box / 2, y: y - 8, width: box, height: 16, rx: 6, class: "sw-edge-count-back" }),
      label(value, x, y + 4.1, "sw-edge-count"));
  });
  diagram.append(edgeLabels);

  for (const node of placedNodes) {
    const group = svg("g", { class: "sw-mention-node" + (node.retired ? " is-retired" : ""),
      "data-member": node.name, transform: "translate(" + node.x + " " + node.y + ")" });
    const avatarSize = layout.narrow ? narrowAvatarSize : 22;
    const textOffset = layout.narrow ? narrowTextOffset : mentionTextOffset;
    group.append(svgTitle(node.name), svg("rect", { x: -node.width / 2, y: -halfHeight, width: node.width,
      height: capsuleHeight, rx: halfHeight, class: "sw-node-face" }));
    if (node.noMention) group.append(svg("rect", { x: -node.width / 2 - 4, y: -halfHeight - 4, width: node.width + 8,
      height: capsuleHeight + 8, rx: halfHeight + 4, class: "sw-node-unlinked" }));
    group.append(graphAvatar(node.name, node.vendor, -node.width / 2 + 7, -avatarSize / 2, avatarSize),
      label(node.displayName, -node.width / 2 + textOffset, layout.narrow ? 4 : 5, "sw-node-name", "start"));
    if (roster.has(node.name)) interact(group, "查看 " + node.name, () => focusMember(node.name));
    diagram.append(group);
  }
  return { diagram, broadcasts, nodes: nodes.size };
}

export class SwarmGraph {
  private data: GraphData = { members: [], posts: [], threads: [], head: 0 };
  private mode: GraphMode = "hive";
  private live = true;
  private visible = false;
  private frame = 0;
  private timer: number | null = null;
  private layout: GraphLayout | null = null;
  private resizeFrame: number | null = null;
  private readonly first = quietButton("⏮", "首帖");
  private readonly previous = quietButton("‹", "前进一步");
  private readonly play = quietButton("▶", "播放时间轴");
  private readonly next = quietButton("›", "后进一步");
  private readonly range = el("input", "sw-graph-range");
  private readonly liveButton = button("实时", "sw-control sw-graph-live");
  private readonly summary = el("span", "sw-graph-summary");
  private readonly seq = el("span", "sw-frame-number");
  private readonly hive = button("蜂巢", "sw-segment");
  private readonly mentions = button("提及关系", "sw-segment");
  private readonly speed = el("select", "sw-graph-speed");
  private readonly inactive = check("隐藏未发言", "hide-inactive");
  private readonly broadcast = check("展开 @all", "expand-all");
  private readonly extra = el("div", "sw-graph-extra");
  private readonly stage = el("div", "sw-graph-stage");
  private readonly textContext = document.createElement("canvas").getContext("2d");
  private readonly legend = el("div", "sw-graph-legend");
  private readonly resizeObserver = new ResizeObserver(() => {
    if (!this.visible || this.resizeFrame !== null) return;
    this.resizeFrame = window.requestAnimationFrame(() => {
      this.resizeFrame = null;
      if (this.visible && this.measureStage()) this.render();
    });
  });

  constructor(root: HTMLElement, private readonly focusMember: (name: string) => void) {
    const time = el("div", "sw-graph-time");
    const transport = el("div", "sw-graph-transport");
    transport.append(this.first, this.previous, this.play, this.next);
    this.range.type = "range";
    this.range.step = "1";
    this.range.setAttribute("aria-label", "留言序号时间轴");
    this.liveButton.title = "跟随最新留言";
    time.append(transport, this.range, this.seq, this.liveButton);
    const options = el("div", "sw-graph-options");
    const segments = el("div", "sw-graph-segments");
    segments.append(this.hive, this.mentions);
    this.extra.append(this.inactive.wrap, this.broadcast.wrap);
    this.speed.setAttribute("aria-label", "播放倍速");
    for (const n of [1, 2, 4]) {
      const option = el("option", "", n + "×");
      option.value = String(n);
      this.speed.append(option);
    }
    options.append(this.summary, segments, this.speed, this.extra);
    this.stage.setAttribute("role", "region");
    this.stage.setAttribute("aria-label", "图谱画布");
    root.append(time, options, this.stage, this.legend);
    this.first.onclick = () => this.seek(1);
    this.previous.onclick = () => this.seek(this.frame - 1);
    this.next.onclick = () => this.seek(this.frame + 1);
    this.play.onclick = () => this.timer === null ? this.start() : this.pause();
    this.range.oninput = () => this.seek(Number(this.range.value));
    this.liveButton.onclick = () => {
      this.pause();
      this.live = true;
      this.render();
    };
    this.hive.onclick = () => this.setMode("hive");
    this.mentions.onclick = () => this.setMode("mentions");
    this.inactive.input.onchange = () => this.render();
    this.broadcast.input.onchange = () => this.render();
    this.speed.onchange = () => {
      if (this.timer !== null) {
        this.pause();
        this.start();
      }
    };
  }

  setVisible(visible: boolean): void {
    if (this.visible === visible) return;
    this.visible = visible;
    if (visible) {
      this.resizeObserver.observe(this.stage);
      this.render();
    } else {
      this.resizeObserver.disconnect();
      if (this.resizeFrame !== null) window.cancelAnimationFrame(this.resizeFrame);
      this.resizeFrame = null;
      this.layout = null;
      this.pause();
    }
  }

  private measureStage(): boolean {
    const width = this.stage.getBoundingClientRect().width;
    if (!width) {
      this.layout = null;
      return false;
    }
    // Use the outer width for the breakpoint so a scrollbar cannot flip the layout.
    const narrow = width < narrowWidth;
    const mode = narrow ? "narrow" : "wide";
    if (this.stage.dataset.layout !== mode) {
      this.stage.dataset.layout = mode;
      this.stage.tabIndex = narrow ? 0 : -1;
    }
    const innerWidth = this.stage.clientWidth;
    if (this.layout?.narrow === narrow && (!narrow || Math.abs(this.layout.width - innerWidth) < resizeStep)) return false;
    this.layout = { narrow, width: innerWidth };
    return true;
  }

  setData(data: GraphData, reset = false): void {
    if (reset) {
      this.pause();
      this.live = true;
      this.mode = "hive";
      this.inactive.input.checked = false;
      this.broadcast.input.checked = false;
    }
    this.data = data;
    this.render();
  }

  private setMode(mode: GraphMode) {
    if (mode === this.mode) return;
    this.mode = mode;
    this.stage.scrollTo({ top: 0, behavior: "instant" });
    this.render();
  }

  private seek(frame: number) {
    this.pause();
    this.live = false;
    this.frame = frame;
    this.render();
  }

  private start() {
    if (this.data.head < 2 || !this.visible) return;
    if (this.frame >= this.data.head) this.frame = 1;
    this.live = false;
    this.timer = window.setInterval(() => {
      this.frame++;
      if (this.frame >= this.data.head) this.pause();
      this.render();
    }, 750 / Number(this.speed.value));
    this.updatePlay();
    this.render();
  }

  private pause() {
    if (this.timer !== null) window.clearInterval(this.timer);
    this.timer = null;
    this.updatePlay();
  }

  private updatePlay() {
    const playing = this.timer !== null;
    this.play.textContent = playing ? "⏸" : "▶";
    const label = playing ? "暂停时间轴" : "播放时间轴";
    this.play.title = label;
    this.play.setAttribute("aria-label", label);
    this.play.setAttribute("aria-pressed", String(playing));
  }

  private render() {
    if (!this.visible) return;
    this.measureStage();
    const layout = this.layout;
    if (!layout?.width) return;
    const { head, posts } = this.data;
    this.frame = this.live ? head : Math.max(head ? 1 : 0, Math.min(head, this.frame));
    this.range.min = head ? "1" : "0";
    this.range.max = String(head);
    this.range.value = String(this.frame);
    this.range.disabled = head <= 1;
    this.range.setAttribute("aria-valuetext", "第 " + this.frame + " 帖，共 " + head + " 帖");
    this.seq.textContent = "#" + this.frame;
    this.first.disabled = this.previous.disabled = this.frame <= 1;
    this.next.disabled = this.frame >= head;
    this.play.disabled = head < 2;
    this.liveButton.setAttribute("aria-pressed", String(this.live));
    this.liveButton.classList.toggle("is-live", this.live);
    this.hive.setAttribute("aria-pressed", String(this.mode === "hive"));
    this.mentions.setAttribute("aria-pressed", String(this.mode === "mentions"));
    this.extra.classList.toggle("hidden", this.mode !== "mentions");
    this.summary.textContent = timelineSpan(posts);
    this.summary.title = this.summary.textContent;
    const visiblePosts = posts.filter(post => post.seq <= this.frame);
    const scrollTop = this.stage.scrollTop;
    const stageFocus = this.stage.contains(document.activeElement) &&
      document.activeElement instanceof SVGElement ? document.activeElement.getAttribute("aria-label") : null;
    const openMember = (name: string) => {
      this.pause();
      this.focusMember(name);
    };
    if (this.textContext) {
      // Match the SVG caption styles before allocating label space.
      const font = this.mode === "hive" ? (layout.narrow ? narrowOwnerSize : 9) + "px "
        : "650 " + (layout.narrow ? narrowNameSize : 15) + "px ";
      this.textContext.font = font + getComputedStyle(this.stage).fontFamily;
    }
    if (this.mode === "hive") {
      this.stage.replaceChildren(drawHive(this.data, visiblePosts, this.frame, openMember, this.textContext, layout));
      this.legend.replaceChildren(legendLine("done", "已完成"), legendLine("fresh", "刚发消息"), legendLine("wait", "等待中"));
    } else {
      const result = drawMentions(this.data, visiblePosts, this.inactive.input.checked, this.broadcast.input.checked, openMember,
        this.textContext, layout);
      this.stage.replaceChildren(result.diagram);
      if (!result.nodes) this.stage.append(el("p", "sw-empty", "当前帧还没有成员发言。"));
      this.legend.replaceChildren(legendLine("direct", "@提及 · 线宽示次数"), legendLine("broadcast", "经 @all 广播"),
        legendLine("unlinked", "仅发帖未提及"), el("span", "sw-all-count", "@all " + result.broadcasts));
    }
    if (scrollTop) this.stage.scrollTo({ top: scrollTop, behavior: "instant" });
    if (stageFocus) {
      const restore = [...this.stage.querySelectorAll<SVGElement>("[aria-label]")].find(node => node.getAttribute("aria-label") === stageFocus);
      restore?.focus({ preventScroll: true });
    }
  }
}
