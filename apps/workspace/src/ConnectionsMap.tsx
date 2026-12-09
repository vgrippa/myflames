// The Map view of the Connections area (Home > Connections): the hierarchy of
// saved connections in the visual language of the Topology place's tier view
// (labelled tiers, the Cluster card anatomy, lines between tiers). Tiers top to
// bottom: Topologies; Server connections; then two separate areas side by side,
// Database connections and SSH connections (stacked when the map is narrow).
// Presentational: saved metadata in, callbacks out; no API call, no session.
// Names and targets render as React text inside <bdi>, never as markup.
import { useCallback, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import { Icon } from "./components";
import type { IconName } from "./components";
import { SafetyTags } from "./Connections";
import { sameRef } from "./connectionsModel";
import type { ConnDatabase, ConnKind, ConnRef, ConnServer, ConnSsh, ConnTopology, ConnViewProps } from "./connectionsModel";
import { clusterText, galeraDiffers, lastRead, memberRole, membersOf, sshMemberLabel, topologyCluster } from "./connectionsIdentity";
import { LANE_CLEAR, NARROW_PX, buildGraph, orderData, refKey, relatedKeys, routeLink, topologyMembers, visibleLinks } from "./connectionsMapLayout";
import type { Box } from "./connectionsMapLayout";
import { ServerGlyph } from "./TopologyPresentation";

const KIND_WORD: Record<ConnKind, string> = {
  topology: "Topology",
  server: "Server connection",
  database: "Database connection",
  ssh: "SSH connection",
};
const ROLE_WORD: Record<ConnKind, string> = { topology: "Topology", server: "Server", database: "Database", ssh: "SSH" };
const KIND_ICON: Record<ConnKind, IconName> = { topology: "topology", server: "server", database: "connection", ssh: "key" };
const AUTH_WORD: Record<string, string> = { key: "Key", password: "Password", agent: "SSH agent" };
const authWord = (auth: string) => AUTH_WORD[auth] ?? auth;

function Glyph({ kind }: { kind: ConnKind }) {
  return kind === "server" ? <ServerGlyph /> : <span className="cmap-glyph"><Icon name={KIND_ICON[kind]} size={16} /></span>;
}

function Chip({ children, tone, title }: { children: ReactNode; tone?: "warn" | "use"; title?: string }) {
  return <span className={`cmap-chip${tone ? ` is-${tone}` : ""}`} title={title}>{children}</span>;
}

/** A card's line under its name; `wrap` lets a long line (a member's role and
 * Last read time) take a second line instead of being cut. */
type Meta = string | { text: string; wrap: true };

type CardProps = {
  refItem: ConnRef;
  roleWord?: string;
  name: string;
  metas: Meta[];
  label: string;
  selected: boolean;
  dimmed: boolean;
  related: boolean;
  onSelect: (ref: ConnRef) => void;
  onOpen: (ref: ConnRef) => void;
  onFocusKey: (key: string | null) => void;
  children?: ReactNode;
};

function Card({ refItem, roleWord, name, metas, label, selected, dimmed, related, onSelect, onOpen, onFocusKey, children }: CardProps) {
  const key = refKey(refItem);
  return (
    <li className="cmap-node">
      <button
        type="button"
        className={`cluster-card cmap-card is-${refItem.kind}${selected ? " is-selected" : ""}${dimmed ? " is-dimmed" : ""}${related ? " is-related" : ""}`}
        data-ckey={key}
        aria-pressed={selected}
        aria-label={label}
        onClick={() => onSelect(refItem)}
        onDoubleClick={() => onOpen(refItem)}
        onMouseEnter={() => onFocusKey(key)}
        onMouseLeave={() => onFocusKey(null)}
        onFocus={() => onFocusKey(key)}
        onBlur={() => onFocusKey(null)}
      >
        <span className="cluster-card-head">
          <Glyph kind={refItem.kind} />
          <span className="cluster-role is-node">{roleWord || ROLE_WORD[refItem.kind]}</span>
        </span>
        <strong className="cluster-name" title={name}><bdi>{name}</bdi></strong>
        {metas.map((meta, i) => {
          const text = typeof meta === "string" ? meta : meta.text;
          return <span key={i} className={`cluster-meta${typeof meta === "string" ? "" : " is-wrap"}`} title={text}><bdi>{text}</bdi></span>;
        })}
        <span className="cmap-chips">{children}</span>
      </button>
    </li>
  );
}

function Tier({
  id, title, areaLabel, count, total, addLabel, kind, busy, onAdd, empty, className, children,
}: {
  id: string;
  title: string;
  areaLabel: string;
  count: number;
  total: number;
  addLabel: string;
  kind: ConnKind;
  busy?: boolean;
  onAdd: (kind: ConnKind) => void;
  empty: ReactNode;
  className?: string;
  children: ReactNode;
}) {
  const countText = count < total ? `${count} of ${total}` : `${count}`;
  return (
    <section className={`cmap-tier${className ? ` ${className}` : ""}`} aria-labelledby={`cmap-${id}`}>
      <header className="cmap-tier-head">
        {/* One obstacle for the heading and its count, so no line runs between them; lines
            keep LANE_CLEAR from it and from the Add button (data-cobs="clear"). */}
        <div className="cmap-tier-label" data-cobs="clear">
          <h3 id={`cmap-${id}`} className="cluster-row-label cmap-tier-title">{title}</h3>
          <span className="cmap-count" aria-label={`${countText} ${areaLabel}`}>{countText}</span>
        </div>
        <button type="button" className="button small cmap-add" data-cobs="clear" disabled={busy} onClick={() => onAdd(kind)}>
          <Icon name="plus" size={14} /> {addLabel}
        </button>
      </header>
      {count === 0 ? <p className="cmap-hint" data-cobs="">{empty}</p> : <ul className="cmap-cards">{children}</ul>}
    </section>
  );
}

type Line = { id: string; d: string; state: string; emphasized: boolean };

export default function ConnectionsMap(props: ConnViewProps) {
  const { selected, activeProfileId, activeTopology, onSelect, onOpen, onAdd, busy, totals, filter } = props;
  const { databases, ssh, servers, topologies, suggestions = [], onCreateTopologyFrom } = props;
  const [hover, setHover] = useState<string | null>(null);
  const [narrow, setNarrow] = useState(false);
  const [lines, setLines] = useState<Line[]>([]);
  const mapRef = useRef<HTMLDivElement>(null);
  const frame = useRef(0);

  const data = useMemo(() => ({ databases, ssh, servers, topologies }), [databases, ssh, servers, topologies]);
  const ordered = useMemo(() => orderData(data), [data]);
  const graph = useMemo(() => buildGraph(data), [data]);
  const { lookup } = props;
  const dbById = useMemo(() => lookup?.databases ?? new Map(databases.map((d) => [d.id, d])), [lookup, databases]);
  const sshById = useMemo(() => lookup?.ssh ?? new Map(ssh.map((s) => [s.id, s])), [lookup, ssh]);
  const topoByName = useMemo(() => lookup?.topologies ?? new Map(topologies.map((t) => [t.name, t])), [lookup, topologies]);
  const allDatabases = useMemo(() => [...dbById.values()], [dbById]);
  // Count topology members from the unfiltered lookup (or the topology's own IDs)
  // while keeping ordered and graph on the filtered data so links stay on shown cards.
  const members = useMemo(
    () =>
      lookup
        ? topologyMembers({ databases: [...lookup.databases.values()], ssh: [...lookup.ssh.values()], servers: [], topologies })
        : null,
    [lookup, topologies],
  );
  const serverByProfile = useMemo(() => new Map(servers.map((s) => [s.profile_id, s])), [servers]);
  const sshUse = useMemo(() => {
    const n = new Map<string, number>();
    for (const s of servers) n.set(s.ssh_connection_id, (n.get(s.ssh_connection_id) ?? 0) + 1);
    return n;
  }, [servers]);

  const selectedKey = selected ? refKey(selected) : null;
  const focus = hover ?? selectedKey;
  const related = useMemo(() => relatedKeys(graph, focus), [graph, focus]);
  const drawn = useMemo(() => visibleLinks(graph, focus, narrow), [graph, focus, narrow]);

  // Read every box first, then draw: one pass, no layout thrash.
  const measure = useCallback(() => {
    const root = mapRef.current;
    if (!root) return;
    const origin = root.getBoundingClientRect();
    const boxes = new Map<string, Box>();
    root.querySelectorAll<HTMLElement>("[data-ckey]").forEach((el) => {
      const r = el.getBoundingClientRect();
      boxes.set(el.dataset.ckey || "", { left: r.left - origin.left, top: r.top - origin.top, width: r.width, height: r.height });
    });
    // Everything a line must not cross: every card, heading with its count, Add button, hint and
    // the legend; headings and Add buttons also keep LANE_CLEAR of room around them.
    const obstacles: Box[] = [...boxes.values()];
    root.querySelectorAll<HTMLElement>("[data-cobs]").forEach((el) => {
      const r = el.getBoundingClientRect();
      obstacles.push({ left: r.left - origin.left, top: r.top - origin.top, width: r.width, height: r.height, clear: el.dataset.cobs === "clear" ? LANE_CLEAR : 0 });
    });
    const next: Line[] = [];
    for (const l of drawn) {
      const a = boxes.get(l.a);
      const b = boxes.get(l.b);
      if (a && b) next.push({ id: l.id, d: routeLink(a, b, obstacles), state: l.state, emphasized: l.emphasized });
    }
    setLines((prev) => (prev.length === next.length && prev.every((p, i) => p.id === next[i].id && p.d === next[i].d && p.state === next[i].state && p.emphasized === next[i].emphasized) ? prev : next));
    setNarrow(origin.width < NARROW_PX);
  }, [drawn]);

  const schedule = useCallback(() => {
    cancelAnimationFrame(frame.current);
    frame.current = requestAnimationFrame(measure);
  }, [measure]);

  // Recompute on data, focus and layout changes; a change of the narrow class
  // moves the cards, so it runs one more pass.
  useLayoutEffect(() => { measure(); }, [measure, narrow, data]);
  useLayoutEffect(() => {
    const root = mapRef.current;
    if (!root || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(schedule);
    observer.observe(root);
    return () => { observer.disconnect(); cancelAnimationFrame(frame.current); };
  }, [schedule]);

  const isSelected = (ref: ConnRef) => sameRef(selected, ref);
  const dimmed = (key: string) => focus !== null && !related.has(key);
  const isRelated = (key: string) => focus !== null && related.has(key);

  const shownTotal = databases.length + ssh.length + servers.length + topologies.length;
  const savedCounts = totals?.saved ?? totals;
  const savedTotal = savedCounts
    ? savedCounts.databases + savedCounts.ssh + savedCounts.servers + savedCounts.topologies
    : shownTotal;
  const hasQuery = Boolean(filter?.query.trim());
  const hasFilter = Boolean(filter && (filter.scoped || hasQuery));
  const areaTotals = {
    topologies: totals?.topologies ?? ordered.topologies.length,
    servers: totals?.servers ?? ordered.servers.length,
    databases: totals?.databases ?? ordered.databases.length,
    ssh: totals?.ssh ?? ordered.ssh.length,
  };
  const savedAreas = {
    topologies: savedCounts?.topologies ?? ordered.topologies.length,
    servers: savedCounts?.servers ?? ordered.servers.length,
    databases: savedCounts?.databases ?? ordered.databases.length,
    ssh: savedCounts?.ssh ?? ordered.ssh.length,
  };
  const filteredEmptyNote: ReactNode = hasQuery && filter ? (
    <>
      No matches.{" "}
      <button type="button" className="text-button" onClick={filter.onClearSearch}>Clear search</button>
    </>
  ) : topologies.length > 0 ? (
    "Nothing in this topology matches."
  ) : (
    "None outside topologies."
  );
  const tierEmpty = (count: number, total: number, fallback: string): ReactNode =>
    count === 0 && total > 0 && hasFilter ? filteredEmptyNote : fallback;

  const cardBase = (ref: ConnRef) => {
    const key = refKey(ref);
    return { refItem: ref, selected: isSelected(ref), dimmed: dimmed(key), related: isRelated(key), onSelect, onOpen, onFocusKey: setHover };
  };

  const topologyChip = (name: string) => (name ? <Chip title={`Topology ${name}`}><Icon name="topology" size={12} /> <bdi>{name}</bdi></Chip> : null);

  const renderTopology = (t: ConnTopology) => {
    const m = members?.get(t.name);
    const dbCount = m ? m.databases.length : new Set(t.profile_ids).size;
    const sshCount = m ? m.ssh.length : new Set(t.ssh_ids).size;
    const counts = `${dbCount} database · ${sshCount} SSH`;
    const cluster = topologyCluster(membersOf(t, allDatabases));
    const kindText = clusterText(cluster);
    const inUse = activeTopology === t.name;
    return (
      <Card
        key={`topology:${t.name}`}
        {...cardBase({ kind: "topology", name: t.name })}
        name={t.name}
        metas={[counts, kindText]}
        label={`${KIND_WORD.topology} ${t.name}, ${kindText}, ${dbCount} database ${dbCount === 1 ? "connection" : "connections"}, ${sshCount} SSH ${sshCount === 1 ? "connection" : "connections"}${inUse ? ", in use" : ""}`}
      >
        {t.type && <SafetyTags type={t.type} readOnly={t.read_only} />}
        {inUse && <Chip tone="use">In use</Chip>}
      </Card>
    );
  };

  const renderServer = (s: ConnServer) => {
    const db: ConnDatabase | undefined = dbById.get(s.profile_id);
    const link: ConnSsh | undefined = sshById.get(s.ssh_connection_id);
    const dbName = db?.name ?? s.profile_id;
    const sshName = link?.name ?? null;
    const title = `${dbName} · ${sshName ?? "SSH connection deleted"}`;
    const metas: string[] = [];
    if (db?.target) metas.push(db.target);
    if (s.unit) metas.push(`Unit: ${s.unit}`);
    const warn = s.state === "stale"
      ? (s.source === "galera" ? "Needs review" : "Address changed")
      : s.state === "missing" ? "SSH connection deleted" : null;
    const nodeDiffers = galeraDiffers(s);
    const inUse = db !== undefined && db.id === activeProfileId;
    return (
      <Card
        key={`server:${s.profile_id}`}
        {...cardBase({ kind: "server", profile_id: s.profile_id })}
        name={title}
        metas={metas}
        label={`${KIND_WORD.server} ${dbName} with ${sshName ?? "a deleted SSH connection"}${warn ? `, ${warn.toLowerCase()}` : ""}${nodeDiffers ? ", Galera node settings differ" : ""}${s.source === "galera" ? ", from Galera node SSH settings" : ""}${inUse ? ", in use" : ""}`}
      >
        {warn && <Chip tone="warn">{warn}</Chip>}
        {!warn && nodeDiffers && <Chip tone="warn">Node access differs</Chip>}
        {s.source === "galera" && <Chip title="From Cluster place Galera node SSH settings">Galera node SSH</Chip>}
        {db?.type && <SafetyTags type={db.type} readOnly={db.read_only} />}
        {inUse && <Chip tone="use">In use</Chip>}
        {db && topologyChip(db.topology)}
      </Card>
    );
  };

  const renderDatabase = (d: ConnDatabase) => {
    const inUse = d.id === activeProfileId;
    const server = serverByProfile.get(d.id);
    const link = server ? sshById.get(server.ssh_connection_id) : undefined;
    const topo = d.topology ? topoByName.get(d.topology) : undefined;
    const role = memberRole(d, topo ? membersOf(topo, allDatabases) : [d]);
    const readText = lastRead(role.at);
    const roleLine = [role.role, readText].filter(Boolean).join(" · ");
    const metas: Meta[] = roleLine ? [d.target, { text: roleLine, wrap: true }] : [d.target];
    return (
      <Card
        key={`database:${d.id}`}
        {...cardBase({ kind: "database", id: d.id })}
        name={d.name}
        metas={metas}
        label={`${KIND_WORD.database} ${d.name}, ${d.target}${role.role ? `, ${role.role}` : ""}${readText ? `, ${readText}` : ""}${d.topology ? `, in topology ${d.topology}` : ""}${link ? `, linked to ${link.name}` : ""}${inUse ? ", in use" : ""}`}
      >
        {d.type && <SafetyTags type={d.type} readOnly={d.read_only} />}
        {inUse && <Chip tone="use">In use</Chip>}
        {topologyChip(d.topology)}
        {link && <Chip title={`Linked to SSH connection ${link.name}`}><Icon name="key" size={12} /> <bdi>{link.name}</bdi></Chip>}
      </Card>
    );
  };

  const renderSsh = (c: ConnSsh) => {
    const n = sshUse.get(c.id) ?? 0;
    const topo = c.topology ? topoByName.get(c.topology) : undefined;
    const topoMembers = topo ? membersOf(topo, allDatabases) : [];
    const cluster = topo ? topologyCluster(topoMembers) : null;
    const hostLabel = sshMemberLabel(c, cluster?.kind ?? null, topoMembers);
    return (
      <Card
        key={`ssh:${c.id}`}
        {...cardBase({ kind: "ssh", id: c.id })}
        roleWord={hostLabel ?? undefined}
        name={c.name}
        metas={[c.target]}
        label={`${hostLabel || KIND_WORD.ssh} ${c.name}, ${c.target}, ${authWord(c.auth)}${c.topology ? `, in topology ${c.topology}` : ""}${n ? `, used by ${n} server ${n === 1 ? "connection" : "connections"}` : ""}`}
      >
        <Chip>{authWord(c.auth)}</Chip>
        {topologyChip(c.topology)}
        {n > 0 && <Chip>{n} server {n === 1 ? "connection" : "connections"}</Chip>}
      </Card>
    );
  };

  if (savedTotal === 0) {
    return (
      <div className="cmap" role="region" aria-label="Connections map" ref={mapRef}>
        <div className="cmap-empty">
          <Icon name="connection" size={22} />
          <h3>No connections yet</h3>
          <p>Add a database connection or an SSH connection. Link the two to manage a server, and group connections into a topology.</p>
          <div className="cmap-empty-actions">
            <button type="button" className="button primary" disabled={busy} onClick={() => onAdd("database")}><Icon name="plus" size={14} /> Add connection</button>
            <button type="button" className="button" disabled={busy} onClick={() => onAdd("ssh")}><Icon name="plus" size={14} /> Add SSH connection…</button>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className={`cmap${narrow ? " is-narrow" : ""}${focus ? " has-focus" : ""}`} role="region" aria-label="Connections map" ref={mapRef}>
      <ul className="cmap-legend" aria-label="Legend" data-cobs="">
        {(["topology", "server", "database", "ssh"] as ConnKind[]).map((kind) => (
          <li key={kind} className="cmap-legend-item"><Glyph kind={kind} /> {KIND_WORD[kind]}</li>
        ))}
        <li className="cmap-legend-item">
          <svg className="cmap-legend-line" viewBox="0 0 28 6" aria-hidden="true"><path className="cmap-line is-legend" d="M0 3H28" /></svg> Linked
        </li>
        <li className="cmap-legend-item">
          <svg className="cmap-legend-line" viewBox="0 0 28 6" aria-hidden="true"><path className="cmap-line is-legend is-review" d="M0 3H28" /></svg> Needs review
        </li>
      </ul>
      <svg className="cmap-lines" aria-hidden="true" focusable="false">
        {lines.map((l) => (
          <path
            key={l.id}
            d={l.d}
            className={`cmap-line${l.state !== "linked" ? " is-review" : ""}${l.emphasized ? " is-emphasized" : focus ? " is-dimmed" : ""}`}
          />
        ))}
      </svg>
      {suggestions.length > 0 && (
        <div className="cmap-suggestions" role="region" aria-label="Cluster topology suggestions" data-testid="cmap-cluster-suggestions" data-cobs="">
          {suggestions.map((s) => {
            const names = s.profile_ids.map((id) => dbById.get(id)?.name ?? id);
            const title = s.name ? `${s.label} (${s.name})` : s.label;
            return (
              <p key={`${s.field}:${s.value}`} className="cmap-suggestion" data-testid="cmap-cluster-suggestion">
                <Icon name="topology" size={14} />
                <span className="cmap-suggestion-text">
                  <bdi>{names.join(", ")}</bdi> reported the same{" "}
                  {s.name ? <>{s.label} (<bdi>{s.name}</bdi>)</> : s.label}, but are not in one topology together.
                </span>
                {onCreateTopologyFrom && (
                  <button
                    type="button"
                    className="button small"
                    data-action="create-topology-from-cluster"
                    aria-label={`Create topology from this cluster: ${title}`}
                    disabled={busy}
                    onClick={() => onCreateTopologyFrom(s)}
                  >
                    Create topology from this cluster
                  </button>
                )}
              </p>
            );
          })}
        </div>
      )}
      <Tier id="topologies" title="Topologies" areaLabel="topologies" kind="topology"
        count={ordered.topologies.length} total={areaTotals.topologies}
        addLabel="New topology…" busy={busy} onAdd={onAdd}
        empty={tierEmpty(ordered.topologies.length, savedAreas.topologies, "No topologies. Group database connections to open them together.")}>
        {ordered.topologies.map(renderTopology)}
      </Tier>
      <Tier id="servers" title="Server connections" areaLabel="server connections" kind="server"
        count={ordered.servers.length} total={areaTotals.servers}
        addLabel="Link SSH connection…" busy={busy} onAdd={onAdd}
        empty={tierEmpty(ordered.servers.length, savedAreas.servers, "No server connections. Link an SSH connection to a database connection to manage its service.")}>
        {ordered.servers.map(renderServer)}
      </Tier>
      <div className="cmap-base">
        <Tier id="databases" title="Database connections" areaLabel="database connections" kind="database"
          count={ordered.databases.length} total={areaTotals.databases}
          addLabel="Add connection" busy={busy} onAdd={onAdd} className="is-database"
          empty={tierEmpty(ordered.databases.length, savedAreas.databases, "No database connections. Add one to read a server.")}>
          {ordered.databases.map(renderDatabase)}
        </Tier>
        <Tier id="ssh" title="SSH connections" areaLabel="SSH connections" kind="ssh"
          count={ordered.ssh.length} total={areaTotals.ssh}
          addLabel="Add SSH connection…" busy={busy} onAdd={onAdd} className="is-ssh"
          empty={tierEmpty(ordered.ssh.length, savedAreas.ssh, "No SSH connections. Add one to reach a server's host.")}>
          {ordered.ssh.map(renderSsh)}
        </Tier>
      </div>
    </div>
  );
}
