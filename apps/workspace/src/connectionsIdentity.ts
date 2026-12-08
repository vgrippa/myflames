// What the saved topology identity of each database connection says about its
// cluster (pure; no React, no I/O). The identity is recorded by earlier reads
// (myflames/connection_groups.py identity_from_report, stored by
// workspace_store.record_topology_identity): nothing here guesses from names,
// hosts or ports, and nothing opens a session.
import type { ConnDatabase, ConnSsh, ConnTopology } from "./connectionsModel";

/** The saved `topology_identity` of a profile; absent fields were never recorded. */
export type TopologyIdentity = {
  server_uuid?: string;
  gr_group_name?: string;
  cluster_kind?: string;
  cluster_name?: string;
  cluster_id?: string;
  clusterset_id?: string;
  clusterset_name?: string;
  wsrep_cluster_uuid?: string;
  wsrep_node_uuid?: string;
  member_role?: string;
  source_uuids?: string[];
  router_hosts?: string[];
  recorded_at?: string;
};

export type ClusterKind = "galera" | "pxc" | "innodb_cluster" | "group_replication" | "clusterset" | "replication";

export const CLUSTER_LABEL: Record<ClusterKind, string> = {
  galera: "Galera",
  pxc: "Percona XtraDB Cluster",
  innodb_cluster: "InnoDB Cluster",
  group_replication: "Group Replication",
  clusterset: "InnoDB ClusterSet",
  replication: "Replication",
};

export const KIND_NOT_READ = "Kind not read yet";

export type ClusterFact = {
  kind: ClusterKind;
  /** The saved identity field that names the cluster, and its value. */
  field: "wsrep_cluster_uuid" | "gr_group_name" | "cluster_id" | "clusterset_id";
  value: string;
  /** The cluster's name as recorded ("" when none was recorded). */
  name: string;
};

const text = (v: unknown): string => (typeof v === "string" ? v : "");
const list = (v: unknown): string[] => (Array.isArray(v) ? v.filter((x): x is string => typeof x === "string" && x !== "") : []);

/** Keep only the recorded identity fields this module reads; anything else is dropped. */
export function cleanIdentity(raw: unknown): TopologyIdentity | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const r = raw as Record<string, unknown>;
  const out: TopologyIdentity = {};
  for (const key of ["server_uuid", "gr_group_name", "cluster_kind", "cluster_name", "cluster_id", "clusterset_id",
    "clusterset_name", "wsrep_cluster_uuid", "wsrep_node_uuid", "member_role", "recorded_at"] as const) {
    if (text(r[key])) out[key] = text(r[key]);
  }
  if (Array.isArray(r.source_uuids)) out.source_uuids = list(r.source_uuids);
  if (Array.isArray(r.router_hosts)) out.router_hosts = list(r.router_hosts);
  return Object.keys(out).length ? out : null;
}

/** The cluster one member's saved identity names, or null when none was recorded. */
export function memberCluster(id: TopologyIdentity | null | undefined): ClusterFact | null {
  if (!id) return null;
  if (id.clusterset_id) return { kind: "clusterset", field: "clusterset_id", value: id.clusterset_id, name: id.clusterset_name || "" };
  const kind = id.cluster_kind;
  if (id.wsrep_cluster_uuid && (!kind || kind === "galera" || kind === "pxc")) {
    return { kind: kind === "pxc" ? "pxc" : "galera", field: "wsrep_cluster_uuid", value: id.wsrep_cluster_uuid, name: id.cluster_name || "" };
  }
  if (id.cluster_id && (!kind || kind === "innodb_cluster")) {
    return { kind: "innodb_cluster", field: "cluster_id", value: id.cluster_id, name: id.cluster_name || "" };
  }
  if (id.gr_group_name && (!kind || kind === "group_replication" || kind === "innodb_cluster")) {
    return { kind: kind === "innodb_cluster" ? "innodb_cluster" : "group_replication", field: "gr_group_name", value: id.gr_group_name, name: id.cluster_name || "" };
  }
  return null;
}

/** True when another member's saved identity lists this member as a replication source. */
function isSourceOf(db: ConnDatabase, members: ConnDatabase[]): boolean {
  const uuid = db.identity?.server_uuid;
  return !!uuid && members.some((m) => m.id !== db.id && (m.identity?.source_uuids ?? []).includes(uuid));
}

const isReplica = (db: ConnDatabase) => (db.identity?.source_uuids ?? []).length > 0;

export type TopologyCluster = { kind: ClusterKind; label: string; name: string };

/** The kind and name the members' saved identities agree on, or null ("Kind not read yet"). */
export function topologyCluster(members: ConnDatabase[]): TopologyCluster | null {
  if (members.length === 0) return null;
  const facts = members.map((m) => memberCluster(m.identity));
  const first = facts[0];
  if (first && facts.every((f) => f && f.kind === first.kind && f.field === first.field && f.value === first.value)) {
    const names = new Set(facts.map((f) => f!.name));
    return { kind: first.kind, label: CLUSTER_LABEL[first.kind], name: names.size === 1 ? first.name : "" };
  }
  // Replication: no member names a cluster, and every member is a replica or a
  // source of another member, as their saved source lists say.
  if (members.length > 1 && facts.every((f) => f === null)
    && members.every((m) => isReplica(m) || isSourceOf(m, members))) {
    return { kind: "replication", label: CLUSTER_LABEL.replication, name: "" };
  }
  return null;
}

export type MemberRole = { role: string | null; at: string | null };

/** A member's last known role from saved identities (null when none is recorded)
 * and the time of its last recorded read. */
export function memberRole(db: ConnDatabase, members: ConnDatabase[]): MemberRole {
  const at = db.identity?.recorded_at || null;
  const fact = memberCluster(db.identity);
  if (fact && (fact.kind === "galera" || fact.kind === "pxc")) return { role: "node", at };
  if (fact && (fact.kind === "innodb_cluster" || fact.kind === "group_replication" || fact.kind === "clusterset")) {
    const recorded = db.identity?.member_role?.toLowerCase();
    if (recorded === "primary" || recorded === "secondary") return { role: recorded, at };
  }
  const source = isSourceOf(db, members);
  const replica = isReplica(db);
  return { role: source && replica ? "source and replica" : source ? "source" : replica ? "replica" : null, at };
}

/** "Last read <date time>" in the viewer's locale; null when nothing was recorded or the time is not valid. */
export function lastRead(at: string | null): string | null {
  if (!at) return null;
  const when = new Date(at);
  if (Number.isNaN(when.getTime())) return null;
  return `Last read ${when.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })}`;
}

function hostOnly(raw: string): string {
  let host = raw.trim();
  if (host.startsWith("[")) return host.slice(1, host.indexOf("]") > 0 ? host.indexOf("]") : undefined).trim().toLowerCase();
  const colon = host.lastIndexOf(":");
  if (colon > 0 && host.indexOf(":") === colon) host = host.slice(0, colon);
  return host.trim().toLowerCase();
}

/** The host part of an SSH connection's user@host:port target. */
export function sshHostOf(ssh: ConnSsh): string {
  if (ssh.host) return ssh.host;
  const at = ssh.target.lastIndexOf("@");
  let host = at >= 0 ? ssh.target.slice(at + 1) : ssh.target;
  if (host.startsWith("[")) return host.slice(1, host.indexOf("]") > 0 ? host.indexOf("]") : undefined);
  const colon = host.lastIndexOf(":");
  if (colon > 0 && host.indexOf(":") === colon) host = host.slice(0, colon);
  return host;
}

/** In an InnoDB Cluster topology, "Router host" when the members' saved identity
 * lists a router on the SSH host, otherwise "SSH host"; null in any other topology. */
export function sshMemberLabel(ssh: ConnSsh, topologyKind: ClusterKind | null, members: ConnDatabase[]): string | null {
  if (topologyKind !== "innodb_cluster" && topologyKind !== "clusterset") return null;
  const host = hostOnly(sshHostOf(ssh));
  const routers = new Set(members.flatMap((m) => m.identity?.router_hosts ?? []).map(hostOnly).filter(Boolean));
  return host && routers.has(host) ? "Router host" : "SSH host";
}

export type ClusterSuggestion = ClusterFact & {
  label: string;
  /** Saved database connections whose identity names this cluster (two or more). */
  profile_ids: string[];
  /** A topology name to start the editor with. */
  suggested_name: string;
};

/** Saved database connections that one cluster holds but that are not all in one topology. */
export function clusterSuggestions(databases: ConnDatabase[], topologies: ConnTopology[] = []): ClusterSuggestion[] {
  const groups = new Map<string, { fact: ClusterFact; ids: string[] }>();
  for (const db of databases) {
    const fact = memberCluster(db.identity);
    if (!fact) continue;
    const key = `${fact.field}\u0000${fact.value}`;
    const g = groups.get(key);
    if (g) {
      g.ids.push(db.id);
      if (!g.fact.name && fact.name) g.fact = fact;
    } else groups.set(key, { fact, ids: [db.id] });
  }
  const taken = new Set(topologies.map((t) => t.name));
  const out: ClusterSuggestion[] = [];
  for (const { fact, ids } of groups.values()) {
    if (ids.length < 2) continue;
    const homes = new Set(ids.map((id) => databases.find((d) => d.id === id)?.topology ?? ""));
    if (homes.size === 1 && !homes.has("")) continue;
    const label = CLUSTER_LABEL[fact.kind];
    const base = (fact.name || label).slice(0, 80).trim() || label;
    let name = base;
    for (let n = 2; taken.has(name); n += 1) name = `${base.slice(0, 75)} ${n}`;
    out.push({ ...fact, label, profile_ids: [...ids].sort(), suggested_name: name });
  }
  return out.sort((a, b) => a.suggested_name.localeCompare(b.suggested_name));
}

/** "InnoDB Cluster · prod" for a cluster, or "Kind not read yet". */
export function clusterText(c: { label: string; name: string } | null): string {
  return c ? (c.name ? `${c.label} · ${c.name}` : c.label) : KIND_NOT_READ;
}

/** The database members of a topology, in member order, from every saved database connection. */
export function membersOf(topology: ConnTopology, databases: ConnDatabase[]): ConnDatabase[] {
  const byId = new Map(databases.map((d) => [d.id, d]));
  return topology.profile_ids.map((id) => byId.get(id)).filter((d): d is ConnDatabase => d !== undefined);
}
