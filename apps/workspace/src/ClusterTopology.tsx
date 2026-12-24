// ClusterTopology: an interactive picture of the cluster the connection in use
// belongs to. Every group member is a card joined to one line, the group
// (Galera's component, Group Replication's group); a configured Galera node
// that is not in the component stands on that line as a dashed placeholder;
// InnoDB Cluster read replicas hang below it apart from the group, on dashed
// neutral links, and routers under them. Motion marks observed healthy group
// membership, not transaction rate. Each state is drawn
// three ways, never by color alone: the state word beside its shape (a check
// for OK, a dot for Watch, a triangle for Problem, a ring for not judged), the
// card's edge, and the member's link to the group (solid while it takes part,
// dashed and broken when it does not). Queues and flow control are plain text
// on the card. Selecting a card selects the member (or router) in the
// inspector; arrow keys move between cards. An InnoDB ClusterSet has its own
// zoomable level (ClusterSetMap); this map draws the one cluster the report
// belongs to.
import { useState, type ReactNode } from "react";
import type { Profile } from "./api";
import { ContextMenu, moveRowFocus, type TableContextAction, type Selection, type Tone } from "./kit";
import { copyToClipboardResult } from "./clipboard";
import { engineName } from "./OpsShared";
import {
  flowPercent, isGalera, isReadReplica, kindLabel, memberDetached, memberNoun, peerReadOnNode, stateWord,
  type ClusterMember, type ClusterPeer, type ClusterReport, type ClusterRouter, type ClusterSet, type ClusterSetCluster,
  type ClusterSetInstance,
} from "./clusterApi";
import "./cluster.css";
import "./readyset.css";
import { ServerGlyph } from "./TopologyPresentation";
import { UpstreamTopologyTiers } from "./UpstreamTopologyTiers";

const ROLE_WORD: Record<string, string> = { PRIMARY: "Primary", SECONDARY: "Secondary", READ_REPLICA: "Read replica" };
const TONE_WORD: Record<Tone, string> = { ok: "OK", watch: "Watch", problem: "Problem", unknown: "Not judged", info: "No threshold", off: "Off" };

export const memberKey = (m: ClusterMember) => m.key;
export const routerKey = (r: ClusterRouter, i: number) => `router:${r.id ?? i}`;

/** Glossary lines for the terms the place shows (progressive-ux: on hover
 * and focus, never as visible paragraphs). */
export const GLOSSARY = {
  component: "Primary component: the group of Galera nodes that holds a majority and accepts writes. A node outside it (non-Primary) refuses most queries.",
  flow: "Flow control paused: the share of time replication waited because a node fell behind, since the provider's statistics were last reset.",
  tolerates: "Failures tolerated: how many more members can fail (crash or partition) before the rest lose the majority and stop accepting writes.",
  galeraQueues: "Receive queue: write sets waiting to be applied on this node. Send queue: write sets waiting to be sent.",
  grQueues: "Queue: transactions waiting for certification (conflict checks). Applier: transactions certified and waiting to be applied.",
  ports: "RW: the read-write port, routed to the primary. RO: the read-only port, routed to secondaries. RW split: one port that sends reads and writes apart.",
};

function count(value: unknown): string {
  return typeof value === "number" ? value.toLocaleString() : "?";
}

/** The state's shape and word: a check for OK, a dot for Watch, a triangle
 * for Problem, a ring for not judged. The same mark on cards, in the Members
 * table and in the inspector. */
export function ClusterMark({ tone, label, title }: { tone: Tone; label: string; title?: string }) {
  return (
    <span className={`cluster-mark is-${tone}`} title={title}>
      <span className="cluster-shape" aria-hidden="true" />
      {label}
    </span>
  );
}

/** One line of queue and flow-control text for a card, from measured fields only. */
export function memberFlow(report: ClusterReport, m: ClusterMember): string {
  const mt = m.metrics || {};
  if (isGalera(report)) {
    if (!m.local) return "In the component · not read here";
    if (report.galera?.wsrep_on && /^(off|0)$/i.test(report.galera.wsrep_on)) return "Queues are hidden while wsrep_on is OFF";
    return `Receive queue ${count(mt.local_recv_queue)} · send ${count(mt.local_send_queue)} · flow control paused ${flowPercent(mt.flow_control_paused)}`;
  }
  if (isReadReplica(m)) return m.local ? "Replicates asynchronously over read_replica_replication" : "Replicates asynchronously, not a group member";
  if (m.state === "MISSING") return "Not in the group";
  if (!("transactions_in_queue" in mt)) return m.state_source === "metadata" ? "State is read on that member" : "No queue figures";
  return `Queue ${count(mt.transactions_in_queue)} · applier ${count(mt.applier_queue)}`;
}

/** Canonical direct address, excluding hosts whose meaning depends on where
 * they are reached. URL also normalizes expanded IPv6 and numeric IPv4 forms. */
function suggestionHost(value: string): string {
  const raw = value.trim().toLowerCase().replace(/^\[|\]$/g, "").replace(/\.$/, "");
  if (!raw || /[\\\s/@?#%]/.test(raw)) return "";
  let host: string;
  try {
    host = new URL(`http://${raw.includes(":") ? `[${raw}]` : raw}`).hostname.replace(/^\[|\]$/g, "").replace(/\.$/, "");
  } catch { return ""; }
  if (host === "localhost" || host.endsWith(".localhost")) return "";
  let firstOctet: number;
  if (host.includes(":")) {
    // URL has canonicalized IPv6 to hex. Expand it once to recognize the
    // compatible, mapped and translated IPv4 prefixes regardless of spelling.
    const [start, end] = host.split("::");
    const left = start ? start.split(":").map((word) => parseInt(word, 16)) : [];
    const right = end ? end.split(":").map((word) => parseInt(word, 16)) : [];
    const words = end === undefined ? left : [...left, ...Array(8 - left.length - right.length).fill(0), ...right];
    const compatible = words.slice(0, 6).every((word) => word === 0);
    const mapped = words.slice(0, 5).every((word) => word === 0) && words[5] === 0xffff;
    const translated = words.slice(0, 4).every((word) => word === 0) && words[4] === 0xffff && words[5] === 0;
    if (!compatible && !mapped && !translated) return host;
    firstOctet = words[6] >> 8;
  } else firstOctet = /^\d+\.\d+\.\d+\.\d+$/.test(host) ? Number(host.split(".")[0]) : NaN;
  // Also covers :: and ::1 through their IPv4-compatible representation.
  return firstOctet === 0 || firstOctet === 127 ? "" : host;
}

function profileIdentity(value: unknown): string | undefined {
  return typeof value === "string" && /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(value)
    ? value.toLowerCase() : undefined;
}

function memberProfile(uuid: string | null, host: string | null, port: number,
  profiles?: Profile[], groupName?: string,
  identityFields: ("server_uuid" | "wsrep_node_uuid")[] = ["server_uuid", "wsrep_node_uuid"]): Profile | undefined {
  if (!profiles?.length) return undefined;
  // An open topology limits navigation to its members. On a single
  // connection, the same identity and safe-address rules apply to all saved profiles.
  const candidates = groupName ? profiles.filter((p) => (p.group || "").trim() === groupName) : profiles;
  const identity = profileIdentity(uuid);
  const identities = (p: Profile) => identityFields.map((field) => profileIdentity(p.topology_identity?.[field]));
  const verified = identity ? candidates.filter((p) =>
    identities(p).includes(identity)) : [];
  if (verified.length) return verified.length === 1 ? verified[0] : undefined;
  const address = suggestionHost(host || "");
  if (!address) return undefined;
  const matches = candidates.filter((p) => !p.ssh_host && suggestionHost(p.host) === address && p.port === port &&
    // An address cannot replace any recorded node identity, even when the
    // member omitted its UUID or reported an invalid one.
    !p.topology_identity?.server_uuid && !p.topology_identity?.wsrep_node_uuid);
  return matches.length === 1 ? matches[0] : undefined;
}

/** Prefer one verified identity within the current scope; an address is only a
 * fallback for a unique direct, non-local saved endpoint without recorded identity. */
export function matchingProfile(m: ClusterMember, profiles?: Profile[], groupName?: string): Profile | undefined {
  return m.local ? undefined : memberProfile(m.uuid, m.host, m.port || 3306, profiles, groupName);
}

/** Menus and tables share the same saved-connection navigation gate. */
export function clusterMemberMenu(m: ClusterMember, profiles: Profile[] | undefined, groupName: string | undefined,
  current: boolean, onSwitchConnection?: (id: string) => void, onClusterActions?: () => void,
  copy: (text: string) => unknown = copyToClipboardResult): TableContextAction[] {
  const match = current ? matchingProfile(m, profiles, groupName) : undefined;
  const reason = !current ? "Refresh the connection in use first." : m.local ? "This connection is already in use."
    : !match ? (groupName ? "No saved connection matches in this topology." : "No saved connection matches safely.") : !onSwitchConnection ? "Connection switching is unavailable." : "";
  const name = Array.from((match?.name || "").replace(/[\r\n\t]+/g, " "));
  const preview = name.length > 36 ? `${name.slice(0, 35).join("")}…` : name.join("");
  return [
    { label: match ? `Use \u2068${preview}\u2069` : "Use saved connection",
      title: match ? `Use \u2068${match.name}\u2069` : undefined, disabled: !!reason, hint: reason || undefined,
      onClick: () => { if (!reason && match) onSwitchConnection?.(match.id); } },
    { label: "Cluster actions…", disabled: !current || !onClusterActions,
      hint: !current ? "Refresh the connection in use first." : !onClusterActions ? "Cluster actions require a topology." : undefined,
      onClick: () => { if (current) onClusterActions?.(); } },
    { divider: true },
    { label: "Copy address", onClick: () => { void copy(memberAddress(m)); } },
    { label: "Copy UUID", disabled: !m.uuid, hint: !m.uuid ? "UUID not reported." : undefined, onClick: () => { if (m.uuid) void copy(m.uuid); } },
  ];
}

export function clusterRouterMenu(r: ClusterRouter, copy: (text: string) => unknown = copyToClipboardResult): TableContextAction[] {
  return [
    { label: "Copy address", disabled: !r.address, hint: !r.address ? "Address not reported." : undefined, onClick: () => { if (r.address) void copy(r.address); } },
    { label: "Copy ports", disabled: !Object.keys(r.ports).length, hint: !Object.keys(r.ports).length ? "Ports not reported." : undefined,
      onClick: () => { void copy(Object.entries(r.ports).map(([key, value]) => `${key}: ${value}`).join("\n")); } },
  ];
}

/** Resolve the backend's store-owned hint by exact ID and current consent. */
export function fixProfile(profileId: string | null | undefined, groupName?: string, profiles?: Profile[]): Profile | undefined {
  if (!profileId || !groupName) return undefined;
  return profiles?.find((p) => p.id === profileId && (p.group || "").trim() === groupName);
}

/** The engine and version a card or row names: the member's own (Group
 * Replication) or this server's (the connected node). Percona XtraDB Cluster
 * is PXC here (the summary names the product); another Galera node's version
 * is not visible, so nothing is shown. */
export function memberEngine(report: ClusterReport, m: ClusterMember): string {
  const engine = report.kind === "pxc" ? "PXC" : report.engine === "mariadb" ? "MariaDB" : "MySQL";
  // A Group Replication member reports only its version: on a Percona Server
  // group the other members' product is not read, so only the local one is named.
  if (m.version && m.local && (report.flavor === "percona" || report.flavor === "villagesql") && report.kind !== "pxc")
    return engineName(report.engine, m.version, report.server_product, report.server_base);
  if (m.version) return (report.flavor === "percona" || report.flavor === "villagesql") && report.kind !== "pxc" ? m.version : `${engine} ${m.version}`;
  if (m.local) return report.kind === "pxc" ? `${engine} ${report.server_version || ""}`.trim() : engineName(report.engine, report.server_version, report.server_product, report.server_base);
  return "";
}

/** The full engine and version, for titles and the inspector. */
export function memberEngineFull(report: ClusterReport, m: ClusterMember): string {
  const short = memberEngine(report, m);
  return report.kind === "pxc" && short ? short.replace(/^PXC/, "Percona XtraDB Cluster") : short;
}

/** host:port, or the host alone when no port is reported (Galera port 0;
 * a note explains it), as the CLI prints it (cluster.address_text). */
export function memberAddress(m: ClusterMember): string {
  if (m.host) return m.port ? `${m.host.includes(":") ? `[${m.host}]` : m.host}:${m.port}` : m.host;
  return m.address || "Address not reported";
}

/** The accessible name of a card: name, marker, role, state, the tone only
 * when the state word does not already say it, the address when it differs.
 * *word* overrides the state phrase (a node read through the group). */
export function memberLabel(m: ClusterMember, localWord: string | null, word?: string, tone?: Tone): string {
  const role = m.role ? ROLE_WORD[m.role] || m.role : "";
  const state = word ?? stateWord(m);
  const status = tone ?? m.status;
  const address = memberAddress(m);
  return [m.name, m.local && localWord ? localWord.toLowerCase() : "", role !== state ? role : "", state,
    status === "unknown" ? "" : TONE_WORD[status], address !== m.name ? address : ""].filter(Boolean).join(", ");
}

/** The engine and version of a node read through its saved connection. */
export function peerEngine(report: ClusterReport, peer: ClusterPeer): string {
  const engine = report.kind === "pxc" ? "PXC" : report.engine === "mariadb" ? "MariaDB" : "MySQL";
  return peer.version ? `${engine} ${peer.version}` : engine;
}

/** The full version line of a peer read, for titles. */
export function peerEngineFull(report: ClusterReport, peer: ClusterPeer): string {
  const short = peerEngine(report, peer);
  const product = report.kind === "pxc" ? short.replace(/^PXC/, "Percona XtraDB Cluster") : short;
  return peer.provider_version ? `${product} · Galera provider ${peer.provider_version}` : product;
}

/** The card's own-state line for a node read through its saved connection:
 * desync and the last committed seqno, and where the read happened. */
export function peerFlow(peer: ClusterPeer): string {
  return [
    peer.desync === null ? "" : `Desync ${peer.desync ? "ON" : "OFF"}`,
    typeof peer.last_committed === "number" ? `last committed ${peer.last_committed.toLocaleString()}` : "",
    `read on ${peer.profile_name || "its saved connection"}`,
  ].filter(Boolean).join(" · ");
}

/** The mark's tone for a peer-read node: the verdicts Cluster computed on
 * that node's own read (its findings) over the state's own tone (Synced is
 * OK, Donor/Desynced a watch, the rest not judged). A read missing required
 * fields has no verdict from the backend, whatever the state word says. */
export function peerTone(peer: ClusterPeer): Tone {
  if (peer.incomplete.length > 0) return "unknown";
  const state = peer.state === "Synced" ? "ok" as Tone : peer.state === "Donor/Desynced" ? "watch" as Tone : "unknown" as Tone;
  if (peer.findings.some((f) => f.status === "problem")) return "problem";
  if (peer.findings.some((f) => f.status === "watch")) return "watch";
  return state;
}

function nodesText(size: number, expected: number | null, noun: string): string {
  const total = expected && expected !== size ? ` of ${expected}` : "";
  return `${size}${total} ${(expected || size) === 1 ? noun : `${noun}s`}`;
}

function groupLine(report: ClusterReport): { text: string; broken: boolean } {
  const c = report.cluster;
  const parts: string[] = [];
  const tolerance = c.failures_tolerated !== null ? `tolerates ${c.failures_tolerated} ${c.failures_tolerated === 1 ? "failure" : "failures"}` : "";
  if (isGalera(report)) {
    parts.push(c.component ? `${c.component} component` : "Component unknown");
    if (c.size !== null) parts.push(nodesText(c.size, c.expected_size, "node"));
    if (tolerance) parts.push(tolerance);
    return { text: parts.join(" · "), broken: c.quorum === false };
  }
  const me = report.members.find((m) => m.local);
  parts.push(c.topology === "multi_primary" ? "Multi-primary group" : c.topology === "single_primary" ? "Single-primary group" : "Group");
  if (me && isReadReplica(me)) parts.push("not visible from a read replica");
  else if (c.quorum === true) parts.push("quorum");
  else if (c.quorum === false) parts.push("no quorum");
  else parts.push("not visible from this member");
  if (tolerance) parts.push(tolerance);
  return { text: parts.join(" · "), broken: c.quorum === false };
}

/** A saved connection for an instance of another cluster (host:port). */
export function instanceProfile(inst: ClusterSetInstance, profiles?: Profile[], groupName?: string): Profile | undefined {
  if (!inst.address) return memberProfile(inst.server_uuid, null, 3306, profiles, groupName, ["server_uuid"]);
  const match = /^(?:\[([^\]]+)\]|([^:]+))(?::(\d+))?$/.exec(inst.address.trim());
  // A malformed address cannot erase a known identity, but cannot choose an
  // endpoint either. Unbracketed IPv6 is not interpreted as host:port.
  if (!match) return memberProfile(inst.server_uuid, null, 3306, profiles, groupName, ["server_uuid"]);
  const host = match[1] || match[2];
  const port = match[3] ? Number(match[3]) : 3306;
  return memberProfile(inst.server_uuid, host, port, profiles, groupName, ["server_uuid"]);
}

/** What the arrow to a replica cluster says and how it is drawn. */
export type ClusterSetLink = { text: string; tone: Tone; broken: boolean };

/** What the arrow to a replica cluster says: the channel when this member
 * runs it, else the relation only. */
export function clusterSetLinkText(cs: ClusterSet, c: ClusterSetCluster): ClusterSetLink {
  if (c.invalidated) return { text: "Invalidated · not replicating", tone: "problem", broken: true };
  const ch = c.local ? cs.channel : null;
  if (!ch) return { text: "clusterset_replication", tone: "unknown", broken: false };
  const receiver = ch.receiver_state || "?";
  const applier = ch.applier_state || "?";
  const error = ch.last_error_number ? ` · error ${ch.last_error_number}` : "";
  const off = receiver === "OFF" || applier === "OFF";
  const tone: Tone = off || (ch.last_error_number && receiver !== "CONNECTING") ? "problem"
    : receiver === "CONNECTING" ? "watch" : receiver === "ON" && applier === "ON" ? "ok" : "unknown";
  return { text: `clusterset_replication · receiver ${receiver} · applier ${applier}${error}`, tone, broken: off };
}

function Card({ selection, rowKey, className, label, children }: {
  selection?: Selection; rowKey: string; className: string; label: string; children: ReactNode;
}) {
  const selected = selection?.key === rowKey;
  return (
    <button
      type="button"
      className={`cluster-card ${className}${selected ? " is-selected" : ""}`}
      data-row-key={rowKey}
      data-row-axis="both"
      aria-pressed={selected}
      aria-label={label}
      onClick={() => selection?.select(rowKey, true)}
      onKeyDown={(e) => {
        const next = moveRowFocus(e, "button.cluster-card[data-row-key]", ".cluster-map");
        if (next?.dataset.rowKey) selection?.select(next.dataset.rowKey, false);
      }}
    >
      {children}
    </button>
  );
}

/** The marker on the member this report was read from: "This connection"
 * while the report is the connection in use's, "Read here" on a report kept
 * from another connection or from before a failed read. */
export type LocalMarker = { word: string; title?: string };

function MemberCard({ report, m, selection, marker, hasUse = false, peers }: {
  report: ClusterReport; m: ClusterMember; selection?: Selection; marker: LocalMarker; hasUse?: boolean;
  /** The group's own reads of the members (member_key to row), on a Group connection. */
  peers?: Map<string, ClusterPeer>;
}) {
  const peer = !m.local ? peers?.get(m.key) : undefined;
  const peerRead = !!peer && peerReadOnNode(peer);
  // A read missing required fields has no verdict: the card names the
  // missing fields instead of a healthy mark.
  const peerMissing = peerRead && peer ? peer.incomplete : [];
  const detached = memberDetached(m);
  const tone: Tone = peerRead && peer ? peerTone(peer) : m.status;
  const role = m.role ? ROLE_WORD[m.role] || m.role : null;
  const word = stateWord(m);
  const galeraUnread = isGalera(report) && !m.local && !m.state && !peerRead;
  const markLabel = galeraUnread ? "In the component · not read here"
    : peerMissing.length ? `Missing ${peerMissing.join(", ")}`
      : peerRead && peer ? peer.state || "Read on that node" : word;
  const engine = peerRead && peer && peer.version ? peerEngine(report, peer) : memberEngine(report, m);
  const engineTitle = peerRead && peer && peer.version ? peerEngineFull(report, peer) : memberEngineFull(report, m);
  const flow = peerRead && peer ? peerFlow(peer) : memberFlow(report, m);
  const replica = isReadReplica(m);
  return (
    <Card
      selection={selection}
      rowKey={m.key}
      className={`tone-${tone}${detached ? " is-detached" : ""}${m.local ? " is-local" : ""}${replica ? " is-replica" : ""}${hasUse ? " has-use" : ""}`}
      label={memberLabel(m, marker.word, peerRead && peer
        ? `${peerMissing.length ? `missing ${peerMissing.join(", ")}` : peer.state || "Read"}, read on ${peer.profile_name}`
        : undefined, peerRead ? tone : undefined)}
    >
      <span className="cluster-card-head">
        <ServerGlyph />
        {role && role !== word ? <span className={`cluster-role is-${(m.role || "").toLowerCase()}`}>{role}</span>
          : <span className="cluster-role is-node">{replica ? "Read replica" : memberNoun(report)}</span>}
      </span>
      <strong className="cluster-name" title={m.name}>{m.name}</strong>
      {memberAddress(m) !== m.name && <span className="cluster-meta" title={memberAddress(m)}>{memberAddress(m)}</span>}
      {engine && <span className="cluster-meta" title={engineTitle}>{engine}</span>}
      <ClusterMark tone={tone} label={markLabel} />
      {!galeraUnread && <span className="cluster-flow" title={isGalera(report) ? GLOSSARY.galeraQueues : GLOSSARY.grQueues}>{flow}</span>}
      {m.local && <span className="cluster-local" title={marker.title}>{marker.word}</span>}
    </Card>
  );
}

export function ClusterTopology({ report, selection, marker = { word: "This connection" }, profiles, onSwitchConnection, onOpenReadyset, onOpenProxySql, groupName, peers, onClusterActions }: {
  report: ClusterReport; selection?: Selection; marker?: LocalMarker; onClusterActions?: () => void;
  profiles?: Profile[]; onSwitchConnection?: (id: string) => void;
  onOpenReadyset?: () => void; onOpenProxySql?: () => void;
  /** A Group connection: a card's Use suggestion names only the group's members. */
  groupName?: string;
  /** On a Group connection, the members' own reads (member_key to row):
   * a read node shows its own state instead of "not read here". */
  peers?: Map<string, ClusterPeer>;
}) {
  const [menu, setMenu] = useState<{ key: string; x: number; y: number; opener: HTMLElement } | null>(null);
  const openMenu = (event: React.MouseEvent<HTMLElement> | React.KeyboardEvent<HTMLElement>) => {
    const card = (event.target as HTMLElement).closest<HTMLElement>(".cluster-card[data-row-key]");
    if (!card) return;
    event.preventDefault(); event.stopPropagation();
    const rect = card.getBoundingClientRect();
    setMenu({ key: card.dataset.rowKey!, opener: card, x: "clientX" in event ? event.clientX : rect.left, y: "clientY" in event ? event.clientY : rect.bottom });
  };
  const line = groupLine(report);
  const routers = report.kind === "innodb_cluster" ? report.routers : [];
  const group = report.members.filter((m) => !isReadReplica(m));
  const replicas = report.members.filter(isReadReplica);
  const missing = isGalera(report) ? report.galera?.missing || [] : [];
  const noun = memberNoun(report);
  const current = marker.word === "This connection";
  const menuMember = menu && report.members.find((m) => m.key === menu.key);
  const menuRouter = menu && routers.find((r, i) => routerKey(r, i) === menu.key);
  const menuActions = menuMember ? clusterMemberMenu(menuMember, profiles, groupName, current, onSwitchConnection, onClusterActions)
    : menuRouter ? clusterRouterMenu(menuRouter) : [];

  return (
    <figure onContextMenu={openMenu} onKeyDown={(event) => {
      if (event.key === "ContextMenu" || (event.shiftKey && event.key === "F10")) openMenu(event);
    }} data-motion={current ? "on" : "off"} className="cluster-topology" aria-label={`${kindLabel(report)} topology`}>
      {menu && menuActions.length > 0 && <ContextMenu {...menu} label="Cluster item actions" actions={menuActions}
        header={<strong><bdi>{menuMember ? menuMember.name : menuRouter?.name || menuRouter?.address}</bdi></strong>} className="has-facts"
        onClose={() => setMenu(null)} />}
      <UpstreamTopologyTiers
        tiers={report.topology_tiers}
        onSwitchConnection={current ? onSwitchConnection : undefined}
        onOpenReadyset={current ? onOpenReadyset : undefined}
        onOpenProxySql={current ? onOpenProxySql : undefined}
      />
      <div className="cluster-map" data-rows="">
        <div className="cluster-group">
          <ul className="cluster-members" aria-label={`${noun}s`}>
            {group.map((m) => {
              const match = !m.local && onSwitchConnection ? matchingProfile(m, profiles, groupName) : undefined;
              return (
                <li key={m.key} className={`cluster-node${memberDetached(m) ? " is-detached" : ""}`}>
                  <MemberCard report={report} m={m} selection={selection} marker={marker} hasUse={!!match} peers={peers} />
                  {match && onSwitchConnection && (
                    <button
                      type="button"
                      className="text-button cluster-use-node"
                      onClick={() => onSwitchConnection(match.id)}
                    >
                      Use {match.name}
                    </button>
                  )}
                  <span className={`cluster-stem${memberDetached(m) ? " is-broken" : !line.broken && m.status === "ok" ? " is-active" : ""}`} aria-hidden="true" />
                </li>
              );
            })}
            {missing.map((name) => (
              <li key={`missing:${name}`} className="cluster-node is-detached is-placeholder">
                <div className="cluster-card tone-watch is-detached is-placeholder" role="group"
                  aria-label={`${name}, configured in wsrep_cluster_address, not in the component`}>
                  <span className="cluster-card-head"><span className="cluster-role is-node">{noun}</span></span>
                  <strong className="cluster-name" title={name}>{name}</strong>
                  <ClusterMark tone="watch" label="Not in the component" />
                  <span className="cluster-flow">Named in wsrep_cluster_address</span>
                </div>
                <span className="cluster-stem is-broken" aria-hidden="true" />
              </li>
            ))}
          </ul>
          <div className={`cluster-bus${line.broken ? " is-broken" : ""}`}>
            <span className="cluster-bus-line" aria-hidden="true" />
            <span className="cluster-bus-label" title={isGalera(report) ? GLOSSARY.component : GLOSSARY.tolerates}>
              {line.broken && <span className="cluster-shape is-problem" aria-hidden="true" />}
              {line.text}
            </span>
          </div>
        </div>
        {replicas.length > 0 && (
          <div className="cluster-replicas">
            <span className="cluster-row-label">Read replicas · asynchronous, not group members</span>
            <ul className="cluster-members is-replicas" aria-label="Read replicas">
              {replicas.map((m) => (
                <li key={m.key} className="cluster-node is-replica">
                  <span className="cluster-stem is-async" aria-hidden="true" />
                  <MemberCard report={report} m={m} selection={selection} marker={marker} />
                </li>
              ))}
            </ul>
          </div>
        )}
        {routers.length > 0 && (
          <ul className="cluster-routers" aria-label="Routers">
            {routers.map((r, i) => {
              const key = routerKey(r, i);
              const ports = [r.ports.RWEndpoint && `RW ${r.ports.RWEndpoint}`, r.ports.ROEndpoint && `RO ${r.ports.ROEndpoint}`,
                r.ports.RWSplitEndpoint && `RW split ${r.ports.RWSplitEndpoint}`].filter(Boolean).join(" · ");
              return (
                <li key={key} className="cluster-node is-router">
                  <span className="cluster-stem" aria-hidden="true" />
                  <Card selection={selection} rowKey={key} className="tone-unknown is-router"
                    label={[r.name || r.address || "Router", r.product, r.version, ports].filter(Boolean).join(", ")}>
                    <span className="cluster-card-head"><span className="cluster-role is-router">Router</span></span>
                    <strong className="cluster-name">{r.name || r.address || "Router"}</strong>
                    <span className="cluster-meta">{[r.product, r.version].filter(Boolean).join(" ") || "Version not recorded"}</span>
                    <span className="cluster-flow" title={GLOSSARY.ports}>{ports || "Ports not recorded"}</span>
                  </Card>
                </li>
              );
            })}
          </ul>
        )}
      </div>
    </figure>
  );
}
