// Pure layout helpers of the Connections map (ConnectionsMap.tsx): the order
// of the cards in each tier, the links between cards, which links are drawn,
// which cards are related to the focused one, and the line geometry. No DOM,
// no React: node test/connections-map-layout.mjs runs this module directly.
import type { ConnRef, ConnectionsData, LinkState } from "./connectionsModel";

/** At most this many links are all drawn (faintly); above it only the links of the focused card. */
export const LINK_ALL_MAX = 40;

/** The key a card is registered under: "topology:name", "server:id", "database:id", "ssh:id". */
export function refKey(ref: ConnRef): string {
  switch (ref.kind) {
    case "topology": return `topology:${ref.name}`;
    case "server": return `server:${ref.profile_id}`;
    default: return `${ref.kind}:${ref.id}`;
  }
}

export type TopologyMembers = { databases: string[]; ssh: string[] };

/** The members of each topology: its profile_ids and ssh_ids plus the connections that name it
 * in their `topology` field, each id once, only ids that exist. */
export function topologyMembers(data: ConnectionsData): Map<string, TopologyMembers> {
  const dbIds = new Set(data.databases.map((d) => d.id));
  const sshIds = new Set(data.ssh.map((s) => s.id));
  const out = new Map<string, TopologyMembers>();
  for (const t of data.topologies) {
    out.set(t.name, {
      databases: [...new Set(t.profile_ids)].filter((id) => dbIds.has(id)),
      ssh: [...new Set(t.ssh_ids)].filter((id) => sshIds.has(id)),
    });
  }
  for (const d of data.databases) {
    const m = d.topology ? out.get(d.topology) : undefined;
    if (m && !m.databases.includes(d.id)) m.databases.push(d.id);
  }
  for (const s of data.ssh) {
    const m = s.topology ? out.get(s.topology) : undefined;
    if (m && !m.ssh.includes(s.id)) m.ssh.push(s.id);
  }
  return out;
}

const byName = (a: string, b: string) => a.localeCompare(b);

export type OrderedData = {
  topologies: ConnectionsData["topologies"];
  servers: ConnectionsData["servers"];
  databases: ConnectionsData["databases"];
  ssh: ConnectionsData["ssh"];
};

/** Card order, so that related cards sit near each other: topologies by name; servers in the
 * order of their topologies, then the rest; databases and SSH connections in the order of the
 * servers that use them, then the rest (those in a topology first, in topology order). */
export function orderData(data: ConnectionsData): OrderedData {
  const topologies = [...data.topologies].sort((a, b) => byName(a.name, b.name));
  const topoIndex = new Map(topologies.map((t, i) => [t.name, i]));
  const members = topologyMembers(data);
  const dbById = new Map(data.databases.map((d) => [d.id, d]));
  const sshById = new Map(data.ssh.map((s) => [s.id, s]));
  const dbName = (id: string) => dbById.get(id)?.name ?? id;
  const topoRank = (name: string) => (name && topoIndex.has(name) ? topoIndex.get(name)! : topologies.length);

  const serverByProfile = new Map(data.servers.map((s) => [s.profile_id, s]));
  const servers: ConnectionsData["servers"] = [];
  const seen = new Set<string>();
  for (const t of topologies) {
    const ids = [...(members.get(t.name)?.databases ?? [])].sort((a, b) => byName(dbName(a), dbName(b)));
    for (const id of ids) {
      const s = serverByProfile.get(id);
      if (s && !seen.has(id)) { seen.add(id); servers.push(s); }
    }
  }
  servers.push(...data.servers.filter((s) => !seen.has(s.profile_id)).sort((a, b) => byName(dbName(a.profile_id), dbName(b.profile_id))));

  const databases: ConnectionsData["databases"] = [];
  const dbSeen = new Set<string>();
  for (const s of servers) {
    const d = dbById.get(s.profile_id);
    if (d && !dbSeen.has(d.id)) { dbSeen.add(d.id); databases.push(d); }
  }
  databases.push(...data.databases.filter((d) => !dbSeen.has(d.id)).sort((a, b) => topoRank(a.topology) - topoRank(b.topology) || byName(a.name, b.name)));

  const ssh: ConnectionsData["ssh"] = [];
  const sshSeen = new Set<string>();
  for (const s of servers) {
    const c = sshById.get(s.ssh_connection_id);
    if (c && !sshSeen.has(c.id)) { sshSeen.add(c.id); ssh.push(c); }
  }
  ssh.push(...data.ssh.filter((c) => !sshSeen.has(c.id)).sort((a, b) => topoRank(a.topology) - topoRank(b.topology) || byName(a.name, b.name)));
  return { topologies, servers, databases, ssh };
}

/** One drawn line between two cards (keys from refKey). `state` is "linked" for a healthy link
 * or a topology membership, "stale" or "missing" for a server link that needs review. */
export type MapLink = { id: string; a: string; b: string; state: LinkState };

export type MapGraph = {
  /** The lines: upper card `a`, lower card `b`. */
  links: MapLink[];
  /** The relations of the hierarchy, symmetric: every line plus topology to database when the
   * line goes to the member's server card. Used for emphasis, never drawn. */
  edges: Array<[string, string]>;
};

export function buildGraph(data: ConnectionsData): MapGraph {
  const members = topologyMembers(data);
  const dbIds = new Set(data.databases.map((d) => d.id));
  const sshIds = new Set(data.ssh.map((s) => s.id));
  const serverByProfile = new Map(data.servers.map((s) => [s.profile_id, s]));
  const links: MapLink[] = [];
  const edges: Array<[string, string]> = [];
  const seen = new Set<string>();
  const add = (a: string, b: string, state: LinkState, draw: boolean) => {
    const id = `${a}>${b}`;
    if (seen.has(id)) return;
    seen.add(id);
    if (draw) links.push({ id, a, b, state });
    edges.push([a, b]);
  };
  const topologies = [...data.topologies].sort((x, y) => byName(x.name, y.name));
  for (const t of topologies) {
    const tk = `topology:${t.name}`;
    const m = members.get(t.name);
    if (!m) continue;
    for (const id of m.databases) {
      const server = serverByProfile.get(id);
      if (server) {
        add(tk, `server:${id}`, "linked", true);
        add(tk, `database:${id}`, "linked", false);
      } else {
        add(tk, `database:${id}`, "linked", true);
      }
    }
    for (const id of m.ssh) add(tk, `ssh:${id}`, "linked", true);
  }
  for (const s of data.servers) {
    if (!dbIds.has(s.profile_id)) continue;
    const sk = `server:${s.profile_id}`;
    const state: LinkState = s.state === "linked" ? "linked" : s.state;
    add(sk, `database:${s.profile_id}`, state, true);
    if (sshIds.has(s.ssh_connection_id)) add(sk, `ssh:${s.ssh_connection_id}`, state, true);
  }
  return { links, edges };
}

/** The focused card, its neighbours in the hierarchy, as keys. Empty without a focus. */
export function relatedKeys(graph: MapGraph, focus: string | null): Set<string> {
  const out = new Set<string>();
  if (!focus) return out;
  out.add(focus);
  for (const [a, b] of graph.edges) {
    if (a === focus) out.add(b);
    else if (b === focus) out.add(a);
  }
  return out;
}

export type DrawnLink = MapLink & { emphasized: boolean };

/** Below this width of the map itself (not the window) the two base areas stack and only the
 * focused card's lines are drawn. */
export const NARROW_PX = 600;

/** The links to draw: all of them when there are at most LINK_ALL_MAX (those between the focused
 * card and its related cards emphasized), otherwise only the emphasized ones. A narrow map
 * (`narrow`) always draws only the emphasized ones (none without a focus). */
export function visibleLinks(graph: MapGraph, focus: string | null, narrow = false): DrawnLink[] {
  const related = relatedKeys(graph, focus);
  const all = graph.links.map((l) => ({ ...l, emphasized: focus !== null && related.has(l.a) && related.has(l.b) }));
  if (narrow || graph.links.length > LINK_ALL_MAX) return all.filter((l) => l.emphasized);
  return all;
}

/** A card or another thing a line must not cross. `clear` (px) is the room a line keeps from
 * it on either side: a tier's heading with its count, and its Add button, so a line never
 * squeezes between a heading and its count or runs along a button. */
export type Box = { left: number; top: number; width: number; height: number; clear?: number };
export type Point = { x: number; y: number };

/** How far a line runs in the gap under or over a card before it turns; every gap in the map is
 * at least twice this wide. */
export const LINK_STUB = 4;
/** How far from a card's side a vertical lane runs. */
const LANE_OFFSET = 6;
/** The room a line keeps from a heading (with its count) or an Add button (Box.clear); less than
 * half the 24 px gutter between the database and SSH areas, so the gutter's middle stays a lane. */
export const LANE_CLEAR = 10;
/** A line enters the lower card straight down where its lane is over the card at least this far
 * from the card's sides (clear of the rounded corners). */
const PORT_INSET = 16;

const overlaps = (lo: number, hi: number, a: number, b: number) => lo < b && hi > a;

/** True when the segment (axis-aligned) passes through the inside of the box (touching is fine). */
function crosses(p: Point, q: Point, o: Box): boolean {
  const x0 = Math.min(p.x, q.x);
  const x1 = Math.max(p.x, q.x);
  const y0 = Math.min(p.y, q.y);
  const y1 = Math.max(p.y, q.y);
  const right = o.left + o.width;
  const bottom = o.top + o.height;
  if (x0 === x1) return x0 > o.left && x0 < right && overlaps(y0, y1, o.top, bottom);
  if (y0 === y1) return y0 > o.top && y0 < bottom && overlaps(x0, x1, o.left, right);
  return overlaps(x0, x1, o.left, right) && overlaps(y0, y1, o.top, bottom);
}

const clear = (points: Point[], obstacles: Box[]) => {
  for (let i = 1; i < points.length; i++) {
    for (const o of obstacles) if (crosses(points[i - 1], points[i], o)) return false;
  }
  return true;
};

/** The box grown by its clearance on both sides. */
const padded = (o: Box): Box => (o.clear ? { left: o.left - o.clear, top: o.top, width: o.width + 2 * o.clear, height: o.height } : o);

/** The corner points of an orthogonal route from the bottom centre of the upper box to the top of
 * the lower one (the boxes are swapped when `from` is the lower one). It leaves in the gap under
 * the upper card, runs sideways there, and goes down a lane that no obstacle (any card, heading,
 * count, button or hint, `obstacles`) crosses or comes nearer than its `clear`: straight when that
 * is free, else the free lane nearest to both ends (the middle of a gap counts as a lane), the one
 * nearer the lower card first. Where the lane is over the lower card it drops straight into it;
 * otherwise it turns in the gap just above the card to reach its top centre. The outer lane left
 * or right of every obstacle is always free (clearance does not apply there). */
export function routePoints(from: Box, to: Box, obstacles: Box[] = []): Point[] {
  const [up, down] = from.top <= to.top ? [from, to] : [to, from];
  const x1 = up.left + up.width / 2;
  const y1 = up.top + up.height;
  const x2 = down.left + down.width / 2;
  const y2 = down.top;
  const start = { x: x1, y: y1 };
  const end = { x: x2, y: y2 };
  if (y2 - y1 < 2 * LINK_STUB) return x1 === x2 ? [start, end] : [start, { x: x1, y: (y1 + y2) / 2 }, { x: x2, y: (y1 + y2) / 2 }, end];
  const ya = y1 + LINK_STUB;
  const yb = y2 - LINK_STUB;
  const roomy = obstacles.map(padded);
  let minLeft = Math.min(up.left, down.left);
  let maxRight = Math.max(up.left + up.width, down.left + down.width);
  for (const o of obstacles) {
    minLeft = Math.min(minLeft, o.left);
    maxRight = Math.max(maxRight, o.left + o.width);
  }
  const outerLeft = minLeft - LANE_OFFSET;
  const outerRight = maxRight + LANE_OFFSET;
  const lanes = new Set<number>([x1, x2]);
  for (const o of roomy) {
    lanes.add(o.left - LANE_OFFSET);
    lanes.add(o.left + o.width + LANE_OFFSET);
  }
  // The middle of each gap between an obstacle's right side and the nearest left side after it.
  const lefts = [...new Set(obstacles.map((o) => o.left))].sort((a, b) => a - b);
  for (const o of obstacles) {
    const right = o.left + o.width;
    const next = lefts.find((l) => l > right);
    if (next !== undefined) lanes.add((right + next) / 2);
  }
  const inside = [...lanes].filter((x) => x > outerLeft && x < outerRight);
  const ranked = inside.sort((a, b) => (Math.abs(a - x1) + Math.abs(a - x2)) - (Math.abs(b - x1) + Math.abs(b - x2)) || Math.abs(a - x2) - Math.abs(b - x2) || a - b);
  const overLower = (x: number) => x >= down.left + PORT_INSET && x <= down.left + down.width - PORT_INSET;
  const route = (x: number): Point[] => {
    if (x === x1 && x === x2) return [start, end];
    if (x === x2) return [start, { x: x1, y: ya }, { x: x2, y: ya }, end];
    if (overLower(x)) return [start, { x: x1, y: ya }, { x, y: ya }, { x, y: y2 }];
    return [start, { x: x1, y: ya }, { x, y: ya }, { x, y: yb }, { x: x2, y: yb }, end];
  };
  // Drop repeated points and the middle point of a straight run.
  const simple = (pts: Point[]) => {
    const out: Point[] = [];
    for (const p of pts) {
      const last = out[out.length - 1];
      if (last && last.x === p.x && last.y === p.y) continue;
      const prev = out[out.length - 2];
      if (prev && last && ((prev.x === last.x && last.x === p.x) || (prev.y === last.y && last.y === p.y))) out.pop();
      out.push(p);
    }
    return out;
  };
  for (const x of ranked) {
    const pts = simple(route(x));
    if (clear(pts, roomy)) return pts;
  }
  const outer = [outerLeft, outerRight].sort((a, b) => (Math.abs(a - x1) + Math.abs(a - x2)) - (Math.abs(b - x1) + Math.abs(b - x2)) || a - b);
  for (const x of outer) {
    const pts = simple(route(x));
    if (clear(pts, obstacles)) return pts;
  }
  // Tight layouts (a gap narrower than the clearance everywhere): the nearest lane that crosses nothing.
  for (const x of ranked) {
    const pts = simple(route(x));
    if (clear(pts, obstacles)) return pts;
  }
  return simple(route(outerLeft));
}

const r1 = (n: number) => Math.round(n * 10) / 10;

/** An SVG path through the corner points with rounded corners of at most `radius`. */
export function roundedPath(points: Point[], radius = 5): string {
  if (points.length === 0) return "";
  let d = `M${r1(points[0].x)} ${r1(points[0].y)}`;
  for (let i = 1; i < points.length; i++) {
    const cur = points[i];
    const prev = points[i - 1];
    const next = points[i + 1];
    if (!next) { d += `L${r1(cur.x)} ${r1(cur.y)}`; continue; }
    const inLen = Math.abs(cur.x - prev.x) + Math.abs(cur.y - prev.y);
    const outLen = Math.abs(next.x - cur.x) + Math.abs(next.y - cur.y);
    const r = Math.min(radius, inLen / 2, outLen / 2);
    const sgn = (n: number) => Math.sign(n);
    const a = { x: cur.x - sgn(cur.x - prev.x) * r, y: cur.y - sgn(cur.y - prev.y) * r };
    const b = { x: cur.x + sgn(next.x - cur.x) * r, y: cur.y + sgn(next.y - cur.y) * r };
    d += `L${r1(a.x)} ${r1(a.y)}Q${r1(cur.x)} ${r1(cur.y)} ${r1(b.x)} ${r1(b.y)}`;
  }
  return d;
}

/** The line between two cards: bottom centre of the upper one to the top of the lower one,
 * routed around `obstacles` (see routePoints). */
export function routeLink(from: Box, to: Box, obstacles: Box[] = []): string {
  return roundedPath(routePoints(from, to, obstacles));
}
