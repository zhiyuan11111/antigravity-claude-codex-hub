import type { SwarmBoardPost, SwarmMember } from "./swarm-ui";
import { button, el, graphAvatar, svg, workTotals, type SwarmThread, type Workstream } from "./swarm-view-data";

type GraphMode = "hive" | "mentions";
type Point = { x: number; y: number };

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
  if (!posts.length) return "0 posts";
  const minutes = Math.floor(Math.max(0, posts[posts.length - 1].tsMs - posts[0].tsMs) / 60_000);
  const hours = Math.floor(minutes / 60);
  return posts.length + (posts.length === 1 ? " post over " : " posts over ") +
    (hours ? hours + "h " : "") + (minutes % 60) + "m";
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

function fitLabel(value: string, maxWidth: number, context: CanvasRenderingContext2D | null, fallbackSize: number): string {
  if (textWidth(value, context, fallbackSize) <= maxWidth) return value;
  let prefix = "";
  for (const char of value) {
    if (textWidth(prefix + char + "…", context, fallbackSize) > maxWidth) break;
    prefix += char;
  }
  return prefix + "…";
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

function progressAt(item: Workstream, posts: SwarmBoardPost[], live: boolean): number {
  if (live) return item.done;
  const refs = new Set(item.refs);
  const matching = posts.filter(p => p.isDone && (refs.size ? refs.has(p.seq) : item.owners.includes(p.author)));
  return Math.min(item.total, matching.length);
}

function drawHive(
  data: GraphData, posts: SwarmBoardPost[], frame: number, focusMember: (name: string) => void,
  context: CanvasRenderingContext2D | null,
) {
  const radius = 93;
  const apothem = Math.sqrt(3) * radius / 2;
  const centers = hivePositions(data.threads.length, radius + 4);
  const margin = 15;
  const left = Math.min(...centers.map(p => p.x)) - radius - margin;
  const top = Math.min(...centers.map(p => p.y)) - apothem - margin;
  const right = Math.max(...centers.map(p => p.x)) + radius + margin;
  const bottom = Math.max(...centers.map(p => p.y)) + apothem + margin;
  const diagram = canvas([left, top, right - left, bottom - top].join(" "), "蜂巢工作流图");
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
    const done = thread.work.reduce((sum, w) => sum + progressAt(w, posts, live), 0);
    const count = workTotals(thread.work).total;
    finished += done;
    const refs = new Set(thread.work.flatMap(w => w.refs));
    const touched = posts.some(p => owners.includes(p.author) || refs.has(p.seq));
    const fresh = posts.some(p => p.seq === frame && (owners.includes(p.author) || refs.has(p.seq)));
    const state = count > 0 && done === count ? "done" : fresh ? "fresh"
      : touched || (live && thread.work.some(w => w.state === "active" || w.state === "blocked")) ? "wait" : "idle";
    group.setAttribute("data-state", state);
    group.setAttribute("data-progress", done + "/" + count);
    group.append(svgTitle(thread.title + " · " + done + "/" + count), svg("polygon", { points, class: "sw-hive-face" }));
    // Wrap by display width to keep long IDs and CJK titles clear of the chamfered corners.
    const first = shorten(thread.title, 14);
    const twoLines = first !== thread.title;
    group.append(label(twoLines ? first.slice(0, -1) : first, 0, -49, "sw-hive-label"));
    if (twoLines) group.append(label(shorten(thread.title.slice(first.length - 1).trimStart(), 17), 0, -32, "sw-hive-label"));
    group.append(label(done + "/" + count, 0, twoLines ? -14 : -28, "sw-graph-note"));

    const shown = owners.slice(0, 3);
    const n = shown.length;
    const overflow = owners.length - n;
    // The outer captions sit above the bevel; the overflow count gets a separate centered row.
    const spacing = n === 3 ? 39 : 58;
    const captionWidth = n === 3 ? 34 : n === 2 ? 50 : 88;
    shown.forEach((name, i) => {
      const x = (i - (n - 1) / 2) * spacing;
      const member = members.get(name);
      const avatarGroup = graphAvatar(name, member?.vendor, x - 12, 4, 24);
      if (member?.state === "killed") avatarGroup.classList.add("is-retired");
      const caption = label(fitLabel(name, captionWidth, context, 9), x, 42, "sw-graph-note sw-hive-owner-caption");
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
  center.append(svg("polygon", { points, class: "sw-hive-face" }), graphAvatar("coordinator", "antigravity", -23, -43, 46),
    label("Coordinator", 0, 26, "sw-hive-label"), label(finished + " of " + total + " done", 0, 45, "sw-graph-note"));
  if (members.has("coordinator")) interact(center, "查看 Coordinator", () => focusMember("coordinator"));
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

function sizeMentionCapsule(name: string, context: CanvasRenderingContext2D | null): MentionCapsule {
  const maxTextWidth = mentionMaxWidth - mentionTextOffset - mentionRightInset;
  const displayName = fitLabel(name, maxTextWidth, context, 15);
  const width = Math.max(mentionMinWidth, Math.ceil(textWidth(displayName, context, 15)) + mentionTextOffset + mentionRightInset);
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

function nodeBoundary(node: GraphNode, dx: number, dy: number): Point {
  const scale = Math.min((node.width / 2 + 4) / Math.abs(dx), 21 / Math.abs(dy));
  return { x: node.x + scale * dx, y: node.y + scale * dy };
}

function drawMentions(
  data: GraphData, posts: SwarmBoardPost[], hideInactive: boolean, expandAll: boolean, focusMember: (name: string) => void,
  context: CanvasRenderingContext2D | null,
) {
  const { roster, names, authored, interacting, edges, broadcasts } = collectMentions(data, posts, expandAll);
  const others = [...names]
    .filter(name => name !== "coordinator" && (!hideInactive || authored.has(name) || interacting.has(name)))
    .map(name => sizeMentionCapsule(name, context));
  const width = Math.max(710, Math.min(1040, others.length * 114));
  const padding = 24;
  const gap = 20;
  const widest = Math.max(mentionMinWidth, ...others.map(capsule => capsule.width));
  const rowCapacity = Math.floor((width - 2 * padding + gap) / (widest + gap));
  const bands = Math.max(1, Math.ceil(others.length / rowCapacity));
  const height = 109 + bands * 132;
  const diagram = canvas("0 0 " + width + " " + height, "成员提及流向图");
  const nodes = new Map<string, GraphNode>();
  const addNode = (capsule: MentionCapsule, x: number, y: number) => {
    const { name } = capsule;
    nodes.set(name, { ...capsule, vendor: roster.get(name)?.vendor, x, y,
      retired: roster.get(name)?.state === "killed", noMention: authored.has(name) && !interacting.has(name) });
  };
  if (!hideInactive || authored.has("coordinator") || interacting.has("coordinator")) {
    addNode(sizeMentionCapsule("coordinator", context), width / 2, 42);
  }
  let offset = 0;
  for (let band = 0; band < bands; band++) {
    const size = Math.ceil((others.length - offset) / (bands - band));
    const row = others.slice(offset, offset + size);
    const occupied = row.reduce((sum, capsule) => sum + capsule.width, 0);
    const spacing = size > 1 ? (width - 2 * padding - occupied) / (size - 1) : 0;
    let left = size === 1 ? (width - occupied) / 2 : padding;
    row.forEach((capsule, i) => {
      const curve = size > 1 ? Math.sin(Math.PI * i / (size - 1)) : 1;
      addNode(capsule, left + capsule.width / 2, 143 + band * 132 + 27 * curve);
      left += capsule.width + spacing;
    });
    offset += size;
  }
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
    const a = nodeBoundary(from, dx, dy);
    const b = nodeBoundary(to, -dx, -dy);
    const bend = edge.broadcast ? 48 : Math.min(34, length * 0.18);
    const normal = { x: -dy / length * bend, y: dx / length * bend };
    const c1 = { x: a.x + (b.x - a.x) * 0.26 + normal.x, y: a.y + (b.y - a.y) * 0.26 + normal.y };
    const c2 = { x: a.x + (b.x - a.x) * 0.74 + normal.x, y: a.y + (b.y - a.y) * 0.74 + normal.y };
    const kind = edge.broadcast ? "broadcast" : "direct";
    const path = svg("path", { d: "M" + a.x + " " + a.y + " C" + c1.x + " " + c1.y + " " + c2.x + " " + c2.y + " " + b.x + " " + b.y,
      class: "sw-mention-edge is-" + kind, "stroke-width": Math.min(5.3, 1 + 1.07 * Math.log1p(edge.count)),
      "marker-end": "url(#sw-arrow-" + kind + ")", "data-from": edge.from, "data-to": edge.to, "data-count": edge.count });
    path.append(svgTitle(edge.from + " → " + edge.to + " · " + edge.count + (edge.broadcast ? " via @all" : "")));
    diagram.append(path);
    const value = String(edge.count);
    const box = 10 + value.length * 8;
    const placements = [0.5, 0.58, 0.42, 0.66, 0.34, 0.74, 0.26].map(t => {
      const u = 1 - t;
      const x = u ** 3 * a.x + 3 * u * u * t * c1.x + 3 * u * t * t * c2.x + t ** 3 * b.x;
      const y = u ** 3 * a.y + 3 * u * u * t * c1.y + 3 * u * t * t * c2.y + t ** 3 * b.y;
      return { x, y };
    });
    const fits = ({ x, y }: Point) =>
      x > box / 2 + 5 && x < width - box / 2 - 5 && y > 10 && y < height - 10 &&
      !numberSlots.some(slot => Math.abs(slot.x - x) < (slot.width + box) / 2 + 3 && Math.abs(slot.y - y) < 18) &&
      !placedNodes.some(node => Math.abs(node.x - x) < (node.width + box) / 2 + 4 && Math.abs(node.y - y) < 28);
    const placement = placements.find(fits) ?? [13, -13, 23, -23, 34, -34].flatMap(distance =>
      placements.map(anchor => ({ x:anchor.x - dy / length * distance, y:anchor.y + dx / length * distance, anchor }))).find(fits);
    if (!placement) return;
    const { x, y } = placement;
    numberSlots.push({ x, y, width: box });
    if ("anchor" in placement) {
      const anchor = placement.anchor as Point;
      edgeLabels.append(svg("line", { x1: anchor.x, y1: anchor.y, x2: x, y2: y, class: "sw-edge-label-guide" }));
    }
    edgeLabels.append(svg("rect", { x: x - box / 2, y: y - 8, width: box, height: 16, rx: 6, class: "sw-edge-count-back" }),
      label(value, x, y + 4.1, "sw-edge-count"));
  });
  diagram.append(edgeLabels);

  for (const node of placedNodes) {
    const group = svg("g", { class: "sw-mention-node" + (node.retired ? " is-retired" : ""),
      "data-member": node.name, transform: "translate(" + node.x + " " + node.y + ")" });
    group.append(svgTitle(node.name), svg("rect", { x: -node.width / 2, y: -18, width: node.width, height: 36, rx: 18, class: "sw-node-face" }));
    if (node.noMention) group.append(svg("rect", { x: -node.width / 2 - 4, y: -22, width: node.width + 8, height: 44, rx: 22, class: "sw-node-unlinked" }));
    group.append(graphAvatar(node.name, node.vendor, -node.width / 2 + 7, -11, 22),
      label(node.displayName, -node.width / 2 + mentionTextOffset, 5, "sw-node-name", "start"));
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
  private readonly first = quietButton("⏮", "首帖");
  private readonly previous = quietButton("‹", "前进一步");
  private readonly play = quietButton("▶", "播放时间轴");
  private readonly next = quietButton("›", "后进一步");
  private readonly range = el("input", "sw-graph-range");
  private readonly liveButton = button("Live", "sw-control sw-graph-live");
  private readonly summary = el("span", "sw-graph-summary");
  private readonly seq = el("span", "sw-frame-number");
  private readonly hive = button("Hive", "sw-segment");
  private readonly mentions = button("Mentions", "sw-segment");
  private readonly speed = el("select", "sw-graph-speed");
  private readonly inactive = check("Hide inactive", "hide-inactive");
  private readonly broadcast = check("Expand @all", "expand-all");
  private readonly extra = el("div", "sw-graph-extra");
  private readonly stage = el("div", "sw-graph-stage");
  private readonly textContext = document.createElement("canvas").getContext("2d");
  private readonly legend = el("div", "sw-graph-legend");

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
    if (!visible) this.pause();
    else this.render();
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
    this.mode = mode;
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
    const visiblePosts = posts.filter(post => post.seq <= this.frame);
    const stageFocus = this.stage.contains(document.activeElement) &&
      document.activeElement instanceof SVGElement ? document.activeElement.getAttribute("aria-label") : null;
    const openMember = (name: string) => {
      this.pause();
      this.focusMember(name);
    };
    if (this.textContext) {
      // Match the SVG caption styles before allocating label space.
      this.textContext.font = (this.mode === "hive" ? "9px " : "650 15px ") + getComputedStyle(this.stage).fontFamily;
    }
    if (this.mode === "hive") {
      this.stage.replaceChildren(drawHive(this.data, visiblePosts, this.frame, openMember, this.textContext));
      this.legend.replaceChildren(legendLine("done", "Tasks done"), legendLine("fresh", "Message just sent"), legendLine("wait", "Waiting on"));
    } else {
      const result = drawMentions(this.data, visiblePosts, this.inactive.input.checked, this.broadcast.input.checked, openMember,
        this.textContext);
      this.stage.replaceChildren(result.diagram);
      if (!result.nodes) this.stage.append(el("p", "sw-empty", "当前帧还没有成员发言。"));
      this.legend.replaceChildren(legendLine("direct", "@mention · 线宽表示次数"), legendLine("broadcast", "via @all"),
        legendLine("unlinked", "posted with no mention"), el("span", "sw-all-count", "@all " + result.broadcasts));
    }
    if (stageFocus) {
      const restore = [...this.stage.querySelectorAll<SVGElement>("[aria-label]")].find(node => node.getAttribute("aria-label") === stageFocus);
      restore?.focus({ preventScroll: true });
    }
  }
}
