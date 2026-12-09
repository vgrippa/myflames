// The one group editor sheet, reused by every entry point (the connection
// picker, the status bar of a Group connection, the Connections place):
// create a group, rename one, add and remove members, or delete the group
// (its saved connections stay). Edits go through
// /api/profiles/groups/save and /api/profiles/groups/delete and apply at once.
import { useEffect, useState } from "react";
import {
  deleteConnectionGroup,
  saveConnectionGroup,
  type GroupSaveResult,
  type Profile,
} from "./api";
import { connectionTarget, SafetyTags } from "./Connections";
import { cleanIdentity, CLUSTER_LABEL, memberCluster, type ClusterSuggestion } from "./connectionsIdentity";
import { ActionStatus, Checkbox, ConfirmSheet, errorText, useAction } from "./kit";
import { sshConnections, type SshConnection } from "./filesApi";
import { targetLabel } from "./SshConnections";
import { refreshSavedConnections } from "./savedConnections";
import "./group-connections.css";

export function GroupEditorSheet({
  group,
  initialName,
  initialMembers,
  initialSshMembers,
  initialSuggestion,
  startDeleting = false,
  profiles,
  onSaved,
  onDeleted,
  onClose,
}: {
  /** The group's current name, or null to create a group. */
  group: string | null;
  /** Create mode: the suggested name pre-filled when the sheet opens. */
  initialName?: string;
  /** Create mode: the saved connections ticked when the sheet opens. */
  initialMembers?: string[];
  /** Create mode: the SSH connections ticked when the sheet opens. */
  initialSshMembers?: string[];
  /** Create mode: cluster suggestion evidence explaining why members were pre-selected. */
  initialSuggestion?: ClusterSuggestion;
  /** Open on the delete confirmation (Delete topology… elsewhere). */
  startDeleting?: boolean;
  /** Every saved connection (the checklist, with type and address). */
  profiles: Profile[];
  /** After a save: the backend's answer and the name the group had ("" for a create). */
  onSaved?: (result: GroupSaveResult, previousName: string) => void | Promise<unknown>;
  /** After a delete: the group's name. Its saved connections stay. */
  onDeleted?: (name: string) => void | Promise<unknown>;
  onClose: () => void;
}) {
  const creating = group === null;
  const [name, setName] = useState(group ?? initialName ?? "");
  const [members, setMembers] = useState<Set<string>>(() =>
    new Set(group === null
      ? (initialMembers || []).filter((id) => profiles.some((p) => p.id === id))
      : profiles.filter((p) => (p.group || "").trim() === group).map((p) => p.id)),
  );
  const [confirmDelete, setConfirmDelete] = useState(!!startDeleting && group !== null);
  // SSH connections are their own list (saved metadata only: the list reads
  // the saved records, never an SSH server). Until it is read, or when the
  // read fails, ssh_ids is not sent and SSH membership stays as it is.
  const [sshList, setSshList] = useState<SshConnection[] | null>(null);
  const [sshError, setSshError] = useState("");
  const [sshReadAttempt, setSshReadAttempt] = useState(0);
  const [sshMembers, setSshMembers] = useState<Set<string>>(new Set());
  useEffect(() => {
    const controller = new AbortController();
    setSshError("");
    sshConnections(controller.signal).then(
      (answer) => {
        if (controller.signal.aborted) return;
        const list = Array.isArray(answer.connections) ? answer.connections : [];
        setSshList(list);
        setSshMembers(new Set(group === null
          ? (initialSshMembers || []).filter((id) => list.some((c) => c.id === id))
          : list.filter((c) => (c.group || "").trim() === group).map((c) => c.id)));
      },
      (e) => { if (!controller.signal.aborted) setSshError(errorText(e)); },
    );
    return () => controller.abort();
  }, [sshReadAttempt]);
  const action = useAction(`group-editor:${group || "new"}`);
  const remove = useAction(`group-editor-delete:${group || "new"}`);

  const trimmed = name.replace(/[\u0000-\u001f\u007f]/g, "").trim().slice(0, 80);
  const ticked = profiles.filter((p) => members.has(p.id));
  // Create mode refuses a name another group already has, after the same
  // trim the save applies; the server refuses it too.
  const existingGroups = new Set(profiles.map((p) => (p.group || "").trim()).filter(Boolean));
  const duplicate = creating && trimmed && existingGroups.has(trimmed) ? trimmed : "";
  const sshTicked = (sshList || []).filter((c) => sshMembers.has(c.id));
  const needsSshList = creating && (initialSshMembers || []).length > 0;
  const saveDisabled = !trimmed || ticked.length === 0 || ticked.length > 16 || !!duplicate || sshTicked.length > 16
    // Without the SSH list read, ssh_ids is not sent and SSH membership stays; a create that
    // starts with SSH members keeps Save disabled until the list loads so they are not dropped.
    || (sshList === null && needsSshList);

  function toggle(id: string, checked: boolean) {
    setMembers((prev) => {
      const next = new Set(prev);
      if (checked) next.add(id);
      else next.delete(id);
      return next;
    });
  }

  function toggleSsh(id: string, checked: boolean) {
    setSshMembers((prev) => {
      const next = new Set(prev);
      if (checked) next.add(id);
      else next.delete(id);
      return next;
    });
  }

  function save() {
    if (saveDisabled) return;
    void action
      .run(
        async (signal) => {
          const result = await saveConnectionGroup(trimmed, ticked.map((p) => p.id), group || undefined, signal,
            sshList ? sshTicked.map((c) => c.id) : undefined);
          await refreshSavedConnections().catch(() => {});
          await onSaved?.(result, group || "");
          return result;
        },
        {
          pending: creating ? `Creating topology ${trimmed}…` : `Saving topology ${trimmed}…`,
          done: (result) =>
            creating
              ? `Topology ${result.name} created.`
              : result.name === group
                ? `Topology ${result.name} saved.`
                : `Topology renamed to ${result.name}.`,
        },
      )
      .then((res) => {
        if (res.ok) onClose();
      });
  }

  function drop() {
    if (group === null) return;
    void remove
      .run(
        async () => {
          const result = await deleteConnectionGroup(group);
          await refreshSavedConnections().catch(() => {});
          await onDeleted?.(group);
          return result;
        },
        {
          pending: `Deleting topology ${group}…`,
          done: () => `Topology ${group} deleted. Its saved connections stay.`,
        },
      )
      .then((res) => {
        if (res.ok) onClose();
      });
  }

  if (confirmDelete && group !== null) {
    return (
      <ConfirmSheet
        key="delete"
        className="group-editor-sheet"
        title={`Delete topology ${group}?`}
        description={`Only the topology is removed. Its saved connections stay, with their saved passwords; myflames just stops reading them together.`}
        confirmTone="danger"
        confirmLabel="Delete topology"
        busy={remove.pending}
        busyLabel="Deleting…"
        onCancel={() => (startDeleting ? onClose() : setConfirmDelete(false))}
        onConfirm={drop}
      >
        <ActionStatus state={remove} />
      </ConfirmSheet>
    );
  }

  return (
    <ConfirmSheet
      key="edit"
      className="group-editor-sheet"
      title={creating ? "New topology" : `Edit topology ${group}`}
      description="A topology opens as one connection from the connection picker. Connections in the same topology may be read together to draw a cluster or replication environment."
      confirmTone="primary"
      confirmLabel={creating ? "Create topology" : "Save topology"}
      busy={action.pending}
      busyLabel={creating ? "Creating…" : "Saving…"}
      confirmDisabled={saveDisabled}
      onCancel={onClose}
      onConfirm={save}
    >
      {creating && initialSuggestion && (
        <p className="sheet-lead" data-testid="group-editor-evidence">
          Pre-selected from saved reads: {initialSuggestion.profile_ids.length} connections reported the same{" "}
          {initialSuggestion.label} identifier (<code><bdi>{initialSuggestion.field}</bdi></code>:{" "}
          <code><bdi>{initialSuggestion.value}</bdi></code>). Review each server's own claim below before creating the topology.
        </p>
      )}
      <label className="field group-editor-name">
        Topology name
        <input
          type="text"
          maxLength={80}
          value={name}
          disabled={action.pending}
          aria-label="Topology name"
          aria-invalid={duplicate ? true : undefined}
          onChange={(e) => setName(e.target.value)}
        />
      </label>
      <h4 className="group-editor-heading">Database connections</h4>
      <ul className="group-editor-list" aria-label="Database connections in this topology">
        {profiles.map((p) => {
          const other = (p.group || "").trim();
          const claim = creating && initialSuggestion ? memberCluster(cleanIdentity(p.topology_identity)) : null;
          const matchesSuggestion = Boolean(
            claim && initialSuggestion && claim.field === initialSuggestion.field && claim.value === initialSuggestion.value,
          );
          return (
            <li key={p.id} className="group-editor-item" data-profile-id={p.id}>
              <Checkbox
                checked={members.has(p.id)}
                busy={action.pending}
                onChange={(checked) => toggle(p.id, checked)}
              >
                <span className="group-editor-item-name">{p.name || connectionTarget(p)}</span>
              </Checkbox>
              <SafetyTags type={p.type === "development" ? "development" : "production"} readOnly={p.read_only === true} />
              <code className="group-editor-addr">{connectionTarget(p)}</code>
              {other && other !== group && (
                <span className="group-editor-move">Moves it from topology {other}</span>
              )}
              {matchesSuggestion && claim && (
                <div
                  className="connection-group-evidence group-editor-claim"
                  data-testid="group-editor-claim"
                  style={{ flexBasis: "100%" }}
                >
                  Reported {CLUSTER_LABEL[claim.kind]} (<code><bdi>{claim.field}</bdi></code>:{" "}
                  <code><bdi>{claim.value}</bdi></code>), cluster name:{" "}
                  {claim.name ? <bdi>{claim.name}</bdi> : "none"}
                </div>
              )}
            </li>
          );
        })}
      </ul>
      <h4 className="group-editor-heading">SSH connections</h4>
      {sshList === null && !sshError && <p className="hint" role="status">Reading the saved SSH connections…</p>}
      {sshError && (
        <p className={needsSshList ? "error" : "hint"} role={needsSshList ? "alert" : "note"}>
          {needsSshList
            ? `The saved SSH connections could not be read (${sshError}). Retry to include the chosen SSH connection${(initialSshMembers || []).length === 1 ? "" : "s"}.`
            : creating
              ? `The saved SSH connections could not be read (${sshError}).`
              : `The saved SSH connections could not be read (${sshError}). Their membership stays as it is.`}{" "}
          <button
            type="button"
            className="text-button"
            disabled={action.pending}
            onClick={() => setSshReadAttempt((n) => n + 1)}
          >
            Retry
          </button>
        </p>
      )}
      {sshList && sshList.length === 0 && <p className="hint">No SSH connections are saved. Add one in Connections or File transfer.</p>}
      {sshList && sshList.length > 0 && (
        <ul className="group-editor-list" aria-label="SSH connections in this topology">
          {sshList.map((c) => {
            const other = (c.group || "").trim();
            return (
              <li key={c.id} className="group-editor-ssh-item" data-ssh-id={c.id}>
                <Checkbox
                  checked={sshMembers.has(c.id)}
                  busy={action.pending}
                  onChange={(checked) => toggleSsh(c.id, checked)}
                >
                  <span className="group-editor-item-name">{c.name || targetLabel(c)}</span>
                </Checkbox>
                <code className="group-editor-addr">{targetLabel(c)}</code>
                {other && other !== group && (
                  <span className="group-editor-move">Moves it from topology {other}</span>
                )}
              </li>
            );
          })}
        </ul>
      )}
      {sshTicked.length > 16 && (
        <p className="hint" role="alert">A topology can contain at most 16 SSH connections. Uncheck {sshTicked.length - 16} to save.</p>
      )}
      {duplicate && (
        <p className="hint" role="alert">A topology named {duplicate} already exists. Choose another name, or edit {duplicate}.</p>
      )}
      {ticked.length === 0 && (
        <p className="hint" role="note">A topology needs at least one database connection.</p>
      )}
      {ticked.length > 16 && (
        <p className="hint" role="alert">A topology can contain at most 16 saved connections. Uncheck {ticked.length - 16} to save.</p>
      )}
      {!creating && (
        <div className="group-editor-footer">
          <button
            type="button"
            className="text-button danger group-editor-delete"
            disabled={action.pending}
            onClick={() => setConfirmDelete(true)}
          >
            Delete topology…
          </button>
        </div>
      )}
      <ActionStatus state={action} />
    </ConfirmSheet>
  );
}
