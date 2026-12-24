// Sheet for linking a saved database connection with an SSH connection on the
// same host (creating or replacing a server connection). Reads the current
// access revision when a database connection is chosen and saves through
// remote/access/save using the same fields, revision conflict handling, busy
// state and validation as RemoteSettings.tsx.
import { useEffect, useId, useRef, useState } from "react";
import { SSH_STALE_TEXT, staleReason } from "./connectionsIdentity";
import type { ConnDatabase, ConnServer, ConnSsh } from "./connectionsModel";
import { ConfirmSheet, Select } from "./kit";
import {
  isRevisionConflict,
  remoteAccessGet,
  remoteAccessSave,
  remoteUnitProblem,
  type RemoteAccess,
} from "./remoteApi";

export type ServerLinkSheetProps = {
  databases: ConnDatabase[];
  ssh: ConnSsh[];
  servers: ConnServer[];
  profileId?: string;
  sshId?: string;
  onClose: () => void;
  onSaved: (profileId?: string) => void;
};

function formatDatabaseOption(db: ConnDatabase, existing: ConnServer | undefined): string {
  const base =
    db.name && db.target && !db.name.includes(db.target)
      ? `${db.name} (${db.target})`
      : db.name || db.target || db.id;
  return existing ? `${base} · already linked` : base;
}

function formatSshOption(conn: ConnSsh): string {
  if (conn.name && conn.target && !conn.name.includes(conn.target)) {
    return `${conn.name} (${conn.target})`;
  }
  return conn.name || conn.target || conn.id;
}

function errorMessage(err: unknown, fallback: string): string {
  const message = (err as { message?: unknown } | null)?.message;
  return typeof message === "string" && message ? message : fallback;
}

export function ServerLinkSheet({
  databases,
  ssh,
  servers,
  profileId: initialProfileId,
  sshId: initialSshId,
  onClose,
  onSaved,
}: ServerLinkSheetProps) {
  const validInitialProfile =
    initialProfileId && databases.some((d) => d.id === initialProfileId) ? initialProfileId : "";
  const initialExisting = validInitialProfile
    ? servers.find((s) => s.profile_id === validInitialProfile)
    : undefined;
  const validInitialSsh =
    initialSshId && ssh.some((s) => s.id === initialSshId)
      ? initialSshId
      : initialExisting &&
          initialExisting.source !== "galera" &&
          initialExisting.state === "linked" &&
          ssh.some((s) => s.id === initialExisting.ssh_connection_id)
        ? initialExisting.ssh_connection_id
        : "";

  const [selectedProfileId, setSelectedProfileId] = useState(validInitialProfile);
  const [selectedSshId, setSelectedSshId] = useState(validInitialSsh);
  const [unit, setUnit] = useState(initialExisting?.unit || "");
  const [loading, setLoading] = useState(Boolean(validInitialProfile));
  const [loadError, setLoadError] = useState("");
  const [loadedProfileId, setLoadedProfileId] = useState("");
  const [loadedAccess, setLoadedAccess] = useState<RemoteAccess | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  const sshTouched = useRef(Boolean(initialSshId));
  const unitTouched = useRef(false);
  const actionSeq = useRef(0);
  const loadSeq = useRef(0);
  const loadAbort = useRef<AbortController | null>(null);
  const selectedProfileRef = useRef(selectedProfileId);
  selectedProfileRef.current = selectedProfileId;
  const sshRef = useRef(ssh);
  sshRef.current = ssh;

  const dbSelectId = useId();
  const sshSelectId = useId();
  const unitInputId = useId();
  const unitHintId = useId();
  const unitProblemId = useId();
  const replaceNoteId = useId();

  useEffect(
    () => () => {
      actionSeq.current++;
      loadSeq.current++;
      loadAbort.current?.abort();
    },
    [],
  );

  async function loadAccess(targetProfileId: string, options?: { afterConflict?: boolean }) {
    loadAbort.current?.abort();
    const controller = new AbortController();
    loadAbort.current = controller;
    const seq = ++loadSeq.current;
    setLoading(true);
    setLoadError("");
    setLoadedProfileId("");
    setLoadedAccess(null);
    if (!options?.afterConflict) setError("");
    try {
      const result = await remoteAccessGet(targetProfileId, controller.signal);
      if (
        loadSeq.current !== seq ||
        controller.signal.aborted ||
        selectedProfileRef.current !== targetProfileId
      ) {
        return;
      }
      setLoadedProfileId(targetProfileId);
      setLoadedAccess(result.access);
      if (!unitTouched.current) {
        setUnit(result.access?.unit || "");
      }
      if (!sshTouched.current) {
        // Never pre-select the old SSH connection when the link is stale (valid === false).
        const nextSsh = result.access?.valid ? result.access.ssh_connection_id || "" : "";
        setSelectedSshId(
          nextSsh && sshRef.current.some((conn) => conn.id === nextSsh) ? nextSsh : "",
        );
      }
      if (options?.afterConflict) {
        setError("The link changed elsewhere. The latest settings are loaded; review and save again.");
      }
    } catch (err) {
      if (
        loadSeq.current !== seq ||
        controller.signal.aborted ||
        selectedProfileRef.current !== targetProfileId
      ) {
        return;
      }
      setError("");
      setLoadError(errorMessage(err, "Could not read the current link."));
    } finally {
      if (loadSeq.current === seq) {
        setLoading(false);
      }
    }
  }

  useEffect(() => {
    if (!selectedProfileId) {
      loadAbort.current?.abort();
      loadSeq.current++;
      setLoading(false);
      setLoadError("");
      setLoadedProfileId("");
      setLoadedAccess(null);
      return;
    }
    void loadAccess(selectedProfileId);
    return () => {
      loadAbort.current?.abort();
      loadSeq.current++;
    };
  }, [selectedProfileId]);

  const serverByProfileId = new Map(servers.map((s) => [s.profile_id, s]));
  const sshById = new Map(ssh.map((s) => [s.id, s]));
  const existingLink = selectedProfileId ? serverByProfileId.get(selectedProfileId) : undefined;
  const hasLoadedCurrent = Boolean(selectedProfileId) && loadedProfileId === selectedProfileId;
  const activeLink = hasLoadedCurrent
    ? loadedAccess
      ? {
          sshId: loadedAccess.ssh_connection_id || "",
          sshName: loadedAccess.ssh_name || "",
          stale: !loadedAccess.valid,
          staleReason:
            !loadedAccess.valid && loadedAccess.stale_reason === "ssh_target_changed"
              ? "ssh_target_changed"
              : null,
          missing:
            !loadedAccess.ssh_connection_id || !sshById.has(loadedAccess.ssh_connection_id),
        }
      : null
    : existingLink
      ? {
          sshId: existingLink.ssh_connection_id,
          sshName: "",
          stale: existingLink.state === "stale",
          staleReason: staleReason(existingLink),
          missing:
            existingLink.state === "missing" || !sshById.has(existingLink.ssh_connection_id),
        }
      : null;
  const activeSsh = activeLink?.sshId ? sshById.get(activeLink.sshId) : undefined;
  const activeSshLabel = activeSsh
    ? activeSsh.name || activeSsh.target || activeSsh.id
    : activeLink?.sshName || activeLink?.sshId || "";

  const trimmedUnit = unit.trim();
  const unitProblem = remoteUnitProblem(unit);
  const linkReady =
    Boolean(selectedProfileId) &&
    !loading &&
    !loadError &&
    loadedProfileId === selectedProfileId;
  const saveDisabled = !linkReady || !selectedSshId || !!unitProblem;

  const databaseOptions: [string, string][] = [
    ["", databases.length > 0 ? "Choose a database connection…" : "No saved database connections"],
    ...databases.map((db): [string, string] => [
      db.id,
      formatDatabaseOption(db, serverByProfileId.get(db.id)),
    ]),
  ];

  const sshOptions: [string, string][] = [
    ["", ssh.length > 0 ? "Choose an SSH connection…" : "No saved SSH connections"],
    ...ssh.map((conn): [string, string] => [conn.id, formatSshOption(conn)]),
  ];

  async function handleSave() {
    if (!linkReady || !selectedSshId || unitProblem || saving) return;
    const targetProfileId = selectedProfileId;
    const expectRevision = loadedAccess ? loadedAccess.revision : null;
    const seq = ++actionSeq.current;
    setSaving(true);
    setError("");
    try {
      await remoteAccessSave({
        profile_id: targetProfileId,
        ssh_connection_id: selectedSshId,
        unit: trimmedUnit || null,
        expect_revision: expectRevision,
      });
      if (actionSeq.current !== seq) return;
      onSaved(targetProfileId);
    } catch (err) {
      if (actionSeq.current !== seq) return;
      if (isRevisionConflict(err)) {
        sshTouched.current = false;
        unitTouched.current = false;
        if (selectedProfileRef.current === targetProfileId) {
          void loadAccess(targetProfileId, { afterConflict: true });
        } else {
          setError("The link changed elsewhere. The latest settings are loaded; review and save again.");
        }
      } else {
        setError(errorMessage(err, "Could not save the remote management link."));
      }
    } finally {
      if (actionSeq.current === seq) setSaving(false);
    }
  }

  function handleDatabaseChange(nextProfileId: string) {
    setSelectedProfileId(nextProfileId);
    setError("");
    setLoadError("");
    setLoadedProfileId("");
    setLoadedAccess(null);
    setLoading(Boolean(nextProfileId));
    const nextExisting = nextProfileId ? serverByProfileId.get(nextProfileId) : undefined;
    if (!unitTouched.current) {
      setUnit(nextExisting?.unit || "");
    }
    if (!sshTouched.current) {
      const nextSsh =
        nextExisting &&
        nextExisting.source !== "galera" &&
        nextExisting.state === "linked" &&
        ssh.some((s) => s.id === nextExisting.ssh_connection_id)
          ? nextExisting.ssh_connection_id
          : "";
      setSelectedSshId(nextSsh);
    }
  }

  return (
    <ConfirmSheet
      className="server-link-sheet"
      title="Link SSH connection"
      description="Pair a saved database connection with an SSH login on the same host to create a server connection."
      confirmTone="primary"
      confirmLabel="Save link"
      busy={saving}
      busyLabel="Saving link…"
      progress="Saving link"
      confirmDisabled={saveDisabled}
      onCancel={onClose}
      onConfirm={() => void handleSave()}
    >
      <form
        className="server-link-fields"
        onSubmit={(e) => {
          e.preventDefault();
          void handleSave();
        }}
      >
        <div className="field">
          <label htmlFor={dbSelectId}>Database connection</label>
          <Select
            id={dbSelectId}
            value={selectedProfileId}
            options={databaseOptions}
            disabled={saving || databases.length === 0}
            describedBy={activeLink ? replaceNoteId : undefined}
            onChange={handleDatabaseChange}
          />
          {databases.length === 0 && (
            <span className="hint">Add a database connection first.</span>
          )}
          {activeLink && (
            <span
              id={replaceNoteId}
              className="hint safety-hint is-warning server-link-replace-note"
              role="note"
            >
              {activeLink.missing
                ? "This database connection has a link to a deleted SSH connection. Saving replaces it."
                : activeLink.stale
                  ? activeLink.staleReason === "ssh_target_changed"
                    ? SSH_STALE_TEXT
                    : `Already linked to ${activeSshLabel} (address changed). Saving replaces this link.`
                  : `Already linked to ${activeSshLabel}. Saving replaces this link.`}
            </span>
          )}
        </div>

        {loading && (
          <p className="hint" role="status">
            Reading the current link…
          </p>
        )}

        {loadError && (
          <p className="form-error server-link-error" role="alert">
            {loadError}{" "}
            <button
              type="button"
              className="text-button"
              disabled={loading || saving}
              onClick={() => void loadAccess(selectedProfileId)}
            >
              Retry
            </button>
          </p>
        )}

        <div className="field">
          <label htmlFor={sshSelectId}>SSH connection</label>
          <Select
            id={sshSelectId}
            value={selectedSshId}
            options={sshOptions}
            disabled={saving || ssh.length === 0}
            onChange={(value) => {
              sshTouched.current = true;
              setSelectedSshId(value);
              setError("");
            }}
          />
          {ssh.length === 0 && (
            <span className="hint">Add an SSH connection first.</span>
          )}
        </div>

        <div className="field">
          <label htmlFor={unitInputId}>Service unit</label>
          <input
            id={unitInputId}
            type="text"
            value={unit}
            disabled={saving}
            spellCheck={false}
            autoCapitalize="off"
            autoCorrect="off"
            placeholder="Auto-detect (e.g. mysqld.service)"
            aria-invalid={unitProblem ? true : undefined}
            aria-describedby={unitProblem ? unitProblemId : unitHintId}
            onChange={(e) => {
              unitTouched.current = true;
              setUnit(e.target.value);
              setError("");
            }}
          />
          {unitProblem ? (
            <span className="form-error" id={unitProblemId} role="alert">
              {unitProblem}
            </span>
          ) : (
            <span className="hint" id={unitHintId}>
              Optional. Leave empty to auto-detect the database service unit on the SSH host.
            </span>
          )}
        </div>

        {error && (
          <p className="form-error server-link-error" role="alert">
            {error}
          </p>
        )}
      </form>
    </ConfirmSheet>
  );
}
