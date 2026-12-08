// The Connections area's four kinds of saved connection (Topologies, Server
// connections, Database connections, SSH connections) in a Map or a List view.
// Loaded on demand by Connections.tsx so the entry chunk stays small. It reads
// saved metadata only (profiles, the saved SSH records, the Remote management
// links): it never opens a database or SSH session to draw or list anything.
// The presentational views (ConnectionsMap, ConnectionsSections,
// ConnectionsInspector, ServerLinkSheet) have no API calls; this module owns
// the reads, the selection and every action.
import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { profileGroups, type Profile } from "./api";
import { connectionTarget } from "./Connections";
import { ActionStatus, ConfirmSheet, errorText, useAction, type InspectorContent } from "./kit";
import { sshConnectionDelete, sshConnections, type SshConnection } from "./filesApi";
import { remoteAccessDelete, remoteAccessGet, remoteAccessList, type RemoteLink } from "./remoteApi";
import { targetLabel } from "./SshConnections";
import { ServerConnectionsSection, SshConnectionsSection } from "./ConnectionsSections";
import {
  type ConnectionsData,
  type ConnKind,
  type ConnRef,
  type ConnViewProps,
} from "./connectionsModel";
import type { InspectorActions } from "./ConnectionsInspector";

const ConnectionsMap = lazy(() => import("./ConnectionsMap"));
const ConnectionsInspector = lazy(() => import("./ConnectionsInspector"));
const ServerLinkSheet = lazy(() => import("./ServerLinkSheet").then((m) => ({ default: m.ServerLinkSheet })));
const SshConnectionSheet = lazy(() => import("./SshConnections").then((m) => ({ default: m.SshConnectionSheet })));

/** The File transfer place opens the SSH connection stored under this key. */
const FILES_SELECTED_KEY = "myflames.files.selected";

export type ConnectionsHost = {
  /** The saved database connections (deleted ones already left out). */
  profiles: Profile[];
  activeProfileId: string | null;
  activeTopology: string | null;
  /** A save or delete runs: Add and action buttons wait. */
  busy: boolean;
  view: "map" | "list";
  /** The existing Topologies list and Database connections table, as Connections builds them. */
  topologiesList: ReactNode;
  databasesList: ReactNode;
  use(profileId: string): void;
  editDatabase(profileId: string): void;
  deleteDatabase(profileId: string): void;
  addDatabase(): void;
  openTopology(name: string): void;
  editTopology(name: string): void;
  deleteTopology(name: string): void;
  newTopology(profileIds: string[], sshIds: string[]): void;
  openFiles(): void;
  /** The inspector for the selected item (null: none selected). */
  setInspector(content: InspectorContent | null): void;
  /** A card or row was chosen: Connections closes an open edit form. */
  chosen(): void;
  /** Connections calls these: read the saved records again, select, clear the selection. */
  register(api: { reload(): void; clear(): void; select(ref: ConnRef): void } | null): void;
};

type Read<T> = { items: T; error: string };

export default function ConnectionsHub({ host }: { host: ConnectionsHost }) {
  const { profiles, view, setInspector, register } = host;
  const [sshRead, setSshRead] = useState<Read<SshConnection[]>>({ items: [], error: "" });
  const [linkRead, setLinkRead] = useState<Read<RemoteLink[]>>({ items: [], error: "" });
  const [selected, setSelected] = useState<ConnRef | null>(null);
  const [linkSheet, setLinkSheet] = useState<null | { profileId?: string; sshId?: string }>(null);
  const [sshSheet, setSshSheet] = useState<null | "new" | SshConnection>(null);
  const [deletingSsh, setDeletingSsh] = useState<SshConnection | null>(null);
  const [removingLink, setRemovingLink] = useState<string | null>(null);
  const [reading, setReading] = useState(false);
  const delSsh = useAction("connections-delete-ssh");
  const delLink = useAction("connections-remove-link");
  const readSeq = useRef(0);

  const hostRef = useRef(host);
  hostRef.current = host;
  const choose = useCallback((ref: ConnRef) => { hostRef.current.chosen(); setSelected(ref); }, []);
  const reload = useCallback(async () => {
    const seq = ++readSeq.current;
    setReading(true);
    const [ssh, links] = await Promise.allSettled([sshConnections(), remoteAccessList()]);
    if (seq !== readSeq.current) return;
    setSshRead((prev) => ssh.status === "fulfilled"
      ? { items: Array.isArray(ssh.value.connections) ? ssh.value.connections : [], error: "" }
      : { items: prev.items, error: errorText(ssh.reason) });
    setLinkRead((prev) => links.status === "fulfilled"
      ? { items: Array.isArray(links.value.links) ? links.value.links : [], error: "" }
      : { items: prev.items, error: errorText(links.reason) });
    setReading(false);
  }, []);
  // A new list of saved connections (any save, delete or topology change) reads the rest again.
  useEffect(() => { void reload(); }, [profiles, reload]);
  useEffect(() => {
    register({ reload: () => void reload(), clear: () => setSelected(null), select: choose });
    return () => register(null);
  }, [register, reload]);

  // ---- ConnectionsData: saved metadata only -------------------------------
  const data: ConnectionsData = useMemo(() => {
    const groups = profileGroups(profiles);
    const known = new Set(groups.map((g) => g.name));
    const sshOf = (name: string) => sshRead.items.filter((c) => (c.group || "").trim() === name).map((c) => c.id);
    return {
      databases: profiles.map((p) => ({
        id: p.id,
        name: p.name || connectionTarget(p),
        target: connectionTarget(p),
        type: p.type === "development" ? "development" : p.type === "production" ? "production" : null,
        read_only: p.read_only === true,
        topology: (p.group || "").trim(),
      })),
      // An SSH record naming a topology that has no database member counts as in none.
      ssh: sshRead.items.map((c) => ({
        id: c.id,
        name: c.name || targetLabel(c),
        target: targetLabel(c),
        auth: c.auth,
        topology: known.has((c.group || "").trim()) ? (c.group || "").trim() : "",
      })),
      servers: linkRead.items.filter((l) => profiles.some((p) => p.id === l.profile_id)),
      topologies: groups.map((g) => ({
        name: g.name,
        type: g.type,
        read_only: g.read_only,
        profile_ids: g.profile_ids,
        ssh_ids: sshOf(g.name),
      })),
    };
  }, [profiles, sshRead.items, linkRead.items]);

  // The selected item left the data (deleted, renamed, unlinked): select nothing.
  const exists = (ref: ConnRef) => {
    switch (ref.kind) {
      case "topology": return data.topologies.some((t) => t.name === ref.name);
      case "server": return data.servers.some((s) => s.profile_id === ref.profile_id);
      case "database": return data.databases.some((d) => d.id === ref.id);
      default: return data.ssh.some((s) => s.id === ref.id);
    }
  };
  useEffect(() => {
    if (selected && !reading && !exists(selected)) setSelected(null);
  }, [data, reading]);

  // ---- Actions -------------------------------------------------------------
  const actions: InspectorActions = useMemo(() => ({
    onUse: (id) => hostRef.current.use(id),
    onEditDatabase: (id) => hostRef.current.editDatabase(id),
    onLinkSsh: (id) => setLinkSheet({ profileId: id }),
    onEditSsh: (id) => {
      const c = sshRead.items.find((item) => item.id === id);
      if (c) setSshSheet(c);
    },
    onOpenFiles: (id) => {
      try { localStorage.setItem(FILES_SELECTED_KEY, id); } catch { /* the place opens its last connection */ }
      hostRef.current.openFiles();
    },
    onDeleteDatabase: (id) => hostRef.current.deleteDatabase(id),
    onDeleteSsh: (id) => {
      const c = sshRead.items.find((item) => item.id === id);
      if (c) setDeletingSsh(c);
    },
    onRemoveLink: (profileId) => setRemovingLink(profileId),
    onOpenTopology: (name) => hostRef.current.openTopology(name),
    onEditTopology: (name) => hostRef.current.editTopology(name),
    onNewTopology: (member) => {
      if (member.kind === "ssh") hostRef.current.newTopology([], [member.id]);
      else if (member.kind === "database") hostRef.current.newTopology([member.id], []);
      else if (member.kind === "server") hostRef.current.newTopology([member.profile_id], []);
    },
    onDeleteTopology: (name) => hostRef.current.deleteTopology(name),
    onSelect: choose,
  }), [sshRead.items, choose]);

  const onOpen = (ref: ConnRef) => {
    if (ref.kind === "database") actions.onUse(ref.id);
    else if (ref.kind === "server") actions.onUse(ref.profile_id);
    else if (ref.kind === "topology") actions.onOpenTopology(ref.name);
    else actions.onEditSsh(ref.id);
  };
  const onAdd = (kind: ConnKind) => {
    if (kind === "topology") host.newTopology([], []);
    else if (kind === "server") setLinkSheet({});
    else if (kind === "database") host.addDatabase();
    else setSshSheet("new");
  };
  const busy = host.busy || delSsh.pending || delLink.pending;
  const viewProps: ConnViewProps = {
    ...data,
    selected,
    activeProfileId: host.activeProfileId,
    activeTopology: host.activeTopology,
    onSelect: choose,
    onOpen,
    onAdd,
    busy,
  };

  // ---- The inspector slot of the pane --------------------------------------
  const inspector: InspectorContent | null = useMemo(() => {
    if (!selected || !exists(selected)) return null;
    const title = selected.kind === "topology" ? selected.name
      : selected.kind === "server" ? data.databases.find((d) => d.id === selected.profile_id)?.name || selected.profile_id
      : selected.kind === "database" ? data.databases.find((d) => d.id === selected.id)?.name || selected.id
      : data.ssh.find((s) => s.id === selected.id)?.name || selected.id;
    const kind = selected.kind === "topology" ? "Topology" : selected.kind === "server" ? "Server connection"
      : selected.kind === "database" ? "Database connection" : "SSH connection";
    return {
      key: `${selected.kind}:${selected.kind === "topology" ? selected.name : selected.kind === "server" ? selected.profile_id : selected.id}`,
      title,
      meta: kind,
      body: (
        <Suspense fallback={<p role="status">Loading details…</p>}>
          <ConnectionsInspector item={selected} data={data} activeProfileId={host.activeProfileId}
            activeTopology={host.activeTopology} busy={busy} actions={actions} />
        </Suspense>
      ),
    };
  }, [selected, data, host.activeProfileId, host.activeTopology, busy, actions]);
  useEffect(() => { setInspector(inspector); }, [inspector, setInspector]);
  useEffect(() => () => setInspector(null), [setInspector]);

  // ---- Delete an SSH connection, remove a link -----------------------------
  function dropSsh() {
    const target = deletingSsh;
    if (!target) return;
    void delSsh.run(
      async () => { await sshConnectionDelete(target.id); await reload(); },
      { pending: `Deleting SSH connection ${target.name}…`, done: () => `SSH connection ${target.name} deleted.` },
    ).then((res) => { if (res.ok) setDeletingSsh(null); });
  }
  function dropLink() {
    const profileId = removingLink;
    if (!profileId) return;
    void delLink.run(
      async () => {
        const current = await remoteAccessGet(profileId);
        if (current.access) await remoteAccessDelete({ profile_id: profileId, expect_revision: current.access.revision });
        await reload();
      },
      { pending: "Removing the link…", done: () => "Link removed. Both connections stay." },
    ).then((res) => { if (res.ok) setRemovingLink(null); });
  }

  const retry = (what: string, error: string) => (
    <p role="alert" className="error connections-read-error" data-testid="connections-read-error">
      {what} could not be read.{" "}
      <button type="button" className="text-button" disabled={reading} onClick={() => void reload()}>Retry</button>
      <span className="visually-hidden"> {error}</span>
    </p>
  );
  const serverNote = linkRead.error ? retry("Server connections", linkRead.error) : null;
  const sshNote = sshRead.error ? retry("SSH connections", sshRead.error) : null;

  const nameOf = (profileId: string) => data.databases.find((d) => d.id === profileId)?.name || profileId;
  const sshNames = sshRead.items.map((c) => c.name);

  return (
    <>
      {view === "map" ? (
        <>
          {serverNote}
          {sshNote}
          <Suspense fallback={<p role="status">Loading the map…</p>}>
            <ConnectionsMap {...viewProps} />
          </Suspense>
        </>
      ) : (
        <>
          {host.topologiesList}
          <ServerConnectionsSection {...viewProps} />
          {serverNote}
          {host.databasesList}
          <SshConnectionsSection {...viewProps} />
          {sshNote}
        </>
      )}
      {linkSheet && (
        <Suspense fallback={<p role="status">Loading…</p>}>
          <ServerLinkSheet databases={data.databases} ssh={data.ssh} servers={data.servers}
            profileId={linkSheet.profileId} sshId={linkSheet.sshId}
            onClose={() => setLinkSheet(null)}
            onSaved={() => { setLinkSheet(null); void reload(); }} />
        </Suspense>
      )}
      {sshSheet && (
        <Suspense fallback={<p role="status">Loading…</p>}>
          <SshConnectionSheet
            initial={sshSheet === "new" ? undefined : sshSheet}
            profiles={profiles}
            existingNames={sshNames.filter((n) => sshSheet === "new" || n !== sshSheet.name)}
            onClose={() => setSshSheet(null)}
            onSaved={(c) => { setSshSheet(null); setSelected({ kind: "ssh", id: c.id }); void reload(); }}
            onDeleted={() => { setSshSheet(null); setSelected(null); void reload(); }} />
        </Suspense>
      )}
      {deletingSsh && (
        <ConfirmSheet
          title={`Delete SSH connection ${deletingSsh.name}?`}
          description="Remove these settings and any saved SSH secret from this computer. Database connections linked to it keep their link, which then reads as missing."
          confirmLabel="Delete SSH connection"
          busy={delSsh.pending}
          busyLabel="Deleting…"
          onCancel={() => setDeletingSsh(null)}
          onConfirm={dropSsh}
        >
          {data.servers.some((s) => s.ssh_connection_id === deletingSsh.id) && (
            <p className="hint">Server connections that use it: {data.servers.filter((s) => s.ssh_connection_id === deletingSsh.id).map((s) => nameOf(s.profile_id)).join(", ")}.</p>
          )}
          <ActionStatus state={delSsh} />
        </ConfirmSheet>
      )}
      {removingLink && (
        <ConfirmSheet
          title={`Remove the link of ${nameOf(removingLink)}?`}
          description="Only the link is removed. The database connection and the SSH connection stay."
          confirmLabel="Remove link"
          busy={delLink.pending}
          busyLabel="Removing…"
          onCancel={() => setRemovingLink(null)}
          onConfirm={dropLink}
        >
          <ActionStatus state={delLink} />
        </ConfirmSheet>
      )}
    </>
  );
}
