// The Connections area's four kinds of saved connection (Topologies, Server
// connections, Database connections, SSH connections) in a Grid, Stack or List view.
// Loaded on demand by Connections.tsx so the entry chunk stays small. It reads
// saved metadata only (profiles, the saved SSH records, the Remote management
// links): it never opens a database or SSH session to draw or list anything.
// The presentational views (ConnectionsGrid, ConnectionsStack, ConnectionsSections,
// ConnectionsInspector, ServerLinkSheet) have no API calls; this module owns
// the reads, the selection and every action.
import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState, type HTMLAttributes, type KeyboardEvent as ReactKeyboardEvent, type MouseEvent as ReactMouseEvent, type ReactNode } from "react";
import type { Profile } from "./api";
import { ActionStatus, closePopovers, ConfirmSheet, ContextMenu, copyToClipboard, errorText, Popover, SearchField, Segmented, Select, useAction, type InspectorContent, type TableContextAction } from "./kit";
import { Icon } from "./components";
import { sshConnectionDelete, sshConnections, type SshConnection } from "./filesApi";
import { remoteAccessDelete, remoteAccessGet, remoteAccessList, type GaleraNodeLink, type RemoteLink } from "./remoteApi";
import { clusterSuggestions, membersOf, savedClusterOf, type ClusterSuggestion } from "./connectionsIdentity";
import { hasClusterActions } from "./connectionsRoles";
import { authWord } from "./ConnectionsTiles";
import { buildConnectionsData } from "./connectionsData";
export { serversOf } from "./connectionsIdentity";
import { ServerConnectionsSection, SshConnectionsSection } from "./ConnectionsSections";
import {
  connectionsNavAction,
  serverLinkActionRules,
  type ConnectionsData,
  type ConnKind,
  type ConnMenu,
  type ConnRef,
  type ConnViewProps,
} from "./connectionsModel";
import type { InspectorActions } from "./ConnectionsInspector";
import { ConnectionsInUse, type UnsavedInUse } from "./ConnectionsInUse";
import {
  ALL_LABEL, buildLookup, defaultScope, filterConnections, NO_TOPOLOGY_LABEL, parseScope, refName, sameScope, scopeContaining,
  scopeOptions, unsavedShown, type ConnScope, type ConnView,
} from "./connectionsFilter";

type ListKind = "topologies" | "servers" | "databases" | "ssh";
const listKey = "myflames.connections.list";
const listFor = (ref: ConnRef): ListKind => ref.kind === "topology" ? "topologies" : ref.kind === "server" ? "servers" : ref.kind === "database" ? "databases" : "ssh";

const scopeKey = (s: ConnScope) => (s.kind === "topology" ? `t:${s.name}` : s.kind);
const scopeStore = (view: ConnView) => `myflames.connections.scope.${view}`;

/** What the Topologies list and the Database connections table (built by Connections) show. */
export type ListFilter = {
  scope: ConnScope;
  query: string;
  /** Topology names and database connection ids that pass scope and search. */
  topologies: Set<string>;
  databases: Set<string>;
  totalTopologies: number;
  totalDatabases: number;
  /** "2 of 7" when the filter hides some, else the total (with its noun). */
  count(shown: number, total: number, noun?: string): ReactNode;
  /** What an area emptied by the filter says. */
  emptyNote: ReactNode;
  /** Whether the unsaved "in use" row shows: not inside a topology, and it matches the search. */
  unsaved(name: string, target: string): boolean;
  /** Props that make a Topologies row selectable (click, Enter, Space), open on double click and show its menu on right click. */
  rowProps(name: string): HTMLAttributes<HTMLLIElement> & { "data-row-key": string };
  /** The right-click menu of a database connection (the Database connections table's rowContextMenu). */
  menu(ref: ConnRef): ConnMenu | null;
};

const ConnectionsGrid = lazy(() => import("./ConnectionsGrid"));
const ConnectionsStack = lazy(() => import("./ConnectionsStack"));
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
  /** The connection in use when it is not saved (name and target), else null. */
  unsavedInUse: UnsavedInUse;
  /** A save or delete runs: Add and action buttons wait. */
  busy: boolean;
  view: ConnView;
  /** Switch the view (the Grid's "Stack" button opens the Stack of one topology). */
  setView(view: ConnView): void;
  /** The existing Topologies list and Database connections table, as Connections builds them. */
  topologiesList: (filter: ListFilter) => ReactNode;
  databasesList: (filter: ListFilter) => ReactNode;
  use(profileId: string): void;
  editDatabase(profileId: string): void;
  deleteDatabase(profileId: string): void;
  addDatabase(): void;
  openTopology(name: string): void;
  /** Use a topology as one connection (every member), without leaving Home. */
  useTopology(name: string): void;
  /** Open the Topology place's Cluster actions tab, using the topology first when it is not in use. */
  openClusterActions(name: string): void;
  editTopology(name: string): void;
  deleteTopology(name: string): void;
  /** Open the topology editor in create mode with these members ticked (and this name and cluster evidence, when given). */
  newTopology(profileIds: string[], sshIds: string[], name?: string, suggestion?: ClusterSuggestion): void;
  openFiles(): void;
  /** The inspector for the selected item (null: none selected). */
  setInspector(content: InspectorContent | null): void;
  /** A card or row was chosen: Connections closes an open edit form. */
  chosen(): void;
  /** Connections calls these: read the saved records again, select, show an item's details, close the details. */
  register(api: { reload(): void; clear(): void; select(ref: ConnRef): void; reveal(ref: ConnRef): void; details(ref: ConnRef): void } | null): void;
};

type Read<T> = { items: T; error: string };

export default function ConnectionsHub({ host }: { host: ConnectionsHost }) {
  const { profiles, view, setInspector, register } = host;
  const [sshRead, setSshRead] = useState<Read<SshConnection[]>>({ items: [], error: "" });
  const [linkRead, setLinkRead] = useState<Read<RemoteLink[]>>({ items: [], error: "" });
  const [galeraNodes, setGaleraNodes] = useState<GaleraNodeLink[]>([]);
  const [selected, setSelected] = useState<ConnRef | null>(null);
  // The item the side panel shows: only "Show details" opens it; a selection never does.
  const [detailed, setDetailed] = useState<ConnRef | null>(null);
  const [menuAt, setMenuAt] = useState<null | { x: number; y: number; ref: ConnRef; opener: HTMLElement | null; cellText?: string }>(null);
  const [linkSheet, setLinkSheet] = useState<null | { profileId?: string; sshId?: string }>(null);
  const [sshSheet, setSshSheet] = useState<null | "new" | SshConnection>(null);
  const [deletingSsh, setDeletingSsh] = useState<SshConnection | null>(null);
  const [removingLink, setRemovingLink] = useState<string | null>(null);
  const [reading, setReading] = useState(false);
  const delSsh = useAction("connections-delete-ssh");
  const delLink = useAction("connections-remove-link");
  const delSshRef = useRef(delSsh);
  delSshRef.current = delSsh;
  const delLinkRef = useRef(delLink);
  delLinkRef.current = delLink;
  const readSeq = useRef(0);
  const readAbort = useRef<AbortController | null>(null);
  const [query, setQuery] = useState("");
  const [reveal, setReveal] = useState<ConnRef | null>(null);
  const [list, setListState] = useState<ListKind>(() => {
    try {
      const value = localStorage.getItem(listKey);
      if (value === "topologies" || value === "servers" || value === "ssh") return value;
    } catch { /* not remembered */ }
    return "databases";
  });
  const setList = useCallback((next: ListKind) => {
    setListState(next);
    try { localStorage.setItem(listKey, next); } catch { /* not remembered */ }
  }, []);
  const revealItem = useCallback((ref: ConnRef) => { setList(listFor(ref)); setReveal(ref); }, [setList]);
  const [scopeNote, setScopeNote] = useState("");
  const [stored, setStored] = useState<Record<ConnView, ConnScope | null>>(() => {
    const read = (v: ConnView) => { try { return parseScope(localStorage.getItem(scopeStore(v))); } catch { return null; } };
    return { grid: read("grid"), stack: read("stack"), list: read("list") };
  });

  const selectedRef = useRef<ConnRef | null>(null);
  selectedRef.current = selected;
  const detailedRef = useRef<ConnRef | null>(null);
  detailedRef.current = detailed;
  const viewRef = useRef(view);
  viewRef.current = view;
  // Closing the inspector returns focus to the card or row that opened it.
  const returnFocus = useCallback((ref: ConnRef | null) => {
    if (!ref) return;
    window.setTimeout(() => {
      const active = document.activeElement;
      if (active && active !== document.body) return;
      const id = ref.kind === "topology" ? ref.name : ref.kind === "server" ? ref.profile_id : ref.id;
      const key = CSS.escape(ref.kind === "topology" ? `topology:${id}` : `${ref.kind}:${id}`);
      const row = CSS.escape(id);
      const sel = viewRef.current !== "list" ? `.connections [data-ckey="${key}"]`
        : ref.kind === "topology" ? `[data-testid="home-group-connections"] [data-row-key="${row}"]`
        : ref.kind === "database" ? `#connections-table [data-row-key="${row}"]`
        : ref.kind === "server" ? `[aria-label="Server connections table"] [data-row-key="${row}"]`
        : `[aria-label="SSH connections table"] [data-row-key="${row}"]`;
      document.querySelector<HTMLElement>(sel)?.focus({ preventScroll: true });
    }, 30);
  }, []);
  const hostRef = useRef(host);
  hostRef.current = host;
  // A click selects; an open side panel follows the selection, a closed one stays closed.
  const choose = useCallback((ref: ConnRef) => { hostRef.current.chosen(); setSelected(ref); revealItem(ref); setDetailed((open) => (open ? ref : null)); }, [revealItem]);
  const showDetails = useCallback((ref: ConnRef) => { hostRef.current.chosen(); setSelected(ref); revealItem(ref); setDetailed(ref); }, [revealItem]);
  const reload = useCallback(async () => {
    readAbort.current?.abort();
    const controller = new AbortController();
    readAbort.current = controller;
    const seq = ++readSeq.current;
    setReading(true);
    const [ssh, links] = await Promise.allSettled([
      sshConnections(controller.signal),
      remoteAccessList(controller.signal),
    ]);
    if (seq !== readSeq.current || controller.signal.aborted) return;
    setSshRead((prev) => ssh.status === "fulfilled"
      ? { items: Array.isArray(ssh.value.connections) ? ssh.value.connections : [], error: "" }
      : { items: prev.items, error: errorText(ssh.reason) });
    setLinkRead((prev) => links.status === "fulfilled"
      ? { items: Array.isArray(links.value.links) ? links.value.links : [], error: "" }
      : { items: prev.items, error: errorText(links.reason) });
    if (links.status === "fulfilled") setGaleraNodes(Array.isArray(links.value.galera_nodes) ? links.value.galera_nodes : []);
    setReading(false);
  }, []);
  // A new list of saved connections (any save, delete or topology change) reads the rest again.
  useEffect(() => { void reload(); }, [profiles, reload]);
  useEffect(() => () => {
    readSeq.current += 1;
    readAbort.current?.abort();
    readAbort.current = null;
  }, []);
  useEffect(() => {
    register({
      reload: () => void reload(),
      clear: () => { returnFocus(detailedRef.current ?? selectedRef.current); setDetailed(null); },
      select: choose, reveal: revealItem, details: showDetails,
    });
    return () => register(null);
  }, [register, reload]);

  // ---- ConnectionsData: saved metadata only -------------------------------
  const data: ConnectionsData = useMemo(
    () => buildConnectionsData(profiles, sshRead.items, linkRead.items, galeraNodes),
    [profiles, sshRead.items, linkRead.items, galeraNodes],
  );
  const suggestions = useMemo(() => clusterSuggestions(data.databases, data.topologies), [data]);

  // ---- Scope and search: Grid, Stack and List show what passes both ---------
  const scope = defaultScope(data, view, stored[view], host.activeTopology);
  const shown = useMemo(() => filterConnections(data, scope, query), [data, scope.kind, (scope as { name?: string }).name, query]);
  // The "N of M" totals count inside the scope, before the search.
  const inScope = useMemo(() => filterConnections(data, scope, ""), [data, scope.kind, (scope as { name?: string }).name]);
  const options = useMemo(() => scopeOptions(data, view), [data, view]);
  const applyScope = (next: ConnScope) => {
    setStored((prev) => ({ ...prev, [view]: next }));
    try { localStorage.setItem(scopeStore(view), JSON.stringify(next)); } catch { /* not remembered */ }
  };
  const chooseScope = (key: string) => {
    const next = options.find((o) => scopeKey(o.scope) === key)?.scope;
    if (!next) return;
    setScopeNote("");
    applyScope(next);
  };
  // A saved or explicitly selected item outside the scope or search: show the
  // scope that holds it instead of selecting something that is not drawn.
  useEffect(() => {
    if (!reveal || reading) return;
    const name = refName(data, reveal);
    if (name === null) return;
    const found = scopeContaining(data, reveal, view, scope, query);
    setReveal(null);
    if (!found) return;
    if (sameScope(found.scope, scope)) {
      setQuery("");
      setScopeNote(`Search cleared to show ${name}.`);
      return;
    }
    applyScope(found.scope);
    if (found.clearSearch) setQuery("");
    const label = found.scope.kind === "topology" ? found.scope.name : found.scope.kind === "all" ? ALL_LABEL : NO_TOPOLOGY_LABEL;
    setScopeNote(`Showing ${label} to include ${name}.${found.clearSearch ? " Search cleared." : ""}`);
  }, [reveal, reading, data, view, scope, query]);
  const listFilter: ListFilter = {
    scope, query,
    topologies: new Set(shown.topologies.map((t) => t.name)),
    databases: new Set(shown.databases.map((d) => d.id)),
    totalTopologies: inScope.topologies.length,
    totalDatabases: inScope.databases.length,
    count: (n, total, noun) => (n < total ? `${n} of ${total}` : noun ? `${total} ${total === 1 ? noun : `${noun}s`}` : total),
    unsaved: (name, target) => unsavedShown(scope, query, name, target),
    rowProps: (name) => ({
      "data-row-key": name,
      tabIndex: 0,
      className: `group-connection-row${host.activeTopology === name ? " is-active" : ""}${selected?.kind === "topology" && selected.name === name ? " is-selected" : ""}`,
      onClick: (e) => { if (!(e.target as HTMLElement).closest("button")) choose({ kind: "topology", name }); },
      onDoubleClick: (e) => { if (!(e.target as HTMLElement).closest("button")) host.openTopology(name); },
      onContextMenu: (e) => openMenuFrom(e, { kind: "topology", name }),
      onKeyDown: (e) => {
        if (e.target !== e.currentTarget) return;
        if (isMenuKey(e)) openMenuFrom(e, { kind: "topology", name });
        else if (e.key === "Enter" || e.key === " ") { e.preventDefault(); choose({ kind: "topology", name }); }
      },
    }),
    menu: (ref) => menuFor(ref),
    emptyNote: (
      <>
        {query.trim() ? "No matches." : "Nothing in this topology matches."}
        {query.trim() && <>{" "}<button type="button" className="text-button" onClick={() => setQuery("")}>Clear search</button></>}
      </>
    ),
  };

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
    if (detailed && !reading && !exists(detailed)) setDetailed(null);
    if (menuAt && !reading && !exists(menuAt.ref)) {
      const selector = menuAt.ref.kind === "ssh" ? '[aria-label="SSH connections table"]' : menuAt.ref.kind === "server" ? '[aria-label="Server connections table"]' : '#connections-table';
      const table = document.querySelector(selector);
      setMenuAt(null);
      window.setTimeout(() => table?.querySelector<HTMLElement>('tbody [data-row-key]')?.focus(), 0);
    }
    if (reveal && !reading && !exists(reveal)) setReveal(null);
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
      if (c) { delSshRef.current.reset(); setDeletingSsh(c); }
    },
    onRemoveLink: (profileId) => { delLinkRef.current.reset(); setRemovingLink(profileId); },
    onOpenTopology: (name) => hostRef.current.openTopology(name),
    onClusterActions: (name) => hostRef.current.openClusterActions(name),
    onEditTopology: (name) => hostRef.current.editTopology(name),
    onNewTopology: (member) => {
      if (member.kind === "ssh") hostRef.current.newTopology([], [member.id]);
      else if (member.kind === "database") hostRef.current.newTopology([member.id], []);
      else if (member.kind === "server") hostRef.current.newTopology([member.profile_id], []);
    },
    onDeleteTopology: (name) => hostRef.current.deleteTopology(name),
    onCreateTopologyFrom: (s) => hostRef.current.newTopology(s.profile_ids, [], s.suggested_name, s),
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
  const lookup = useMemo(() => buildLookup(data), [data]);
  const showStack = (name: string) => {
    const next: ConnScope = { kind: "topology", name };
    setStored((prev) => ({ ...prev, stack: next }));
    try { localStorage.setItem(scopeStore("stack"), JSON.stringify(next)); } catch { /* not remembered */ }
    host.setView("stack");
  };

  // ---- The right-click menu: key facts, the inspector's actions, Show details last ----
  const menuFor = (ref: ConnRef): ConnMenu | null => {
    if (!exists(ref)) return null;
    const plural = (n: number, one: string) => `${n} ${n === 1 ? one : `${one}s`}`;
    const typeWord = (type: string | null, readOnly: boolean) =>
      [type === "development" ? "Development" : type ? "Production" : "", readOnly ? "Read only" : ""].filter(Boolean).join(", ");
    const facts = (lines: (string | false | null | undefined)[]) => {
      const [name, ...rest] = lines;
      return <>{name && <strong><bdi>{name}</bdi></strong>}{rest.filter(Boolean).map((l, i) => <span key={i}><bdi>{l as string}</bdi></span>)}</>;
    };
    const details: TableContextAction = { label: "Show details", icon: "info", onClick: () => showDetails(ref) };
    const copy = (target: string): TableContextAction => ({ label: "Copy address", icon: "copy", disabled: !target, onClick: () => void copyToClipboard(target) });
    const stack = (topology: string): TableContextAction[] =>
      topology && view !== "stack" ? [{ label: "Show in Stack", icon: "diagram", onClick: () => showStack(topology) }] : [];
    const sshOf = (id: string) => data.ssh.find((s) => s.id === id);
    if (ref.kind === "topology") {
      const t = data.topologies.find((x) => x.name === ref.name)!;
      const inUse = host.activeTopology === t.name;
      const clusterKind = savedClusterOf(membersOf(t, data.databases))?.kind ?? null;
      return {
        label: `Topology ${t.name}`,
        header: facts([t.name, `Topology, ${plural(t.profile_ids.length, "database")}, ${t.ssh_ids.length} SSH`, typeWord(t.type, t.read_only), inUse && "In use"]),
        actions: [
          ...(inUse ? [] : [{ label: "Use topology", disabled: busy, onClick: () => host.useTopology(t.name) }]),
          connectionsNavAction("open-topology", busy, () => actions.onOpenTopology(t.name)),
          ...(hasClusterActions(clusterKind) ? [{ label: "Cluster actions", disabled: busy, onClick: () => actions.onClusterActions(t.name) }] : []),
          ...stack(t.name),
          { label: "Edit topology…", disabled: busy, onClick: () => actions.onEditTopology(t.name) },
          { divider: true },
          { label: "Delete topology…", danger: true, disabled: busy, onClick: () => actions.onDeleteTopology(t.name) },
          { divider: true },
          details,
        ],
      };
    }
    if (ref.kind === "ssh") {
      const c = sshOf(ref.id)!;
      const hosts = data.servers.filter((s) => s.ssh_connection_id === c.id).length;
      return {
        label: `SSH connection ${c.name}`,
        header: facts([c.name, c.target, `SSH connection, ${authWord(c.auth)}`, c.topology && `Topology: ${c.topology}`, hosts > 0 && `Host of ${plural(hosts, "database")}`]),
        actions: [
          { label: "Edit…", disabled: busy, onClick: () => actions.onEditSsh(c.id) },
          connectionsNavAction("open-files", busy, () => actions.onOpenFiles(c.id)),
          ...stack(c.topology),
          copy(c.target),
          { divider: true },
          { label: "Delete…", danger: true, disabled: busy, onClick: () => actions.onDeleteSsh(c.id) },
          { divider: true },
          details,
        ],
      };
    }
    const id = ref.kind === "server" ? ref.profile_id : ref.id;
    const db = data.databases.find((d) => d.id === id)!;
    const server = data.servers.find((s) => s.profile_id === id);
    const link = server ? sshOf(server.ssh_connection_id) : undefined;
    const inUse = host.activeProfileId === id;
    const isServer = ref.kind === "server";
    const linkRules = serverLinkActionRules(server, !!db);
    return {
      label: `${isServer ? "Server connection" : "Database connection"} ${db.name}`,
      header: facts([
        db.name, db.target,
        [isServer ? "Server connection" : "Database connection", typeWord(db.type, db.read_only)].filter(Boolean).join(", "),
        inUse && "In use",
        db.topology && `Topology: ${db.topology}`,
        server && `SSH: ${link?.name ?? "deleted"}`,
      ]),
      actions: [
        { label: "Use", disabled: busy || inUse, hint: inUse ? "Already in use" : undefined, onClick: () => actions.onUse(id) },
        { label: "Edit…", disabled: busy, onClick: () => actions.onEditDatabase(id) },
        ...(isServer && link ? [{ label: "Edit SSH connection…", disabled: busy, onClick: () => actions.onEditSsh(link.id) }] : []),
        ...(linkRules.canLinkSsh ? [{ label: "Link SSH…", disabled: busy, onClick: () => actions.onLinkSsh(id) }] : []),
        ...(linkRules.canRemoveLink ? [{ label: "Remove link…", disabled: busy, onClick: () => actions.onRemoveLink(id) }] : []),
        ...stack(db.topology),
        copy(db.target),
        ...(isServer ? [] : [{ divider: true } as const, { label: "Delete…", danger: true, disabled: busy, onClick: () => actions.onDeleteDatabase(id) }]),
        { divider: true },
        details,
      ],
    };
  };
  const isMenuKey = (e: ReactKeyboardEvent) => e.key === "ContextMenu" || (e.shiftKey && e.key === "F10");
  // Right click opens at the pointer; the keyboard opens under the focused item.
  const openMenuFrom = (e: ReactMouseEvent<HTMLElement> | ReactKeyboardEvent<HTMLElement>, ref: ConnRef, opener: HTMLElement = e.currentTarget) => {
    e.preventDefault();
    e.stopPropagation();
    if (!exists(ref)) return;
    choose(ref);
    const rect = opener.getBoundingClientRect();
    const pointer = "clientX" in e && (e.clientX || e.clientY);
    const cell = e.target instanceof Element ? e.target.closest("td") : null;
    setMenuAt({ x: pointer ? (e as ReactMouseEvent).clientX : rect.left + 24, y: pointer ? (e as ReactMouseEvent).clientY : rect.bottom + 4, ref, opener, cellText: cell?.textContent || undefined });
  };
  // The Grid and the Stack: one handler for every tile, unit and topology header.
  const itemAt = (target: EventTarget | null): { ref: ConnRef; el: HTMLElement } | null => {
    const node = target instanceof Element ? target : null;
    const el = node?.closest<HTMLElement>("[data-ckey]")
      ?? node?.closest(".cgrid-group-head, .cstack-banner, .cstack-unit")?.querySelector<HTMLElement>("[data-ckey]");
    const key = el?.dataset.ckey;
    if (!el || !key) return null;
    const cut = key.indexOf(":");
    const kind = key.slice(0, cut), id = key.slice(cut + 1);
    const ref: ConnRef | null = kind === "topology" ? { kind, name: id } : kind === "server" ? { kind, profile_id: id }
      : kind === "database" || kind === "ssh" ? { kind, id } : null;
    return ref ? { ref, el } : null;
  };
  const mapMenuProps = {
    onContextMenu: (e: ReactMouseEvent<HTMLElement>) => {
      const hit = itemAt(e.target);
      if (hit) openMenuFrom(e, hit.ref, hit.el);
    },
    onKeyDown: (e: ReactKeyboardEvent<HTMLElement>) => {
      if (!isMenuKey(e)) return;
      const hit = itemAt(e.target);
      if (hit && hit.el === e.target) openMenuFrom(e, hit.ref, hit.el);
    },
  };
  // Table menus share the same portal as Grid, so actions are not clipped by a scroll frame.
  const listMenuItem = (target: EventTarget | null): { ref: ConnRef; el: HTMLElement } | null => {
    const row = target instanceof Element ? target.closest<HTMLElement>("tbody [data-row-key]") : null;
    const id = row?.dataset.rowKey;
    if (!row || !id || id === "active") return null;
    const ref: ConnRef | null = row.closest('[aria-label="Server connections table"]') ? { kind: "server", profile_id: id }
      : row.closest('[aria-label="SSH connections table"]') ? { kind: "ssh", id }
      : row.closest('#connections-table') ? { kind: "database", id } : null;
    return ref && exists(ref) ? { ref, el: row } : null;
  };
  const listMenuProps = {
    onContextMenuCapture: (e: ReactMouseEvent<HTMLDivElement>) => {
      const hit = listMenuItem(e.target);
      if (hit) openMenuFrom(e, hit.ref, hit.el);
    },
    onKeyDownCapture: (e: ReactKeyboardEvent<HTMLDivElement>) => {
      if (!isMenuKey(e)) return;
      const hit = listMenuItem(e.target);
      if (hit && hit.el === e.target) openMenuFrom(e, hit.ref, hit.el);
    },
  };
  const menu = menuAt ? menuFor(menuAt.ref) : null;
  const listLabels: Record<ListKind, string> = { topologies: "Topologies", servers: "Servers", databases: "Databases", ssh: "SSH" };
  const listKinds: ListKind[] = ["topologies", "servers", "databases", "ssh"];
  const available = listKinds.filter((kind) => kind === "databases" || data[kind].length > 0);
  const visibleList = available.includes(list) ? list : "databases";
  const unsavedMatches = visibleList === "databases" && host.unsavedInUse && unsavedShown(scope, query, host.unsavedInUse.name, host.unsavedInUse.target);
  const otherMatch = query.trim() && shown[visibleList].length === 0 && !unsavedMatches
    ? listKinds.find((kind) => kind !== visibleList && shown[kind].length > 0) : undefined;
  const viewProps: ConnViewProps = {
    ...shown,
    lookup,
    // One denominator in every area: what the chosen scope holds before the search.
    // The saved counts only tell "nothing saved at all" from "nothing in this scope".
    totals: {
      topologies: inScope.topologies.length, servers: inScope.servers.length,
      databases: inScope.databases.length, ssh: inScope.ssh.length,
      saved: { topologies: data.topologies.length, servers: data.servers.length, databases: data.databases.length, ssh: data.ssh.length },
    },
    filter: {
      scoped: scope.kind !== "all",
      query,
      onClearSearch: () => setQuery(""),
    },
    selected,
    activeProfileId: host.activeProfileId,
    activeTopology: host.activeTopology,
    onSelect: choose,
    onOpen,
    menu: menuFor,
    onAdd,
    busy,
    // A hint above the Grid and the Stack for each cluster that has a connection in the scope.
    suggestions: suggestions.filter((s) => s.profile_ids.some((id) => inScope.databases.some((d) => d.id === id))),
    onCreateTopologyFrom: actions.onCreateTopologyFrom,
    onShowStack: showStack,
    onLinkSsh: actions.onLinkSsh,
    onUseTopology: (name) => host.useTopology(name),
    onClusterActions: (name) => host.openClusterActions(name),
  };

  // ---- The inspector slot of the pane: "Show details" opens it -------------
  const inspector: InspectorContent | null = useMemo(() => {
    const item = detailed;
    if (!item || !exists(item)) return null;
    const title = item.kind === "topology" ? item.name
      : item.kind === "server" ? data.databases.find((d) => d.id === item.profile_id)?.name || item.profile_id
      : item.kind === "database" ? data.databases.find((d) => d.id === item.id)?.name || item.id
      : data.ssh.find((s) => s.id === item.id)?.name || item.id;
    const kind = item.kind === "topology" ? "Topology" : item.kind === "server" ? "Server connection"
      : item.kind === "database" ? "Database connection" : "SSH connection";
    return {
      key: `${item.kind}:${item.kind === "topology" ? item.name : item.kind === "server" ? item.profile_id : item.id}`,
      title,
      meta: kind,
      body: (
        <Suspense fallback={<p role="status">Loading details…</p>}>
          <ConnectionsInspector item={item} data={data} suggestions={suggestions} activeProfileId={host.activeProfileId}
            activeTopology={host.activeTopology} busy={busy} actions={actions} />
        </Suspense>
      ),
    };
  }, [detailed, data, suggestions, host.activeProfileId, host.activeTopology, busy, actions]);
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
      <ConnectionsInUse data={data} activeProfileId={host.activeProfileId} activeTopology={host.activeTopology}
        unsaved={host.unsavedInUse} onShow={choose} onShowStack={viewProps.onShowStack} onOpenTopology={host.openTopology} />
      <div className="connections-filter" role="group" aria-label="Scope and search">
        <label className="connections-filter-scope">
          <span>Show</span>
          <Select value={scopeKey(scope)} label="Show"
            options={options.map((o): [string, string] => [scopeKey(o.scope), `${o.label} (${o.detail})`])}
            onChange={chooseScope} />
        </label>
        <SearchField label="Search connections" value={query} onChange={setQuery} />
        {
          <Popover menu label="Add" className="connections-add" buttonClassName="button small" disabled={busy}
            trigger={<><Icon name="plus" size={14} /> Add</>}>
            <div className="connection-menu">
              <button role="menuitem" onClick={() => { closePopovers(); onAdd("database"); }}>Database connection…</button>
              <button role="menuitem" onClick={() => { closePopovers(); onAdd("ssh"); }}>SSH connection…</button>
              <button role="menuitem" onClick={() => { closePopovers(); onAdd("server"); }}>Link SSH to a database connection…</button>
              <button role="menuitem" onClick={() => { closePopovers(); onAdd("topology"); }}>Topology…</button>
            </div>
          </Popover>
        }
      </div>
      {scopeNote && <p role="status" className="hint" data-testid="connections-scope-note">{scopeNote}</p>}
      {view !== "list" ? (
        <>
          {serverNote}
          {sshNote}
          {viewProps.suggestions && viewProps.suggestions.length > 0 && (
            <ClusterSuggestions suggestions={viewProps.suggestions} databases={data.databases} busy={busy}
              onCreate={viewProps.onCreateTopologyFrom} />
          )}
          <Suspense fallback={<p role="status">Loading connections…</p>}>
            <div className="connections-map" style={{ display: "contents" }} {...mapMenuProps}>
              {view === "grid" ? <ConnectionsGrid {...viewProps} /> : <ConnectionsStack {...viewProps} />}
            </div>
          </Suspense>
        </>
      ) : (
        <>
          <Segmented<ListKind> label="Connection lists" value={visibleList} onChange={setList}
            options={available.map((kind) => ({ value: kind, label: `${listLabels[kind]} (${inScope[kind].length})` }))} />
          {otherMatch && <p className="hint" role="status">No matches here. <button type="button" className="text-button" onClick={() => setList(otherMatch)}>Show {listLabels[otherMatch]}</button></p>}
          <div {...listMenuProps}>
          {visibleList === "topologies" && host.topologiesList(listFilter)}
          {serverNote}
          {sshNote}
          {visibleList === "servers" && <ServerConnectionsSection {...viewProps} />}
          {visibleList === "databases" && host.databasesList(listFilter)}
          {visibleList === "ssh" && <SshConnectionsSection {...viewProps} />}
          </div>
        </>
      )}
      {menuAt && menu && (
        <ContextMenu x={menuAt.x} y={menuAt.y} label={`${menu.label} actions`} header={menu.header} className="has-facts"
          opener={menuAt.opener} actions={menuAt.cellText ? [...menu.actions, { divider: true }, { label: "Copy cell", icon: "copy", onClick: () => void copyToClipboard(menuAt.cellText!) }] : menu.actions} onClose={() => setMenuAt(null)} portal />
      )}
      {linkSheet && (
        <Suspense fallback={<p role="status">Loading…</p>}>
          <ServerLinkSheet databases={data.databases} ssh={data.ssh} servers={data.servers}
            profileId={linkSheet.profileId} sshId={linkSheet.sshId}
            onClose={() => setLinkSheet(null)}
            onSaved={(profileId) => { setLinkSheet(null); void reload(); if (profileId) revealItem({ kind: "server", profile_id: profileId }); }} />
        </Suspense>
      )}
      {sshSheet && (
        <Suspense fallback={<p role="status">Loading…</p>}>
          <SshConnectionSheet
            initial={sshSheet === "new" ? undefined : sshSheet}
            profiles={profiles}
            existingNames={sshNames.filter((n) => sshSheet === "new" || n !== sshSheet.name)}
            onClose={() => setSshSheet(null)}
            onSaved={(c) => { setSshSheet(null); choose({ kind: "ssh", id: c.id }); void reload(); }}
            onDeleted={() => { setSshSheet(null); setSelected(null); void reload(); }} />
        </Suspense>
      )}
      {deletingSsh && (
        <ConfirmSheet
          title={`Delete SSH connection ${deletingSsh.name}?`}
          description="Remove these settings and any saved SSH secret from this computer."
          confirmLabel="Delete SSH connection"
          busy={delSsh.pending}
          busyLabel="Deleting…"
          onCancel={() => { delSsh.reset(); setDeletingSsh(null); }}
          onConfirm={dropSsh}
        >
          {(() => {
            const used = data.servers.filter((s) => s.ssh_connection_id === deletingSsh.id);
            return used.length > 0 && (
              <p className="hint" data-testid="delete-ssh-links">
                Deleting {deletingSsh.name} also removes its link from {used.length} database {used.length === 1 ? "connection" : "connections"}: {used.map((s) => nameOf(s.profile_id)).join(", ")}. Their server connections disappear; the database connections stay.
              </p>
            );
          })()}
          <ActionStatus state={delSsh} />
        </ConfirmSheet>
      )}
      {removingLink && (
        <ConfirmSheet
          title={`Remove the link of ${nameOf(removingLink)}?`}
          description={data.servers.find((s) => s.profile_id === removingLink)?.galera
            ? "Removes the Remote management link and also clears this Galera node's SSH connection and sudo opt-in. The database connection and the SSH connection stay."
            : "Removes the Remote management link and also clears any saved Galera node SSH connection and sudo opt-in. The database connection and the SSH connection stay."}
          confirmLabel="Remove link"
          busy={delLink.pending}
          busyLabel="Removing…"
          onCancel={() => { delLink.reset(); setRemovingLink(null); }}
          onConfirm={dropLink}
        >
          <ActionStatus state={delLink} />
        </ConfirmSheet>
      )}
    </>
  );
}

/** Saved database connections of one cluster that are in no topology together,
 * above the Grid and the Stack, each with a pre-filled Create topology. */
function ClusterSuggestions({ suggestions, databases, busy, onCreate }: {
  suggestions: ClusterSuggestion[];
  databases: { id: string; name: string }[];
  busy: boolean;
  onCreate?: (s: ClusterSuggestion) => void;
}) {
  const nameOf = new Map(databases.map((d) => [d.id, d.name]));
  return (
    <div className="conn-suggestions" role="region" aria-label="Cluster topology suggestions" data-testid="conn-cluster-suggestions">
      {suggestions.map((s) => {
        const names = s.profile_ids.map((id) => nameOf.get(id) ?? id);
        const title = s.name ? `${s.label} (${s.name})` : s.label;
        return (
          <p key={`${s.field}:${s.value}`} className="conn-suggestion" data-testid="conn-cluster-suggestion">
            <Icon name="topology" size={14} />
            <span className="conn-suggestion-text">
              <bdi>{names.join(", ")}</bdi> reported the same{" "}
              {s.name ? <>{s.label} (<bdi>{s.name}</bdi>)</> : s.label}, but are not in one topology together.
            </span>
            {onCreate && (
              <button type="button" className="button small" data-action="create-topology-from-cluster"
                aria-label={`Create topology from this cluster: ${title}`} disabled={busy} onClick={() => onCreate(s)}>
                Create topology from this cluster
              </button>
            )}
          </p>
        );
      })}
    </div>
  );
}
