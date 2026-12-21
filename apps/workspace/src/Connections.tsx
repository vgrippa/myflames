// Shared connection controls and connection policy for the workspace.
import { createContext, useContext, useEffect, useRef, useState } from "react";
import { profileGroups, type Connection, type ConnectionType, type Profile } from "./api";
import { Icon } from "./components";
import { groupConnectionLabel, connectionLabel, sshKey, trimPasted, trimPastedEnd } from "./binding";
import { Popover, Select, closePopovers } from "./kit";
import { usePrivileges } from "./privileges";
import type { SessionConnection } from "./session";
import { lazyComponent } from "./lazy";

const PickerReadinessFacts = lazyComponent(() => import("./readiness").then((m) => m.ReadinessFacts));

const SYSTEM_DATABASES = ["mysql", "sys", "performance_schema", "information_schema", "villagesql"];
export function isSystemDatabase(name: string, flavor?: string) {
  const database = name.trim().toLowerCase();
  return SYSTEM_DATABASES.includes(database) && (database !== "villagesql" || flavor === "villagesql");
}

/** The connection the Query editor and Server send requests to. The password
 * is typed for this page only and is never part of the saved session. */
export type ActiveConnection = {
  /** Saved connection id, or "" for settings that are not saved. */
  id: string;
  fields: SessionConnection;
  password: string;
};

/** Plain-language location of a remembered password ("saved in macOS Keychain"). */
export function storedIn(backend?: string, label?: string) {
  return backend === "vault"
    ? "encrypted on this computer"
    : `saved in ${label || "the system credential store"}`;
}
/** "Password saved in macOS Keychain" or "No saved password". */
export function passwordStatus(p?: Profile) {
  return p?.has_saved_password
    ? `Password ${storedIn(p.secret_backend, p.secret_backend_label)}`
    : "No saved password";
}
/** The non-secret fields of a connection or saved connection, in session
 * order. Spaces pasted around the host or CA path, or after the database,
 * are dropped as the server drops them (live.connection_options). Stored
 * group metadata stays on profiles; Group requests carry group_name. */
export function connectionFields(c: Partial<Connection>): SessionConnection {
  return {
    name: c.name || "",
    host: trimPasted(c.host || ""),
    port: c.port || 3306,
    user: c.user || "",
    database: trimPastedEnd(c.database || ""),
    ssl_mode: c.ssl_mode || "PREFERRED",
    ssl_ca: trimPasted(c.ssl_ca || ""),
    read_only: c.read_only === true,
    ...sshFields(c),
  };
}
/**
 * What the user meant by the text in the Host field: a host name or address
 * without the spaces a paste brings along, or the parts of a pasted
 * "host:port", "[IPv6]:port" or mysql:// / mariadb:// URL. Null when there is
 * nothing to change.
 */
export function splitHost(text: string): { host: string; port?: number; user?: string; password?: string; database?: string } | null {
  const value = trimPasted(text);
  const url = /^(mysql|mariadb|mysqlx):\/\//i.test(value) ? (() => { try { return new URL(value); } catch { return null; } })() : null;
  if (url) {
    const decode = (s: string) => { try { return decodeURIComponent(s); } catch { return s; } };
    const host = url.hostname.replace(/^\[(.*)\]$/, "$1");
    if (!host) return null;
    const database = decode(url.pathname.replace(/^\//, ""));
    return {
      host,
      ...(url.port ? { port: Number(url.port) } : {}),
      ...(url.username ? { user: decode(url.username) } : {}),
      ...(url.password ? { password: decode(url.password) } : {}),
      ...(database ? { database } : {}),
    };
  }
  // One colon only: an IPv6 address has several and keeps them.
  const pair = value.match(/^\[([0-9A-Fa-f:.]+(?:%[\w.-]+)?)\]:(\d{1,5})$/) || value.match(/^([^:\s[\]]+):(\d{1,5})$/);
  if (pair && Number(pair[2]) >= 1 && Number(pair[2]) <= 65535) return { host: pair[1], port: Number(pair[2]) };
  const bracketed = value.match(/^\[([0-9A-Fa-f:.]+(?:%[\w.-]+)?)\]$/);
  if (bracketed) return { host: bracketed[1] };
  return value === text ? null : { host: value };
}
/** "analyst@127.0.0.1:3306", or "analyst@127.0.0.1:3306 via bastion" through SSH. */
export function connectionTarget(c: Pick<Connection, "user" | "host" | "port"> & Partial<Pick<Connection, "ssh_host">>) {
  if (!c.host) return "No connection";
  const via = trimPasted(c.ssh_host || "");
  return `${c.user ? `${c.user}@` : ""}${c.host}:${c.port}${via ? ` via ${via}` : ""}`;
}
/** Default name for a new connection: user@host (plus :port when port is not 3306). */
export function defaultConnectionName(user: string, host: string, port: number): string {
  const split = splitHost(host || "");
  const h = split ? split.host : trimPasted(host || "");
  const u = (split?.user ?? user ?? "").trim();
  const p = split?.port ?? Number(port);
  if (!h) return u;
  const portSuffix = Number.isInteger(p) && p >= 1 && p <= 65535 && p !== 3306 ? `:${p}` : "";
  return `${u ? `${u}@` : ""}${h}${portSuffix}`;
}
// ---- Write safety: Production, Development, Read-only (db-operations) ------

/** The write safety of the connection in use, as the server judges it
 * (dbops.connection_safety): the saved connection's type and read-only flag
 * while the settings in use keep its host, port, user and TLS settings;
 * otherwise Production, read-only when either the saved connection or the
 * settings in use ask for it. An unsaved connection is always Production. The
 * request carries the result, so the server's answer is the same. */
export type Safety = {
  type: ConnectionType;
  read_only: boolean;
  /** A saved connection whose host, port, user and TLS settings are in use. */
  endpointMatches: boolean;
  /** False until the saved connections are loaded (the type is not known yet). */
  known: boolean;
};
/** Host, port, user, TLS and SSH settings, compared like workspace_store.ENDPOINT_FIELDS. */
export function endpoint(c: Partial<Connection>) {
  const base = [trimPasted(c.host || "") || "127.0.0.1", Number(c.port) || 3306, c.user || "", c.ssl_mode || "", trimPasted(c.ssl_ca || "")];
  const ssh = sshKey(c);
  return JSON.stringify(ssh ? [...base, ssh] : base);
}
export function sameEndpoint(a: Partial<Connection>, b: Partial<Connection>) {
  return endpoint(a) === endpoint(b);
}
export function connectionSafety(active: ActiveConnection, profiles: Profile[] | null): Safety {
  const asked = active.fields.read_only === true;
  if (!active.id) return { type: "production", read_only: asked, endpointMatches: false, known: true };
  const profile = profiles?.find((p) => p.id === active.id);
  if (!profile) return { type: "production", read_only: asked, endpointMatches: false, known: !!profiles };
  const matches = sameEndpoint(active.fields, profile);
  return {
    type: matches && profile.type === "development" ? "development" : "production",
    // While its endpoint is in use the saved connection decides (so a change
    // made elsewhere shows on the next read of the list); with other
    // settings on screen, their own read-only choice counts too (the server
    // takes either: a request never lowers the protection).
    read_only: profile.read_only === true || (!matches && asked),
    endpointMatches: matches,
    known: true,
  };
}
export const TYPE_LABEL: Record<ConnectionType, string> = { production: "Production", development: "Development" };
export function TypeDot({ type, readOnly }: { type: ConnectionType; readOnly?: boolean }) {
  const label = readOnly ? `${TYPE_LABEL[type]}, read-only` : TYPE_LABEL[type];
  return <span className={`type-dot is-${readOnly ? "read-only" : type}`} role="img" aria-label={label} title={label} />;
}
/** Type and Read-only as two compact pills in a connection row or the Audit
 * log. They never merge into one truncating string: a read-only Development
 * connection keeps its teal pill and the Read-only outline beside it. */
export function SafetyTags({ type, readOnly }: { type: ConnectionType; readOnly: boolean }) {
  return (
    <span className="safety-tags">
      <span className={`type-tag is-${type}`}>{TYPE_LABEL[type]}</span>
      {readOnly && <span className="type-tag is-read-only">Read-only</span>}
    </span>
  );
}
export const groupTag = (g?: string) => g ? <span className="connection-group-tag" title={`Topology ${g}`}>{g}</span> : null;
/**
 * The write policy of the connection in use, for write actions (Kill). While
 * it is not known (saved connections not loaded, or the list failed),
 * `blocked` says why and write actions stay off. `check` reads the saved
 * connections again right before a write is sent and returns the request
 * connection with the type and read-only flag as they are now, so a sheet
 * confirmed under another policy (changed in another tab or the CLI) sends
 * nothing: its connection key no longer matches.
 */
export type WritePolicy = { blocked: string; check: (connection?: Connection) => Promise<Connection> };
export const WritePolicyContext = createContext<WritePolicy | null>(null);
export function useWritePolicy() {
  return useContext(WritePolicyContext);
}

/** Shared saved-profile connection builder and remote_access.revision cache for
 * lazy Connections children (ConnectionsInspector, RemoteSettings) without
 * pulling remoteApi into the entry chunk. */
export type ConnectionsRemoteContextValue = {
  buildConnection(profileId: string, groupName?: string): Connection | null;
  revisions: Record<string, number>;
  recordRevision(profileId: string, revision: number | null | undefined): void;
  setRevision(profileId: string, revision: number | null | undefined): void;
  clearRevision(profileId: string): void;
  reloadHub(): void;
};
export const ConnectionsRemoteContext = createContext<ConnectionsRemoteContextValue | null>(null);
export function useConnectionsRemote() {
  return useContext(ConnectionsRemoteContext);
}
/** The write safety of the connection in use, first in the window footer of
 * the places that send to it (Query editor, Server, Workload, Replication,
 * Tuning): Production asks before every change, Read-only refuses them,
 * Development asks only before risky ones. While the policy is not known it
 * assumes Production and says why (`unknown`: "loading" or the error text),
 * with Retry after a failure. A dot plus words, never color alone; the full
 * sentence is its accessible name and tooltip. */
export function SafetyStatus({
  safety,
  name,
  unknown,
  onRetry,
}: {
  safety: Safety;
  name: string;
  unknown?: string;
  onRetry?: () => void;
}) {
  const loading = unknown === "loading";
  const [state, word, detail, sentence] = !safety.known
    ? [
        "unknown",
        "Production assumed",
        loading ? "reading settings" : "settings not loaded",
        loading
          ? `Production assumed: reading the settings of ${name}; changes stay off until they load`
          : `Production assumed: could not read the settings of ${name}${unknown ? ` (${unknown})` : ""}; changes stay off until they load`,
      ]
    : safety.read_only
      ? ["read-only", "Read-only", "changes refused", `Read-only: myflames refuses every change on ${name}`]
      : safety.type === "production"
        ? ["production", "Production", "changes ask first", `Production: every change on ${name} asks first`]
        : ["development", "Development", "risky changes ask first", `Development: changes on ${name} ask first only when risky`];
  return (
    <span className={`safety-status is-${state}`} data-status="safety" data-safety={state} title={sentence}>
      <span className="safety-status-dot" aria-hidden="true" />
      <span className="safety-status-text" role="note" aria-label={sentence}>
        <strong>{word}</strong>{" "}
        <span className="safety-status-detail" aria-hidden="true">· {detail}</span>
      </span>
      {!safety.known && !loading && onRetry && (
        <button type="button" className="safety-retry" onClick={onRetry} aria-label={`Retry reading the settings of ${name}`}>
          Retry
        </button>
      )}
    </span>
  );
}

/** A thin decorative strip along the top edge of the window on places that send
 * to the connection in use. Hidden from assistive technology; the type word
 * stays in the window footer. */
export function ConnectionTypeStrip({ safety }: { safety: Safety }) {
  const state = !safety.known ? "production" : safety.read_only ? "read-only" : safety.type;
  return <div className={`connection-type-strip is-${state}`} data-connection-strip={state} aria-hidden="true" />;
}

/** The band at the top of every write review sheet: names the connection's
 * type in words and shows the reviewed connection target, colored with the
 * same token as the top-edge strip. The target is connectionLabel's, so a
 * connection through SSH reads "Prod (app@127.0.0.1:3306 via bastion)": the
 * database host alone would name another server. */
export function ConnectionTypeBand({
  connection,
  label,
  type,
  readOnly,
}: {
  connection?: {
    name?: string | null;
    host?: string | null;
    port?: number | null;
    user?: string | null;
    ssl_mode?: string | null;
    ssh_host?: string | null;
    type?: ConnectionType | string | null;
    read_only?: boolean | null;
  } | null;
  label?: string;
  type?: string;
  readOnly?: boolean;
}) {
  const rawType = type || connection?.type;
  const resolvedType: ConnectionType = rawType === "development" ? "development" : "production";
  const isReadOnly = readOnly ?? connection?.read_only === true;
  const state = isReadOnly ? "read-only" : resolvedType;
  const typeWord = isReadOnly ? `Read-only (${TYPE_LABEL[resolvedType]})` : TYPE_LABEL[resolvedType];
  const full = connection?.host
    ? {
        name: connection.name || undefined,
        host: connection.host,
        port: connection.port || 3306,
        user: connection.user || "",
        ssl_mode: connection.ssl_mode || "",
        ssh_host: connection.ssh_host || "",
      }
    : null;
  const targetText = full
    ? full.name
      ? connectionLabel(full)
      : label || connectionLabel(full)
    : label || "No connection";
  return (
    <div className={`connection-type-band is-${state}`} data-connection-type={state}>
      <span className="connection-type-band-dot" aria-hidden="true" />
      <strong>{typeWord}</strong>
      <span className="connection-type-band-sep" aria-hidden="true">·</span>
      <span className="connection-type-band-target" title={targetText}>{targetText}</span>
    </div>
  );
}

/** What a request sends: the active settings, its typed password, and the
 * saved connection id so the server can fill a remembered password, with the
 * type and read-only flag it is judged by (binding.ts connectionKey). */
export function requestConnection(active: ActiveConnection, safety?: Safety): Connection {
  // Empty host alone is not enough: the backend defaults it to localhost.
  // An invalid port keeps a cleared picker from opening a new local session.
  const c: Connection = { ...active.fields, port: active.fields.host ? active.fields.port : 0, password: active.password };
  if (safety) {
    c.type = safety.type;
    c.read_only = safety.read_only;
  }
  return active.id ? { ...c, profile_id: active.id } : c;
}
// The API has no usage history. Keep only observations from this page lifetime,
// never substitute the profile's modification time for its last use.
export const lastUsed = new Map<string, string>();
export function recordConnectionUse(id: string) {
  if (id) lastUsed.set(id, new Date().toISOString());
}

/**
 * The compact active-connection picker in the Query editor and Server
 * headers: which connection is in use, a switch, the password when none is
 * saved, and a way to Home's Connections.
 */
export function ConnectionPicker({
  profiles,
  active,
  safety,
  onSwitch,
  onPassword,
  onPasswordCommit,
  onManage,
  onAdd,
  onAccount,
  onOpenGroup,
  onEditGroup,
  activeGroup = null,
  note,
}: {
  profiles: Profile[];
  active: ActiveConnection;
  /** The type and read-only flag the connection in use is judged by. */
  safety: Safety;
  onSwitch: (id: string) => void;
  onPassword: (password: string) => void;
  onPasswordCommit?: () => void;
  onManage: () => void;
  /** New connection…: Home's Add connection form. */
  onAdd?: () => void;
  /** Opens Account and privileges for the connection in use. */
  onAccount?: () => void;
  /** Open a connection group as one Group connection (an explicit open). */
  onOpenGroup?: (name: string) => void;
  /** Edit a group in the group editor sheet. */
  onEditGroup?: (name: string) => void;
  /** The Group connection in use, or null for a plain connection. */
  activeGroup?: { name: string; count: number } | null;
  /** A one-off remark, such as a connection that no longer exists. */
  note?: string;
}) {
  const privileges = usePrivileges();
  const profile = profiles.find((p) => p.id === active.id);
  const groups = profileGroups(profiles);
  const saved = !!profile?.has_saved_password;
  const [override, setOverride] = useState(false);
  const passwordField = useRef<HTMLInputElement>(null);
  const committedPassword = useRef(active.password);
  useEffect(() => { committedPassword.current = active.password; }, [active.id]);
  function commitPassword(password = active.password) {
    if (password === committedPassword.current) return;
    committedPassword.current = password;
    onPasswordCommit?.();
  }
  useEffect(() => { if (override) passwordField.current?.focus(); }, [override]);
  useEffect(() => setOverride(false), [active.id]);
  const hasConnection = !!active.fields.host;
  const showPassword = hasConnection && (!saved || override || !!active.password);
  // A Group connection names the group; a plain connection names itself.
  const name = activeGroup
    ? groupConnectionLabel(activeGroup.name, activeGroup.count)
    : active.fields.name || connectionTarget(active.fields);
  const state = active.password
    ? "Typed password"
    : saved
      ? passwordStatus(profile)
      : "No password entered";
  return (
    <div className="connection-picker" role="group" aria-label="Connection in use">
      <Popover label={hasConnection ? `Connection in use: ${name} · ${connectionTarget(active.fields)} · ${safety.known ? `${TYPE_LABEL[safety.type]}${safety.read_only ? " · Read-only" : ""}` : "Production assumed · settings not loaded"}` : "No connection"}
        className="connection-popover" buttonClassName="connection-pill" wide
        trigger={<>
          {hasConnection && (safety.known ? <TypeDot type={safety.type} readOnly={safety.read_only} /> : <span className="status-dot is-unknown" aria-label="Policy unknown" role="img" />)}
          <span className="connection-pill-name">{name}</span>
          {groupTag(activeGroup ? activeGroup.name : profile?.group)}
          <span className="picker-target">{active.fields.name ? ` · ${connectionTarget(active.fields)}` : ""}</span>
          {/* The badges' space is reserved while the settings load (Production
              is assumed meanwhile, as the window footer says): they appear
              without moving the pill or the rest of the toolbar. */}
          {hasConnection && (() => {
            const badgeType = safety.known ? safety.type : "production";
            const badgeReadOnly = safety.known && safety.read_only;
            return <>
              <span className={`safety-tags${safety.known ? "" : " is-reserved"}`} aria-hidden={safety.known ? undefined : true}>
                <span className={`type-tag is-${badgeType}`}>{TYPE_LABEL[badgeType]}</span>
                {badgeReadOnly && <span className="type-tag is-read-only">Read-only</span>}
              </span>
              {/* Where the pills yield to width, a short type word stays beside the
                  dot (the Popover label names the type in full). */}
              <span className={`connection-pill-type is-${badgeType}${badgeReadOnly ? " is-read-only" : ""}${safety.known ? "" : " is-reserved"}`} aria-hidden="true">
                {badgeType === "development" ? "Dev" : "Prod"}
              </span>
            </>;
          })()}
          <span className="down-chevron"><Icon name="disclosure" size={12} /></span>
        </>}>
        <div className="picker-panel">
          <h3 className="popover-title">Connection in use</h3>
          <label className="field">Connection
            <Select label="Connection" value={activeGroup ? "group-connection" : active.id} onChange={id => {
              if (id === "group-connection") return;
              onSwitch(id);
              const chosen = profiles.find(p => p.id === id);
              // The probe sends the connection fields only (connectionFields):
              // stored group metadata never leaves the profile list.
              if (chosen) void import("./readiness").then((m) => m.checkReadiness({ ...connectionFields(chosen), type: chosen.type, profile_id: chosen.id,
                password: id === active.id ? active.password : "" }).catch(() => {}));
            }} options={[
              ...(activeGroup ? [["group-connection", name] as [string, string]] : []),
              ...(profile ? [] : [[active.id, hasConnection ? `${name} (not saved)` : "No connection"] as [string, string]]),
              ...profiles.map((p): [string, string] => [p.id, p.group ? `${p.name} (${p.group})` : p.name]),
            ]} />
          </label>
          {groups.length > 0 && (
            <section className="group-connections-section" aria-label="Topologies">
              <h4 className="group-connections-title">Topologies</h4>
              <ul className="group-connections-list">
                {groups.map((g) => {
                  const isActive = activeGroup?.name === g.name;
                  return (
                    <li key={g.name} className={`group-connection-row${isActive ? " is-active" : ""}`} data-group={g.name}>
                      <button type="button" className="group-connection-open"
                        aria-label={isActive ? `Refresh topology ${g.name}` : `Open topology ${g.name}`}
                        onClick={() => { closePopovers(); onOpenGroup?.(g.name); }}>
                        <span className="group-connection-name">{g.name}</span>
                        <span className="group-connection-count">· {g.count} {g.count === 1 ? "server" : "servers"}</span>
                        <SafetyTags type={g.type} readOnly={g.read_only} />
                      </button>
                      <span className="group-connection-actions">
                        {isActive && <span className="group-connection-active-note">In use</span>}
                        <button type="button" className="button small" data-action="edit-group"
                          aria-label={`Edit topology ${g.name}`}
                          onClick={() => { closePopovers(); onEditGroup?.(g.name); }}>Edit topology…</button>
                      </span>
                    </li>
                  );
                })}
              </ul>
            </section>
          )}
          {hasConnection && <>
          <p className="picker-endpoint">{connectionTarget(active.fields)}{active.fields.database ? ` · ${active.fields.database}` : ""}</p>
          <PickerReadinessFacts connection={{ ...active.fields, profile_id: active.id || undefined, type: profile?.type }} details />
          <p className="hint">TLS {active.fields.ssl_mode}</p>
          {hasConnection && safety.known && <SafetyTags type={safety.type} readOnly={safety.read_only} />}
          <p className={`picker-state${saved && !active.password ? " saved" : ""}`}>{state}</p>
          {showPassword ? <label className="field">Session password
            <span className="picker-password-row">
              <input ref={passwordField} type="password" className="picker-password" aria-label={`Password for ${name}`}
                placeholder={saved ? "Saved password" : "Password"} autoComplete="current-password"
                value={active.password} onChange={(e) => onPassword(e.target.value)}
                onBlur={() => commitPassword()}
                onKeyDown={e => { if (e.key === "Enter") { e.preventDefault(); commitPassword(); } }} />
              <button type="button" className="button picker-password-set" disabled={active.password === committedPassword.current}
                title="Use this password for this window"
                onClick={() => commitPassword()}>Set</button>
            </span>
            <span className="hint">Set, Enter or leaving the field applies it for this window. It is never saved.</span>
          </label> : <button className="button" onClick={() => setOverride(true)}>Use a different password</button>}
          {saved && showPassword && <button className="button" onClick={() => { onPassword(""); commitPassword(""); setOverride(false); }}>Use saved password</button>}
          </>}
          {!hasConnection && <p className="hint">Choose a connection to work with a server.</p>}
          {note && <p className="hint picker-note" role="status">{note}</p>}
          {hasConnection && privileges?.report?.account && <p className="hint picker-account">Connected as {privileges.report.account}</p>}
          <div className="picker-actions">
            {onAdd && <button type="button" className="button picker-new" onClick={() => { closePopovers(); onAdd(); }}>
              <Icon name="plus" size={14} /> New connection…</button>}
            <button type="button" className="button picker-manage" onClick={() => { closePopovers(); onManage(); }}>Manage connections…</button>
            {hasConnection && privileges && onAccount && <button type="button" className="button picker-account-button" aria-haspopup="dialog"
              onClick={() => { closePopovers(); onAccount(); }}>Account and privileges…</button>}
          </div>
        </div>
      </Popover>
    </div>
  );
}

// ---- Connect through SSH (myflames/ssh_tunnel.py) ----------------------------
//
// A connection can reach its server through an SSH tunnel that the backend
// opens with the system ssh and the user's own ~/.ssh/config, keys and agent.
// Host and Port then name the database as the SSH host reaches it.

/** The SSH fields of a connection as they are sent (pasted spaces dropped),
 * or none for a direct connection: SSH user and port count only with a host. */
export function sshFields(c: Partial<Connection>): Pick<Connection, "ssh_host" | "ssh_user" | "ssh_port"> {
  const host = trimPasted(c.ssh_host || "");
  if (!host) return {};
  const user = trimPasted(c.ssh_user || ""), port = Number(c.ssh_port) || 0;
  return { ssh_host: host, ...(user ? { ssh_user: user } : {}), ...(port ? { ssh_port: port } : {}) };
}
/** What is wrong with the SSH fields, as the server checks them
 * (ssh_tunnel.ssh_fields), or "". */
export function sshProblem(c: Partial<Connection>): string {
  const host = trimPasted(c.ssh_host || ""), user = trimPasted(c.ssh_user || ""), port = Number(c.ssh_port) || 0;
  if (!host) return user || port ? "Enter the SSH host, or clear SSH user and SSH port." : "";
  if (host.includes("@")) return "Enter the SSH user in SSH user, not in SSH host.";
  if (/[:/]/.test(host)) return "Enter only the SSH host name or alias in SSH host, and the port in SSH port.";
  if (!/^[A-Za-z0-9_][A-Za-z0-9._-]{0,252}$/.test(host))
    return "SSH host: letters, digits, dots, hyphens and underscores, not starting with a hyphen.";
  if (user && !/^[A-Za-z0-9_][A-Za-z0-9._@-]{0,127}$/.test(user))
    return "SSH user: letters, digits, dots, hyphens, underscores or @, not starting with a hyphen or @.";
  if (port && !(Number.isInteger(port) && port >= 1 && port <= 65535)) return "Enter an SSH port from 1 to 65535, or leave it empty.";
  return "";
}
