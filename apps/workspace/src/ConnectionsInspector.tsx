// Presentational inspector for the Connections area (Home > Connections):
// displays details, related items (clickable via onSelect) and actions for a
// selected database connection, SSH connection, server connection, or topology.
// Reads saved metadata from props only; never opens a session or calls the API.
import type { ReactNode } from "react";
import { SafetyTags, TypeDot } from "./Connections";
import { Icon } from "./components";
import type {
  ConnDatabase,
  ConnKind,
  ConnRef,
  ConnServer,
  ConnSsh,
  ConnTopology,
  ConnectionsData,
  LinkState,
} from "./connectionsModel";
import type { SshAuth } from "./filesApi";
import { Fields, InspectorSection, StatusPill, type Tone } from "./kit";
import {
  CLUSTER_LABEL, clusterText, lastRead, memberCluster, memberRole, membersOf, sshMemberLabel, topologyCluster,
  type ClusterSuggestion,
} from "./connectionsIdentity";

export type InspectorActions = {
  onUse(profileId: string): void;
  onEditDatabase(profileId: string): void;
  onLinkSsh(profileId: string): void;
  onEditSsh(sshId: string): void;
  onOpenFiles(sshId: string): void;
  onDeleteDatabase(profileId: string): void;
  onDeleteSsh(sshId: string): void;
  onRemoveLink(profileId: string): void;
  onOpenTopology(name: string): void;
  onEditTopology(name: string): void;
  onNewTopology(member: ConnRef): void;
  onDeleteTopology(name: string): void;
  /** Open the topology editor pre-filled with a cluster's saved database connections. */
  onCreateTopologyFrom(suggestion: ClusterSuggestion): void;
  onSelect(ref: ConnRef): void;
};

export type ConnectionsInspectorProps = {
  item: ConnRef;
  data: ConnectionsData;
  /** Clusters whose saved database connections are not in one topology together. */
  suggestions?: ClusterSuggestion[];
  activeProfileId: string | null;
  activeTopology: string | null;
  busy?: boolean;
  actions: InspectorActions;
};

const KIND_LABEL: Record<ConnKind, string> = {
  database: "Database connection",
  ssh: "SSH connection",
  server: "Server connection",
  topology: "Topology",
};

const SSH_AUTH_LABEL: Record<SshAuth, string> = {
  agent: "SSH agent or keys",
  key: "Key file",
  password: "Password",
};

function linkStatePill(state: LinkState): { tone: Tone; label: string } {
  switch (state) {
    case "linked":
      return { tone: "ok", label: "Linked" };
    case "stale":
      return { tone: "watch", label: "Stale" };
    case "missing":
      return { tone: "problem", label: "Missing" };
  }
}

function linkStateExplanation(state: LinkState): string {
  if (state === "stale") {
    return "The database connection's address changed after this link was saved; link it again.";
  }
  if (state === "missing") {
    return "The SSH connection was deleted.";
  }
  return "";
}

/** When the Cluster place's Galera node SSH settings and the Remote management
 * link of one database connection differ, which one applies and how to fix it. */
export function galeraNote(server: ConnServer, data: ConnectionsData): { text: string; fix: "link" | "cluster" } | null {
  const g = server.galera;
  if (!g) return null;
  const name = (id: string | null) => {
    const ssh = id ? data.ssh.find((s) => s.id === id) : undefined;
    return ssh ? sshDisplayName(ssh) : id ? "a deleted SSH connection" : "no SSH connection";
  };
  if (server.source === "galera") {
    return {
      text: `These are the Cluster place's Galera node SSH settings (${name(g.ssh_connection_id)}); this database connection has no Remote management link, so service control and host reads have no SSH connection.${g.state === "stale" ? " The node settings also belong to an earlier address or topology, so Cluster node operations do not use them." : ""}`,
      fix: "link",
    };
  }
  if (g.state === "stale") {
    return {
      text: `The Galera node SSH settings belong to an earlier address or topology, so Cluster node operations do not use them; Remote management uses ${name(server.ssh_connection_id)}. Save Node access again in the Cluster place.`,
      fix: "cluster",
    };
  }
  if (g.ssh_connection_id !== server.ssh_connection_id) {
    return {
      text: `Cluster node operations use ${name(g.ssh_connection_id)} (Galera node SSH settings); Remote management uses ${name(server.ssh_connection_id)}${server.state === "stale" ? ", whose link is stale" : ""}. Link the SSH connection again so both use one.`,
      fix: "link",
    };
  }
  if (server.state === "stale") {
    return {
      text: `Cluster node operations use ${name(g.ssh_connection_id)} (Galera node SSH settings); the Remote management link is stale because the database connection's address changed.`,
      fix: "link",
    };
  }
  return null;
}

function dbDisplayName(db: ConnDatabase): string {
  return db.name || db.target || db.id;
}

function sshDisplayName(ssh: ConnSsh): string {
  return ssh.name || ssh.target || ssh.id;
}

function serverDisplayName(
  server: ConnServer,
  db: ConnDatabase | undefined,
  ssh: ConnSsh | undefined,
): string {
  const left = db ? dbDisplayName(db) : server.profile_id;
  if (!ssh) return left;
  return `${left} · ${sshDisplayName(ssh)}`;
}

function RelatedButton({
  icon,
  title,
  detail,
  badge,
  onClick,
}: {
  icon: "database" | "key" | "server" | "topology";
  title: string;
  detail?: string;
  badge?: ReactNode;
  onClick: () => void;
}) {
  return (
    <button type="button" className="conn-inspector-rel-button" onClick={onClick}>
      <span className="conn-inspector-rel-icon" aria-hidden="true">
        <Icon name={icon} size={14} />
      </span>
      <span className="conn-inspector-rel-text">
        <span className="conn-inspector-rel-title">{title}</span>
        {detail && <span className="conn-inspector-rel-detail">{detail}</span>}
      </span>
      {badge && <span className="conn-inspector-rel-badge">{badge}</span>}
      <span className="conn-inspector-rel-chevron" aria-hidden="true">
        <Icon name="disclosure" size={12} />
      </span>
    </button>
  );
}

function InspectorHeading({
  kind,
  name,
  inUse,
}: {
  kind: ConnKind;
  name: string;
  inUse?: boolean;
}) {
  return (
    <header className="conn-inspector-head">
      <div className="conn-inspector-eyebrow">
        <span className="conn-inspector-kind">{KIND_LABEL[kind]}</span>
        {inUse && <StatusPill tone="ok" label="In use" />}
      </div>
      <h3 className="conn-inspector-name">{name}</h3>
    </header>
  );
}

function ClusterSuggestionSection({
  suggestion,
  busy,
  onCreate,
}: {
  suggestion: ClusterSuggestion;
  busy: boolean;
  onCreate: (s: ClusterSuggestion) => void;
}) {
  return (
    <InspectorSection title="Same cluster">
      <p className="hint" data-testid="conn-inspector-suggestion">
        {suggestion.profile_ids.length} saved database connections were read in the same {suggestion.label}
        {suggestion.name ? ` (${suggestion.name})` : ""} but are not in one topology together.
      </p>
      <div className="button-row">
        <button
          type="button"
          className="button"
          data-action="create-topology-from-cluster"
          disabled={busy}
          onClick={() => onCreate(suggestion)}
        >
          Create topology from this cluster
        </button>
      </div>
    </InspectorSection>
  );
}

function DatabaseInspector({
  db,
  data,
  suggestion,
  isActive,
  busy,
  actions,
}: {
  db: ConnDatabase;
  data: ConnectionsData;
  suggestion?: ClusterSuggestion;
  isActive: boolean;
  busy: boolean;
  actions: InspectorActions;
}) {
  const server = data.servers.find((s) => s.profile_id === db.id);
  const linkedSsh = server ? data.ssh.find((s) => s.id === server.ssh_connection_id) : undefined;
  const topologyName = db.topology.trim();
  const topology = topologyName ? data.topologies.find((t) => t.name === topologyName) : undefined;
  const resolvedType = db.type === "development" ? "development" : "production";
  const topoMembers = topology ? membersOf(topology, data.databases) : [db];
  const fact = memberCluster(db.identity);
  const cluster = fact
    ? { label: CLUSTER_LABEL[fact.kind], name: fact.name }
    : topology
      ? topologyCluster(topoMembers)
      : (db.identity?.source_uuids ?? []).length > 0
        ? { label: CLUSTER_LABEL.replication, name: "" }
        : null;
  const role = memberRole(db, topoMembers);
  const readAt = lastRead(role.at);

  return (
    <>
      <InspectorHeading kind="database" name={dbDisplayName(db)} inUse={isActive} />
      <InspectorSection title="Details">
        <Fields
          label="Database connection details"
          rows={[
            ["Target", <code className="conn-inspector-code">{db.target || "No host set"}</code>],
            ["Type", <SafetyTags type={resolvedType} readOnly={db.read_only} />],
            ["Read-only", db.read_only ? "Yes (changes refused)" : "No"],
            ["Cluster", <span data-testid="conn-inspector-cluster">{clusterText(cluster)}</span>],
            role.role && ["Last known role", <span data-testid="conn-inspector-role">{role.role}</span>],
            readAt && ["Last read", readAt.replace(/^Last read /, "")],
          ]}
        />
      </InspectorSection>
      {suggestion && (
        <ClusterSuggestionSection suggestion={suggestion} busy={busy} onCreate={actions.onCreateTopologyFrom} />
      )}
      <InspectorSection title="Server connection">
        {server ? (
          <ul className="conn-inspector-rel-list">
            <li>
              <RelatedButton
                icon="server"
                title={serverDisplayName(server, db, linkedSsh)}
                detail={server.unit || (linkedSsh ? linkedSsh.target : "SSH connection deleted")}
                badge={<StatusPill {...linkStatePill(server.state)} quiet />}
                onClick={() => actions.onSelect({ kind: "server", profile_id: server.profile_id })}
              />
            </li>
          </ul>
        ) : (
          <p className="hint conn-inspector-none">No SSH connection linked.</p>
        )}
      </InspectorSection>
      <InspectorSection title="Topology">
        {topologyName ? (
          <ul className="conn-inspector-rel-list">
            <li>
              <RelatedButton
                icon="topology"
                title={topology ? topology.name : topologyName}
                detail={
                  topology
                    ? `${topology.profile_ids.length} database, ${topology.ssh_ids.length} SSH`
                    : undefined
                }
                onClick={() =>
                  actions.onSelect({ kind: "topology", name: topology ? topology.name : topologyName })
                }
              />
            </li>
          </ul>
        ) : (
          <p className="hint conn-inspector-none">Not in a topology.</p>
        )}
      </InspectorSection>
      <div className="conn-inspector-actions button-row" role="group" aria-label="Database connection actions">
        <button
          type="button"
          className="button primary"
          data-action="use"
          disabled={busy}
          onClick={() => actions.onUse(db.id)}
        >
          Use
        </button>
        <button
          type="button"
          className="button"
          data-action="edit-database"
          disabled={busy}
          onClick={() => actions.onEditDatabase(db.id)}
        >
          Edit…
        </button>
        <button
          type="button"
          className="button"
          data-action="link-ssh"
          disabled={busy}
          onClick={() => actions.onLinkSsh(db.id)}
        >
          Link SSH connection…
        </button>
        <button
          type="button"
          className="button"
          data-action="topology"
          disabled={busy}
          onClick={() =>
            topologyName
              ? actions.onEditTopology(topologyName)
              : actions.onNewTopology({ kind: "database", id: db.id })
          }
        >
          Topology…
        </button>
        <button
          type="button"
          className="button danger"
          data-action="delete-database"
          disabled={busy}
          onClick={() => actions.onDeleteDatabase(db.id)}
        >
          Delete…
        </button>
      </div>
    </>
  );
}

function SshInspector({
  ssh,
  data,
  busy,
  actions,
}: {
  ssh: ConnSsh;
  data: ConnectionsData;
  busy: boolean;
  actions: InspectorActions;
}) {
  const servers = data.servers.filter((s) => s.ssh_connection_id === ssh.id);
  const topologyName = ssh.topology.trim();
  const topology = topologyName ? data.topologies.find((t) => t.name === topologyName) : undefined;
  const topoMembers = topology ? membersOf(topology, data.databases) : [];
  const cluster = topology ? topologyCluster(topoMembers) : null;
  const hostLabel = sshMemberLabel(ssh, cluster?.kind ?? null, topoMembers);

  return (
    <>
      <InspectorHeading kind="ssh" name={sshDisplayName(ssh)} />
      <InspectorSection title="Details">
        <Fields
          label="SSH connection details"
          rows={[
            ["Target", <code className="conn-inspector-code">{ssh.target || "No host set"}</code>],
            ["Authentication", SSH_AUTH_LABEL[ssh.auth] || ssh.auth],
            hostLabel && ["Role in topology", <span data-testid="conn-inspector-ssh-role">{hostLabel}</span>],
          ]}
        />
      </InspectorSection>
      <InspectorSection title="Server connections">
        {servers.length > 0 ? (
          <ul className="conn-inspector-rel-list">
            {servers.map((srv) => {
              const db = data.databases.find((d) => d.id === srv.profile_id);
              return (
                <li key={srv.profile_id}>
                  <RelatedButton
                    icon="server"
                    title={serverDisplayName(srv, db, ssh)}
                    detail={srv.unit || (db ? db.target : undefined)}
                    badge={<StatusPill {...linkStatePill(srv.state)} quiet />}
                    onClick={() => actions.onSelect({ kind: "server", profile_id: srv.profile_id })}
                  />
                </li>
              );
            })}
          </ul>
        ) : (
          <p className="hint conn-inspector-none">Not linked to any database connection.</p>
        )}
      </InspectorSection>
      <InspectorSection title="Topology">
        {topologyName ? (
          <ul className="conn-inspector-rel-list">
            <li>
              <RelatedButton
                icon="topology"
                title={topology ? topology.name : topologyName}
                detail={
                  topology
                    ? `${topology.profile_ids.length} database, ${topology.ssh_ids.length} SSH`
                    : undefined
                }
                onClick={() =>
                  actions.onSelect({ kind: "topology", name: topology ? topology.name : topologyName })
                }
              />
            </li>
          </ul>
        ) : (
          <p className="hint conn-inspector-none">Not in a topology.</p>
        )}
      </InspectorSection>
      <div className="conn-inspector-actions button-row" role="group" aria-label="SSH connection actions">
        <button
          type="button"
          className="button"
          data-action="edit-ssh"
          disabled={busy}
          onClick={() => actions.onEditSsh(ssh.id)}
        >
          Edit…
        </button>
        <button
          type="button"
          className="button primary"
          data-action="open-files"
          disabled={busy}
          onClick={() => actions.onOpenFiles(ssh.id)}
        >
          Open in File transfer
        </button>
        <button
          type="button"
          className="button"
          data-action="topology"
          disabled={busy}
          onClick={() =>
            topologyName
              ? actions.onEditTopology(topologyName)
              : actions.onNewTopology({ kind: "ssh", id: ssh.id })
          }
        >
          Topology…
        </button>
        <button
          type="button"
          className="button danger"
          data-action="delete-ssh"
          disabled={busy}
          onClick={() => actions.onDeleteSsh(ssh.id)}
        >
          Delete…
        </button>
      </div>
    </>
  );
}

function ServerInspector({
  server,
  data,
  suggestion,
  isActive,
  busy,
  actions,
}: {
  server: ConnServer;
  data: ConnectionsData;
  suggestion?: ClusterSuggestion;
  isActive: boolean;
  busy: boolean;
  actions: InspectorActions;
}) {
  const db = data.databases.find((d) => d.id === server.profile_id);
  const ssh = data.ssh.find((s) => s.id === server.ssh_connection_id);
  const topologyName = db?.topology.trim() || "";
  const topology = topologyName ? data.topologies.find((t) => t.name === topologyName) : undefined;
  const fromGalera = server.source === "galera";
  const explanation = fromGalera ? "" : linkStateExplanation(server.state);
  const statePill = linkStatePill(server.state);
  const galera = galeraNote(server, data);

  return (
    <>
      <InspectorHeading
        kind="server"
        name={serverDisplayName(server, db, ssh)}
        inUse={isActive}
      />
      {explanation && (
        <p className={`conn-inspector-warning is-${server.state}`} role="note">
          <Icon name="warning" size={14} />
          <span>{explanation}</span>
        </p>
      )}
      {galera && (
        <div className="conn-inspector-warning is-stale" role="note" data-testid="conn-inspector-galera-note">
          <Icon name="warning" size={14} />
          <div className="conn-inspector-warning-body">
            <span>{galera.text}</span>
            {galera.fix === "link" && db && (
              <button type="button" className="text-button" data-action="fix-galera-link" disabled={busy}
                onClick={() => actions.onLinkSsh(server.profile_id)}>
                Link SSH connection again…
              </button>
            )}
            {galera.fix === "cluster" && topologyName && (
              <button type="button" className="text-button" data-action="fix-galera-cluster" disabled={busy}
                onClick={() => actions.onOpenTopology(topologyName)}>
                Open {topologyName}…
              </button>
            )}
          </div>
        </div>
      )}
      {suggestion && (
        <ClusterSuggestionSection suggestion={suggestion} busy={busy} onCreate={actions.onCreateTopologyFrom} />
      )}
      <InspectorSection title="Details">
        <Fields
          label="Server connection details"
          rows={[
            ["Settings from", <span data-testid="conn-inspector-settings-from">{fromGalera
              ? "Galera node SSH settings (Cluster, Node access)"
              : server.galera ? "Remote management and Galera node SSH settings" : "Remote management"}</span>],
            ["Link state", <StatusPill tone={statePill.tone} label={statePill.label} />],
            [
              "Service unit",
              server.unit ? (
                <code className="conn-inspector-code">{server.unit}</code>
              ) : (
                <span className="conn-inspector-muted">Auto-detect</span>
              ),
            ],
            db && ["Database target", <code className="conn-inspector-code">{db.target || "No host set"}</code>],
            db && [
              "Type",
              <SafetyTags
                type={db.type === "development" ? "development" : "production"}
                readOnly={db.read_only}
              />,
            ],
            ssh && ["SSH target", <code className="conn-inspector-code">{ssh.target || "No host set"}</code>],
          ]}
        />
      </InspectorSection>
      <InspectorSection title="Related connections">
        <ul className="conn-inspector-rel-list">
          {db ? (
            <li>
              <RelatedButton
                icon="database"
                title={dbDisplayName(db)}
                detail={db.name && db.target && db.name !== db.target ? db.target : "Database connection"}
                badge={
                  <TypeDot
                    type={db.type === "development" ? "development" : "production"}
                    readOnly={db.read_only}
                  />
                }
                onClick={() => actions.onSelect({ kind: "database", id: db.id })}
              />
            </li>
          ) : (
            <li className="hint conn-inspector-none">Database connection not found.</li>
          )}
          {ssh ? (
            <li>
              <RelatedButton
                icon="key"
                title={sshDisplayName(ssh)}
                detail={ssh.name && ssh.target && ssh.name !== ssh.target ? ssh.target : "SSH connection"}
                onClick={() => actions.onSelect({ kind: "ssh", id: ssh.id })}
              />
            </li>
          ) : (
            <li className="hint conn-inspector-none">
              {server.state === "missing" ? "SSH connection unavailable." : "The SSH connection was deleted."}
            </li>
          )}
          {topologyName && (
            <li>
              <RelatedButton
                icon="topology"
                title={topology ? topology.name : topologyName}
                detail="Topology"
                onClick={() =>
                  actions.onSelect({ kind: "topology", name: topology ? topology.name : topologyName })
                }
              />
            </li>
          )}
        </ul>
      </InspectorSection>
      <div className="conn-inspector-actions button-row" role="group" aria-label="Server connection actions">
        <button
          type="button"
          className="button primary"
          data-action="use"
          disabled={busy || !db}
          onClick={() => actions.onUse(server.profile_id)}
        >
          Use
        </button>
        <button
          type="button"
          className="button"
          data-action="edit-database"
          disabled={busy || !db}
          onClick={() => actions.onEditDatabase(server.profile_id)}
        >
          Edit database connection…
        </button>
        <button
          type="button"
          className="button"
          data-action="edit-ssh"
          disabled={busy || !ssh}
          title={!ssh ? "The SSH connection was deleted." : undefined}
          onClick={() => actions.onEditSsh(server.ssh_connection_id)}
        >
          Edit SSH connection…
        </button>
        {server.state !== "linked" && db && !galera?.fix && (
          <button
            type="button"
            className="button"
            data-action="link-ssh"
            disabled={busy}
            onClick={() => actions.onLinkSsh(server.profile_id)}
          >
            Link SSH connection…
          </button>
        )}
        {!fromGalera && (
          <button
            type="button"
            className="button danger"
            data-action="remove-link"
            disabled={busy}
            onClick={() => actions.onRemoveLink(server.profile_id)}
          >
            Remove link…
          </button>
        )}
      </div>
    </>
  );
}

function TopologyInspector({
  topology,
  data,
  suggestion,
  isActive,
  busy,
  actions,
}: {
  topology: ConnTopology;
  data: ConnectionsData;
  suggestion?: ClusterSuggestion;
  isActive: boolean;
  busy: boolean;
  actions: InspectorActions;
}) {
  const dbById = new Map(data.databases.map((d) => [d.id, d]));
  const sshById = new Map(data.ssh.map((s) => [s.id, s]));
  const serverByProfileId = new Map(data.servers.map((s) => [s.profile_id, s]));
  const serverMemberCount = topology.profile_ids.filter((id) => serverByProfileId.has(id)).length;
  const resolvedType = topology.type === "development" ? "development" : "production";
  const members = membersOf(topology, data.databases);
  const cluster = topologyCluster(members);

  return (
    <>
      <InspectorHeading kind="topology" name={topology.name} inUse={isActive} />
      <InspectorSection title="Details">
        <Fields
          label="Topology details"
          rows={[
            ["Kind", <span data-testid="conn-inspector-topology-kind">{clusterText(cluster)}</span>],
            topology.profile_ids.length > 0 && [
              "Type",
              <SafetyTags type={resolvedType} readOnly={topology.read_only} />,
            ],
            ["Database connections", String(topology.profile_ids.length)],
            serverMemberCount > 0 && ["Server connections", String(serverMemberCount)],
            ["SSH connections", String(topology.ssh_ids.length)],
          ]}
        />
      </InspectorSection>
      {suggestion && (
        <ClusterSuggestionSection suggestion={suggestion} busy={busy} onCreate={actions.onCreateTopologyFrom} />
      )}
      <InspectorSection title={`Database connections (${topology.profile_ids.length})`}>
        {topology.profile_ids.length > 0 ? (
          <ul className="conn-inspector-rel-list">
            {topology.profile_ids.map((id) => {
              const db = dbById.get(id);
              const srv = serverByProfileId.get(id);
              const linkedSsh = srv ? sshById.get(srv.ssh_connection_id) : undefined;
              const detailParts: string[] = [];
              if (db?.target && db.name && db.name !== db.target) detailParts.push(db.target);
              const role = db ? memberRole(db, members) : { role: null, at: null };
              if (role.role) detailParts.push(role.role);
              const readAt = lastRead(role.at);
              if (readAt) detailParts.push(readAt);
              if (srv) {
                detailParts.push(
                  linkedSsh ? `SSH: ${sshDisplayName(linkedSsh)}` : "SSH link missing",
                );
              }
              return (
                <li key={id}>
                  <RelatedButton
                    icon="database"
                    title={db ? dbDisplayName(db) : id}
                    detail={detailParts.join(" · ") || undefined}
                    badge={
                      db ? (
                        <TypeDot
                          type={db.type === "development" ? "development" : "production"}
                          readOnly={db.read_only}
                        />
                      ) : undefined
                    }
                    onClick={() => actions.onSelect({ kind: "database", id })}
                  />
                </li>
              );
            })}
          </ul>
        ) : (
          <p className="hint conn-inspector-none">No database connections.</p>
        )}
      </InspectorSection>
      <InspectorSection title={`SSH connections (${topology.ssh_ids.length})`}>
        {topology.ssh_ids.length > 0 ? (
          <ul className="conn-inspector-rel-list">
            {topology.ssh_ids.map((id) => {
              const ssh = sshById.get(id);
              const hostLabel = ssh ? sshMemberLabel(ssh, cluster?.kind ?? null, members) : null;
              const target = ssh?.name && ssh.target && ssh.name !== ssh.target ? ssh.target : "";
              return (
                <li key={id}>
                  <RelatedButton
                    icon="key"
                    title={ssh ? sshDisplayName(ssh) : id}
                    detail={[hostLabel, target].filter(Boolean).join(" · ") || undefined}
                    onClick={() => actions.onSelect({ kind: "ssh", id })}
                  />
                </li>
              );
            })}
          </ul>
        ) : (
          <p className="hint conn-inspector-none">No SSH connections.</p>
        )}
      </InspectorSection>
      <div className="conn-inspector-actions button-row" role="group" aria-label="Topology actions">
        <button
          type="button"
          className="button primary"
          data-action="open-topology"
          disabled={busy}
          onClick={() => actions.onOpenTopology(topology.name)}
        >
          Open
        </button>
        <button
          type="button"
          className="button"
          data-action="edit-topology"
          disabled={busy}
          onClick={() => actions.onEditTopology(topology.name)}
        >
          Edit topology…
        </button>
        <button
          type="button"
          className="button danger"
          data-action="delete-topology"
          disabled={busy}
          onClick={() => actions.onDeleteTopology(topology.name)}
        >
          Delete topology…
        </button>
      </div>
    </>
  );
}

export default function ConnectionsInspector({
  item,
  data,
  suggestions = [],
  activeProfileId,
  activeTopology,
  busy = false,
  actions,
}: ConnectionsInspectorProps) {
  let body: ReactNode = null;

  if (item.kind === "database") {
    const db = data.databases.find((d) => d.id === item.id);
    body = db ? (
      <DatabaseInspector
        db={db}
        data={data}
        suggestion={suggestions.find((s) => s.profile_ids.includes(db.id))}
        isActive={activeProfileId === db.id}
        busy={busy}
        actions={actions}
      />
    ) : (
      <>
        <InspectorHeading kind="database" name={item.id} />
        <p className="hint">This database connection is no longer saved.</p>
      </>
    );
  } else if (item.kind === "ssh") {
    const ssh = data.ssh.find((s) => s.id === item.id);
    body = ssh ? (
      <SshInspector ssh={ssh} data={data} busy={busy} actions={actions} />
    ) : (
      <>
        <InspectorHeading kind="ssh" name={item.id} />
        <p className="hint">This SSH connection is no longer saved.</p>
      </>
    );
  } else if (item.kind === "server") {
    const server = data.servers.find((s) => s.profile_id === item.profile_id);
    body = server ? (
      <ServerInspector
        server={server}
        data={data}
        suggestion={suggestions.find((s) => s.profile_ids.includes(server.profile_id))}
        isActive={activeProfileId === server.profile_id}
        busy={busy}
        actions={actions}
      />
    ) : (
      <>
        <InspectorHeading kind="server" name={item.profile_id} />
        <p className="hint">This server connection link is no longer saved.</p>
      </>
    );
  } else {
    const topology = data.topologies.find((t) => t.name === item.name);
    body = topology ? (
      <TopologyInspector
        topology={topology}
        data={data}
        suggestion={suggestions.find((s) => topology.profile_ids.some((id) => s.profile_ids.includes(id)))}
        isActive={activeTopology === topology.name}
        busy={busy}
        actions={actions}
      />
    ) : (
      <>
        <InspectorHeading kind="topology" name={item.name} />
        <p className="hint">This topology is no longer saved.</p>
      </>
    );
  }

  return (
    <div className="connections-inspector" data-kind={item.kind}>
      {body}
    </div>
  );
}
