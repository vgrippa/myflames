// The shared contract of the Connections area (Home > Connections): the four
// kinds of connection object and the props of the presentational views that
// draw them (ConnectionsMap and ConnectionsSections). Connections.tsx builds
// ConnectionsData from saved metadata only; nothing here opens a session.
import type { ConnectionType } from "./api";
import type { SshAuth } from "./filesApi";
import type { ClusterSuggestion, TopologyIdentity } from "./connectionsIdentity";

/** A saved database connection (a profile). */
export type ConnDatabase = {
  id: string;
  name: string;
  /** user@host:port, as connectionTarget() prints it. */
  target: string;
  type: ConnectionType | null;
  read_only: boolean;
  /** Topology name; "" when it is in none. */
  topology: string;
  /** The saved topology identity from earlier reads (connectionsIdentity.ts); null when none. */
  identity?: TopologyIdentity | null;
};

/** A saved SSH connection. */
export type ConnSsh = {
  id: string;
  name: string;
  /** user@host:port of the SSH login. */
  target: string;
  auth: SshAuth;
  /** Topology name; "" when it is in none. */
  topology: string;
  /** The SSH host alone, when known (Router host labels compare it). */
  host?: string;
};

/** linked: endpoint unchanged and SSH connection present; stale: the database
 * connection's endpoint changed since the link was saved; missing: the SSH
 * connection was deleted. */
export type LinkState = "linked" | "stale" | "missing";

/** A server connection: a database connection whose Remote management links
 * an SSH connection on the same host. At most one per database connection. */
export type ConnServer = {
  profile_id: string;
  ssh_connection_id: string;
  /** The systemd unit, when one was saved. */
  unit: string | null;
  state: LinkState;
  /** Where the link comes from: Remote management (default) or only the
   * Cluster place's Galera node SSH settings (Node access). */
  source?: "remote" | "galera";
  /** The Galera node SSH settings of this database connection, when saved. */
  galera?: GaleraNodeSsh | null;
};

/** The Cluster place's per-node SSH settings (Node access), as saved: stale when
 * the node access belongs to an earlier endpoint or topology (Cluster ignores it). */
export type GaleraNodeSsh = { ssh_connection_id: string | null; state: LinkState };

/** A topology: database members (and so their server connections) and SSH members. */
export type ConnTopology = {
  name: string;
  /** The strictest member type. */
  type: ConnectionType | null;
  /** True only when every database member is read-only. */
  read_only: boolean;
  profile_ids: string[];
  ssh_ids: string[];
};

/** One selectable item; a server connection is keyed by its database connection. */
export type ConnRef =
  | { kind: "topology"; name: string }
  | { kind: "server"; profile_id: string }
  | { kind: "database"; id: string }
  | { kind: "ssh"; id: string };

export type ConnKind = ConnRef["kind"];

export type ConnectionsData = {
  databases: ConnDatabase[];
  ssh: ConnSsh[];
  servers: ConnServer[];
  topologies: ConnTopology[];
};

/** Counts per area inside the chosen scope, before the search (the "M" of "N of M"). */
export type ConnTotals = {
  topologies: number;
  servers: number;
  databases: number;
  ssh: number;
  /** Everything saved, regardless of scope: only for "nothing saved at all" checks. */
  saved?: { topologies: number; servers: number; databases: number; ssh: number };
};

/** Active scope and search state passed to presentational views. */
export type ConnFilterState = {
  /** True when the scope is not "All connections". */
  scoped: boolean;
  query: string;
  onClearSearch: () => void;
};

/** Name lookups built from the unfiltered data: a card or row shown through
 * one side only (a server connection whose peer the search hides) still
 * resolves the other side's name, target, type and state. */
export type ConnLookup = {
  databases: Map<string, ConnDatabase>;
  ssh: Map<string, ConnSsh>;
  topologies?: Map<string, ConnTopology>;
};

/** Props of every presentational Connections view. */
export type ConnViewProps = ConnectionsData & {
  /** Lookups over everything saved; when absent the views use the arrays above. */
  lookup?: ConnLookup;
  /** Counts before filtering, for "N of M" badges and filtered empty states. */
  totals?: ConnTotals;
  /** Scope and search state, for filtered empty messages and Clear search. */
  filter?: ConnFilterState;
  selected: ConnRef | null;
  /** The database connection in use, if any (marked "In use"). */
  activeProfileId: string | null;
  /** The topology in use, if any. */
  activeTopology: string | null;
  /** Click, Space or Enter on a map card; click on a list row. */
  onSelect: (ref: ConnRef) => void;
  /** Double click: use a database or server connection, open a topology, edit an SSH connection. */
  onOpen: (ref: ConnRef) => void;
  /** The Add button of one area. */
  onAdd: (kind: ConnKind) => void;
  /** Disable the Add buttons while a save or delete runs. */
  busy?: boolean;
  /** Saved database connections of one cluster that are not in one topology together. */
  suggestions?: ClusterSuggestion[];
  /** Open the topology editor pre-filled with a cluster's saved database connections. */
  onCreateTopologyFrom?: (suggestion: ClusterSuggestion) => void;
};

export function sameRef(a: ConnRef | null, b: ConnRef | null): boolean {
  if (!a || !b || a.kind !== b.kind) return false;
  switch (a.kind) {
    case "topology": return a.name === (b as typeof a).name;
    case "server": return a.profile_id === (b as typeof a).profile_id;
    default: return a.id === (b as { id: string }).id;
  }
}
