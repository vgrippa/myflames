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

/** The links to draw: all of them when there are at most LINK_ALL_MAX (those between the focused
 * card and its related cards emphasized), otherwise only the emphasized ones. */
export function visibleLinks(graph: MapGraph, focus: string | null): DrawnLink[] {
  const related = relatedKeys(graph, focus);
  const all = graph.links.map((l) => ({ ...l, emphasized: focus !== null && related.has(l.a) && related.has(l.b) }));
  if (graph.links.length <= LINK_ALL_MAX) return all;
  return all.filter((l) => l.emphasized);
}

export type Box = { left: number; top: number; width: number; height: number };

/** A vertical curve from the bottom centre of the upper box to the top centre of the lower one;
 * the boxes are swapped when `from` is the lower one. */
export function linkPath(from: Box, to: Box): string {
  const [up, down] = from.top <= to.top ? [from, to] : [to, from];
  const x1 = up.left + up.width / 2;
  const y1 = up.top + up.height;
  const x2 = down.left + down.width / 2;
  const y2 = down.top;
  const mid = y1 + Math.max(12, (y2 - y1) / 2);
  const r = (n: number) => Math.round(n * 10) / 10;
  return `M${r(x1)} ${r(y1)}C${r(x1)} ${r(mid)} ${r(x2)} ${r(y2 - (mid - y1))} ${r(x2)} ${r(y2)}`;
}
