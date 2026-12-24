// The form's Connect through SSH and Remote management sections. They load
// beside the first render (like the readiness strip) and stay out of the
// entry chunk; Connections.tsx keeps sshProblem for the form's validation.
import { useEffect, useId, useRef, useState, type RefObject } from "react";
import { api, type Connection, type ConnectionType } from "./api";
import { trimPasted } from "./binding";
import { isSystemDatabase, sshProblem, storedIn } from "./Connections";
import { Checkbox, InfoPopover, Segmented, Select } from "./kit";
import { SSL_MODES } from "./session";
import { lazyComponent } from "./lazy";

const RemoteSettingsBody = lazyComponent(() => import("./RemoteSettings").then((m) => m.RemoteSettingsBody));

const TYPE_DATABASE_OPTION = "__type_database__";
const SHOW_SYSTEM_DATABASES_OPTION = "__show_system_databases__";
const HIDE_SYSTEM_DATABASES_OPTION = "__hide_system_databases__";

/** What each type confirms, for the ⓘ next to Type. */
function TypeInfo() {
  return (
    <InfoPopover label="About connection types">
      <p>Production asks before every change myflames sends. Development asks only before risky ones: DDL, KILL, SET GLOBAL, and UPDATE or DELETE without a key.</p>
      <p>Read-only refuses every change, whatever the type. A connection used without saving is Production.</p>
    </InfoPopover>
  );
}
/** The small dot that names a connection's type (purple for Production, teal for Development). */

type EditFn = <K extends keyof Connection>(key: K, value: Connection[K]) => void;

/** The Password field with its saved-password notes. */
export function PasswordField({ draft, edit, editingId, usingSaved, savedPassword, canRemember, backend, backendLabel, busy, forgetting, forget }: {
  draft: Connection; edit: EditFn; editingId: string | null; usingSaved: boolean; savedPassword: boolean; canRemember: boolean;
  backend?: string; backendLabel?: string; busy: boolean; forgetting: boolean; forget: (id: string) => void;
}) {
  return (
    <div className="password-field">
              <label className="field">
                Password
                <input
                  type="password"
                  autoComplete="current-password"
                  value={draft.password || ""}
                  placeholder={usingSaved ? "Saved password" : ""}
                  aria-describedby={
                    savedPassword
                      ? "saved-password-hint"
                      : editingId
                        ? "no-saved-password-hint"
                        : undefined
                  }
                  onChange={(e) => edit("password", e.target.value)}
                />
              </label>
              {editingId && !savedPassword && (
                <p className="hint" id="no-saved-password-hint">
                  No password is saved for this connection. Enter it to connect
                  {canRemember ? "; Save connection asks whether to keep it." : "."}
                </p>
              )}
              {savedPassword && (
                <div className="saved-password">
                  <p className="hint" id="saved-password-hint">
                    {usingSaved
                      ? `Using the password ${storedIn(backend, backendLabel)}. Type a password to use a different one for this session.`
                      : "Using the typed password for this session. Clear the field to use the saved one."}
                  </p>
                  <button
                    className="text-button"
                    disabled={busy}
                    aria-busy={forgetting || undefined}
                    aria-disabled={forgetting || undefined}
                    onClick={() => { if (editingId && !forgetting) forget(editingId); }}
                  >
                    {forgetting ? "Forgetting…" : "Forget saved password"}
                  </button>
                </div>
              )}
            </div>
  );
}

/** The Default database and Topology fields. */
export function SchemaAndTopologyFields({ draft, edit, schemas, schemasError, flavor, typing, setTyping, showSystem, setShowSystem, schemaInputRef, existingGroups }: {
  draft: Connection; edit: EditFn; schemas: string[]; schemasError: string; flavor: string;
  typing: boolean; setTyping: (v: boolean) => void; showSystem: boolean; setShowSystem: (v: boolean) => void;
  schemaInputRef: RefObject<HTMLInputElement>; existingGroups: string[];
}) {
  const userSchemas = schemas.filter((s) => !isSystemDatabase(s, flavor));
  const systemSchemas = schemas.filter((s) => isSystemDatabase(s, flavor));
  const visibleSchemas = showSystem ? [...userSchemas, ...systemSchemas] : userSchemas;
  const showSchemaSelect = schemas.length > 0 && !typing && !schemasError;
  const setShowSystemSchemas = setShowSystem, setTypingSchema = setTyping, showSystemSchemas = showSystem;
  return (
    <>
            <label className="field">
              Default database
              {showSchemaSelect ? (
                <Select
                  label="Default database"
                  value={draft.database}
                  options={[
                    ["", "None"],
                    ...(draft.database && !visibleSchemas.includes(draft.database)
                      ? [[draft.database, draft.database] as [string, string]]
                      : []),
                    ...visibleSchemas.map((s): [string, string] => [s, s]),
                    ...(systemSchemas.length > 0
                      ? [
                          (showSystemSchemas
                            ? [HIDE_SYSTEM_DATABASES_OPTION, "Hide system databases"]
                            : [SHOW_SYSTEM_DATABASES_OPTION, "Show system databases"]) as [string, string],
                        ]
                      : []),
                    [TYPE_DATABASE_OPTION, "Type a name…"],
                  ]}
                  onChange={(v) => {
                    if (v === SHOW_SYSTEM_DATABASES_OPTION) {
                      setShowSystemSchemas(true);
                      return;
                    }
                    if (v === HIDE_SYSTEM_DATABASES_OPTION) {
                      setShowSystemSchemas(false);
                      return;
                    }
                    if (v === TYPE_DATABASE_OPTION) {
                      setTypingSchema(true);
                      window.setTimeout(() => schemaInputRef.current?.focus());
                      return;
                    }
                    edit("database", v);
                  }}
                />
              ) : (
                <input
                  ref={schemaInputRef}
                  aria-label="Default database"
                  list="schema-list"
                  value={draft.database}
                  aria-describedby={schemasError ? "connection-schema-hint" : undefined}
                  onChange={(e) => edit("database", e.target.value)}
                />
              )}
              <datalist id="schema-list">
                {visibleSchemas.map((s) => (
                  <option key={s} value={s} />
                ))}
              </datalist>
              {schemasError && (
                <span className="hint" id="connection-schema-hint">
                  Could not read the database list ({schemasError}). Type a database name instead.
                </span>
              )}
            </label>
            <label className="field">
              Topology
              <input
                list="connection-group-list"
                maxLength={80}
                value={draft.group || ""}
                aria-describedby="connection-group-hint"
                onChange={(e) => edit("group", e.target.value)}
              />
              <datalist id="connection-group-list">
                {existingGroups.map((g) => (
                  <option key={g} value={g} />
                ))}
              </datalist>
              <span className="hint" id="connection-group-hint">
                Connections in the same topology may be read together to draw a cluster or replication environment. myflames never reads a saved connection outside the topology of the connection in use.
              </span>
            </label>
    </>
  );
}

/** The Type, Read-only and TLS settings. */
export function ConnectionSafetyAndTls({ draft, edit, editingId, shownType, chooseType, movedFromDevelopment, devForLabel }: {
  draft: Connection; edit: EditFn; editingId: string | null; shownType: ConnectionType;
  chooseType: (type: ConnectionType) => void; movedFromDevelopment: boolean; devForLabel: string;
}) {
  return (
    <>
          <div className="connection-safety" role="group" aria-labelledby="connection-type-label">
            <div className="safety-field">
              <span className="field-label" id="connection-type-label">
                Type
                <TypeInfo />
              </span>
              <Segmented<ConnectionType>
                label="Connection type"
                className="type-control"
                value={shownType}
                onChange={chooseType}
                options={[
                  { value: "production", label: "Production", title: "Asks before every change" },
                  { value: "development", label: "Development", title: "Asks only before risky changes" },
                ]}
              />
            </div>
            <Checkbox className="read-only-field" checked={draft.read_only === true} onChange={(v) => edit("read_only", v)}>
              Read-only
            </Checkbox>
          </div>
          {movedFromDevelopment ? (
            <p className="hint safety-hint is-warning" role="note">
              Development covers {devForLabel} only. Other host, port, user or TLS settings are Production until you
              choose Development again.
            </p>
          ) : (
            !editingId &&
            shownType === "development" && (
              <p className="hint safety-hint" role="note">
                Development applies once saved. Used without saving, a connection is Production.
              </p>
            )
          )}
          <details>
            <summary>TLS settings</summary>
            <div className="connection-fields">
              <label className="field">
                TLS mode
                <Select
                  value={draft.ssl_mode}
                  onChange={(v) => edit("ssl_mode", v)}
                  options={SSL_MODES.map((m): [string, string] => [m, m])}
                />
              </label>
              <label className="field">
                CA file path
                <input
                  value={draft.ssl_ca || ""}
                  onChange={(e) => edit("ssl_ca", e.target.value)}
                />
              </label>
            </div>
          </details>
    </>
  );
}

/** ssh/hosts (ssh-hosts-1.0): Host aliases of ~/.ssh/config, and whether ssh is installed. */
type SshHosts = { hosts: string[]; ssh_found: boolean; message: string };

/** Connect through SSH: the SSH host (a pick list of the Host aliases in
 * ~/.ssh/config, or any host name), SSH user and SSH port. Open while the
 * form's connection goes through SSH. */
export function SshSettings({ draft, edit, formKey }: {
  draft: Connection;
  edit: <K extends keyof Connection>(key: K, value: Connection[K]) => void;
  /** Changes when the form opens another connection. */
  formKey: number;
}) {
  const through = trimPasted(draft.ssh_host || "");
  const [open, setOpen] = useState(!!through);
  const [hosts, setHosts] = useState<SshHosts | null>(null);
  const asked = useRef(false);
  const listId = useId(), problemId = useId(), hintId = useId();
  const problem = sshProblem(draft);
  // Another connection in the form: open only when it goes through SSH.
  useEffect(() => setOpen(!!trimPasted(draft.ssh_host || "")), [formKey]);
  // The aliases are read once, when the section is first opened.
  useEffect(() => {
    if (!open || asked.current) return;
    asked.current = true;
    api<SshHosts>("ssh/hosts", {}).then(setHosts, () => setHosts({ hosts: [], ssh_found: true, message: "" }));
  }, [open]);
  return (
    // No class: a plain <details> gets the shared disclosure chevron (kit.css), like TLS settings.
    <details data-section="ssh" open={open} onToggle={(e) => setOpen((e.currentTarget as HTMLDetailsElement).open)}>
      <summary>Connect through SSH{through ? ` · ${through}` : ""}</summary>
      <div className="connection-fields">
        <label className="field">
          SSH host
          <input
            list={listId}
            value={draft.ssh_host || ""}
            spellCheck={false}
            autoCapitalize="off"
            autoCorrect="off"
            placeholder="Host alias or host name"
            aria-invalid={problem ? true : undefined}
            aria-describedby={problem ? `${problemId} ${hintId}` : hintId}
            onChange={(e) => edit("ssh_host", e.target.value)}
          />
          <datalist id={listId}>
            {(hosts?.hosts || []).map((h) => (
              <option key={h} value={h} />
            ))}
          </datalist>
        </label>
        {/* Port before user, like the database's Port and User above. */}
        <div className="field-pair">
          <label className="field">
            SSH port
            <input
              type="number"
              min="1"
              max="65535"
              value={draft.ssh_port || ""}
              placeholder="22"
              onChange={(e) => edit("ssh_port", e.target.value === "" ? 0 : +e.target.value)}
            />
          </label>
          <label className="field">
            SSH user
            <input
              value={draft.ssh_user || ""}
              spellCheck={false}
              autoCapitalize="off"
              autoCorrect="off"
              placeholder="From ~/.ssh/config"
              onChange={(e) => edit("ssh_user", e.target.value)}
            />
          </label>
        </div>
      </div>
      {problem && <span className="form-error" id={problemId} role="alert">{problem}</span>}
      <p className="hint" id={hintId}>
        Uses your SSH keys or agent. Password sign-in to SSH is not supported.
        {through ? " Host and Port above are the database as the SSH host reaches it, often 127.0.0.1." : ""}
      </p>
      {hosts && !hosts.ssh_found && <p className="hint safety-hint is-warning" role="note">{hosts.message}</p>}
    </details>
  );
}

/** Remote management section shell: keeps <details>, <summary> focus handling
 * and the unsaved hint eager; loads RemoteSettingsBody lazily on first open. */
export function RemoteSettings({
  profileId,
  formKey,
  saveRev,
  openRequest,
  onOpenFiles,
  onLinkChanged,
}: {
  profileId: string;
  formKey: number;
  saveRev: number;
  openRequest: number;
  onOpenFiles?: () => void;
  /** The link to an SSH connection was saved or removed here: the Connections views read it again. */
  onLinkChanged?: () => void;
}) {
  const lastSummary = useRef<string | null>(null);
  const [state, setState] = useState(() => ({ formKey, open: openRequest > 0, req: openRequest }));
  const [summary, setSummary] = useState<{ target: string; text: string }>({ target: "", text: "" });
  const lastOpenRequest = useRef(0);
  const openedFor = useRef("");
  const detailsRef = useRef<HTMLDetailsElement>(null);
  const summaryRef = useRef<HTMLElement>(null);
  const isOpen = state.req !== openRequest ? true : state.formKey === formKey ? state.open : false;
  const currentTarget = profileId ? `${formKey}:${profileId}` : "";

  useEffect(() => {
    if (openRequest === lastOpenRequest.current) return;
    lastOpenRequest.current = openRequest;
    setState({ formKey, open: true, req: openRequest });
    window.setTimeout(() => {
      detailsRef.current?.scrollIntoView({ block: "nearest" });
      summaryRef.current?.focus();
    });
  }, [openRequest, formKey]);

  if (isOpen && currentTarget) openedFor.current = currentTarget;
  const showBody = !!currentTarget && (isOpen || openedFor.current === currentTarget);
  const summarySuffix = summary.target === currentTarget ? summary.text : "";

  return (
    <details
      ref={detailsRef}
      data-section="remote"
      open={isOpen}
      onToggle={(e) => setState({ formKey, open: (e.currentTarget as HTMLDetailsElement).open, req: openRequest })}
    >
      <summary ref={summaryRef}>Remote management{summarySuffix}</summary>
      {!profileId ? (
        <p className="hint">Save the connection first.</p>
      ) : showBody ? (
        <RemoteSettingsBody
          key={currentTarget}
          profileId={profileId}
          formKey={formKey}
          saveRev={saveRev}
          open={isOpen}
          onOpenFiles={onOpenFiles}
          onSummary={(text) => {
            if (lastSummary.current !== null && lastSummary.current !== text) onLinkChanged?.();
            lastSummary.current = text;
            setSummary((prev) => (prev.target === currentTarget && prev.text === text ? prev : { target: currentTarget, text }));
          }}
        />
      ) : null}
    </details>
  );
}
