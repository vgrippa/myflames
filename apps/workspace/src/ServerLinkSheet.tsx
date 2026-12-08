// Sheet for linking a saved database connection with an SSH connection on the
// same host (creating or replacing a server connection). Saves through
// remote/access/get and remote/access/save using the same fields, revision
// conflict handling, busy state and validation as RemoteSettings.tsx.
import { useEffect, useId, useRef, useState } from "react";
import type { ConnDatabase, ConnServer, ConnSsh } from "./connectionsModel";
import { ConfirmSheet, Select } from "./kit";
import {
  isRevisionConflict,
  remoteAccessGet,
  remoteAccessSave,
  remoteUnitProblem,
} from "./remoteApi";

export type ServerLinkSheetProps = {
  databases: ConnDatabase[];
  ssh: ConnSsh[];
  servers: ConnServer[];
  profileId?: string;
  sshId?: string;
  onClose: () => void;
  onSaved: () => void;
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
      : initialExisting && ssh.some((s) => s.id === initialExisting.ssh_connection_id)
        ? initialExisting.ssh_connection_id
        : "";

  const [selectedProfileId, setSelectedProfileId] = useState(validInitialProfile);
  const [selectedSshId, setSelectedSshId] = useState(validInitialSsh);
  const [unit, setUnit] = useState(initialExisting?.unit || "");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  const sshTouched = useRef(!!initialSshId);
  const unitTouched = useRef(false);
  const actionSeq = useRef(0);
  const reloadSeq = useRef(0);
  const selectedProfileRef = useRef(selectedProfileId);
  selectedProfileRef.current = selectedProfileId;

  const dbSelectId = useId();
  const sshSelectId = useId();
  const unitInputId = useId();
  const unitHintId = useId();
  const unitProblemId = useId();
  const replaceNoteId = useId();

  useEffect(
    () => () => {
      actionSeq.current++;
      reloadSeq.current++;
    },
    [],
  );

  const serverByProfileId = new Map(servers.map((s) => [s.profile_id, s]));
  const sshById = new Map(ssh.map((s) => [s.id, s]));
  const existingLink = selectedProfileId ? serverByProfileId.get(selectedProfileId) : undefined;
  const existingSsh = existingLink ? sshById.get(existingLink.ssh_connection_id) : undefined;
  const existingSshLabel = existingSsh
    ? existingSsh.name || existingSsh.target || existingSsh.id
    : existingLink?.ssh_connection_id || "";

  const trimmedUnit = unit.trim();
  const unitProblem = remoteUnitProblem(unit);
  const saveDisabled = !selectedProfileId || !selectedSshId || !!unitProblem;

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

  async function reloadLatest(targetProfileId: string) {
    const seq = ++reloadSeq.current;
    try {
      const latest = await remoteAccessGet(targetProfileId);
      if (reloadSeq.current !== seq || selectedProfileRef.current !== targetProfileId) return;
      if (latest.access) {
        const nextSsh = latest.access.ssh_connection_id || "";
        if (!nextSsh || ssh.some((s) => s.id === nextSsh)) {
          setSelectedSshId(nextSsh);
        }
        setUnit(latest.access.unit || "");
      } else {
        setUnit("");
      }
    } catch {
      // Keep the conflict message already shown if reloading fails.
    }
  }

  async function handleSave() {
    if (!selectedProfileId || !selectedSshId || unitProblem || saving) return;
    const seq = ++actionSeq.current;
    reloadSeq.current++;
    setSaving(true);
    setError("");
    try {
      const current = await remoteAccessGet(selectedProfileId);
      if (actionSeq.current !== seq) return;
      await remoteAccessSave({
        profile_id: selectedProfileId,
        ssh_connection_id: selectedSshId,
        unit: trimmedUnit || null,
        expect_revision: current.access ? current.access.revision : null,
      });
      if (actionSeq.current !== seq) return;
      onSaved();
    } catch (err) {
      if (actionSeq.current !== seq) return;
      if (isRevisionConflict(err)) {
        setError("The link changed elsewhere. Reloaded the latest settings.");
        void reloadLatest(selectedProfileId);
      } else {
        const message = (err as { message?: unknown } | null)?.message;
        setError(typeof message === "string" && message ? message : "Could not save the remote management link.");
      }
    } finally {
      if (actionSeq.current === seq) setSaving(false);
    }
  }

  function handleDatabaseChange(nextProfileId: string) {
    reloadSeq.current++;
    setSelectedProfileId(nextProfileId);
    setError("");
    const nextExisting = nextProfileId ? serverByProfileId.get(nextProfileId) : undefined;
    if (!unitTouched.current) {
      setUnit(nextExisting?.unit || "");
    }
    if (!sshTouched.current) {
      const nextSsh =
        nextExisting && ssh.some((s) => s.id === nextExisting.ssh_connection_id)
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
            describedBy={existingLink ? replaceNoteId : undefined}
            onChange={handleDatabaseChange}
          />
          {databases.length === 0 && (
            <span className="hint">Add a database connection first.</span>
          )}
          {existingLink && (
            <span
              id={replaceNoteId}
              className="hint safety-hint is-warning server-link-replace-note"
              role="note"
            >
              {existingLink.state === "missing"
                ? "This database connection has a link to a deleted SSH connection. Saving replaces it."
                : existingLink.state === "stale"
                  ? `Already linked to ${existingSshLabel} (address changed). Saving replaces this link.`
                  : `Already linked to ${existingSshLabel}. Saving replaces this link.`}
            </span>
          )}
        </div>

        <div className="field">
          <label htmlFor={sshSelectId}>SSH connection</label>
          <Select
            id={sshSelectId}
            value={selectedSshId}
            options={sshOptions}
            disabled={saving || ssh.length === 0}
            onChange={(value) => {
              reloadSeq.current++;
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
              reloadSeq.current++;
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
