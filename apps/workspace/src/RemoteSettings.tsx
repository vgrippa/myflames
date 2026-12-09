// Remote management body for the saved connection form (loaded on demand when
// <details data-section="remote"> opens on a saved connection).
import { useEffect, useId, useRef, useState } from "react";
import { useConnectionsRemote } from "./Connections";
import { applyRemoteRevision } from "./connectionsModel";
import { ActionButton, Select, StatusPill, type Tone } from "./kit";
import { SSH_STALE_TEXT } from "./connectionsIdentity";
import { sshConnections as listSshConnections, type SshConnection } from "./filesApi";
import {
  decidingProofDetail,
  isRevisionConflict,
  remoteAccessDelete,
  remoteAccessGet,
  remoteAccessSave,
  remoteCheck,
  remoteStateReason,
  remoteUnitProblem,
  sudoDetailSentence,
  suggestionReasonText,
  type RemoteAccess,
  type RemoteAccessSuggestion,
  type RemoteServiceReport,
  type RemoteServiceUnit,
} from "./remoteApi";

function remoteCheckProofTone(status: RemoteServiceReport["proof"]["status"]): { tone: Tone; label: string } {
  if (status === "proved") return { tone: "ok", label: "Same server: Proved" };
  if (status === "warning") return { tone: "watch", label: "Same server: Warning" };
  if (status === "failed") return { tone: "problem", label: "Same server: Failed" };
  return { tone: "unknown", label: "Same server: Unknown" };
}

function remoteCheckSudoSummary(report: RemoteServiceReport): { tone: Tone; label: string; text: string } {
  const status = report.sudo?.status || "unknown";
  const text = sudoDetailSentence(report);
  if (status === "ok") {
    return { tone: "ok", label: "Sudo ready", text };
  }
  if (status === "denied") {
    return { tone: "watch", label: "Sudo denied", text };
  }
  if (status === "missing") {
    return { tone: "watch", label: "sudo missing", text };
  }
  return { tone: "unknown", label: "Sudo unknown", text };
}

function formatSshConnectionOption(c: SshConnection): string {
  const host = (c.host || "").trim();
  const user = (c.user || "").trim();
  const port = c.port && c.port !== 22 ? `:${c.port}` : "";
  const target = host ? `${user ? `${user}@` : ""}${host}${port}` : "";
  if (target && !c.name.includes(host)) return `${c.name} (${target})`;
  return c.name || target || c.id;
}

/** Update stored RemoteAccess revision from a Check/Service report when recording
 * last_proved bumped remote_access.revision on the backend. */
export function applyReportRevision(
  access: RemoteAccess | null,
  report: Pick<RemoteServiceReport, "profile_id" | "revision"> | null | undefined,
  profileId?: string,
): RemoteAccess | null {
  if (!access) return access;
  const next = applyRemoteRevision(access.revision, report, profileId || access.profile_id);
  if (next === null || next === access.revision) return access;
  return { ...access, revision: next };
}

/** Remote management body: link a saved database connection to an SSH login and
 * an optional systemd service unit, check same-server proof and sudo readiness,
 * and save or remove the link with revision checking. */
export function RemoteSettingsBody({
  profileId,
  formKey,
  saveRev,
  open,
  onOpenFiles,
  onSummary,
}: {
  profileId: string;
  formKey: number;
  saveRev: number;
  open: boolean;
  onOpenFiles?: () => void;
  onSummary: (suffix: string) => void;
}) {
  const remoteCtx = useConnectionsRemote();
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [access, setAccess] = useState<RemoteAccess | null>(null);
  const [suggestions, setSuggestions] = useState<RemoteAccessSuggestion[]>([]);
  const [sshList, setSshList] = useState<SshConnection[]>([]);
  const [sshId, setSshId] = useState("");
  const [unit, setUnit] = useState("");
  const [checkUnits, setCheckUnits] = useState<RemoteServiceUnit[]>([]);
  const [checkReport, setCheckReport] = useState<RemoteServiceReport | null>(null);
  const [checking, setChecking] = useState(false);
  const [savingLink, setSavingLink] = useState(false);
  const [removingLink, setRemovingLink] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const loadedKey = useRef("");
  const loadSeq = useRef(0);
  const actionSeq = useRef(0);
  const loadAbort = useRef<AbortController | null>(null);
  const onSummaryRef = useRef(onSummary);
  onSummaryRef.current = onSummary;
  const unitListId = useId();
  const unitProblemId = useId();

  useEffect(() => () => {
    loadAbort.current?.abort();
    loadSeq.current++;
    actionSeq.current++;
  }, []);

  async function loadRemote(targetProfileId: string, options?: { keepNotice?: boolean }) {
    loadAbort.current?.abort();
    const controller = new AbortController();
    loadAbort.current = controller;
    const seq = ++loadSeq.current;
    setLoading(true);
    setLoadError("");
    setCheckReport(null);
    setCheckUnits([]);
    if (!options?.keepNotice) setNotice("");
    try {
      const [accessRes, sshRes] = await Promise.all([
        remoteAccessGet(targetProfileId, controller.signal),
        listSshConnections(controller.signal).catch(() => ({ connections: [] as SshConnection[], known_hosts_file: "" })),
      ]);
      if (loadSeq.current !== seq || controller.signal.aborted) return;
      const list = sshRes.connections || [];
      setSshList(list);
      setAccess(accessRes.access);
      setSuggestions(accessRes.suggestions || []);
      setCheckReport(null);
      setCheckUnits([]);
      if (accessRes.access) {
        // A link that is not valid never starts with its SSH connection chosen:
        // one click must not bind it to a changed host or endpoint.
        setSshId(accessRes.access.valid ? accessRes.access.ssh_connection_id || "" : "");
        setUnit(accessRes.access.unit || "");
        remoteCtx?.setRevision(targetProfileId, accessRes.access.revision);
      } else {
        const first = (accessRes.suggestions || [])[0];
        setSshId(first ? first.ssh_connection_id : "");
        setUnit("");
        remoteCtx?.clearRevision(targetProfileId);
      }
      loadedKey.current = `${targetProfileId}:${formKey}:${saveRev}`;
    } catch (err) {
      if (loadSeq.current !== seq || controller.signal.aborted) return;
      setLoadError((err as Error).message || "Could not load remote management settings.");
    } finally {
      if (loadSeq.current === seq) setLoading(false);
    }
  }

  // Clear stale check results when the saved connection's endpoint is saved,
  // even while the Remote management section is collapsed.
  useEffect(() => {
    setCheckReport(null);
    setCheckUnits([]);
  }, [saveRev]);

  useEffect(() => {
    if (!open || !profileId) return;
    const key = `${profileId}:${formKey}:${saveRev}`;
    if (loadedKey.current === key) return;
    void loadRemote(profileId);
    return () => {
      loadAbort.current?.abort();
    };
  }, [open, profileId, formKey, saveRev]);

  const summarySuffix = access?.ssh_name
    ? ` · ${access.ssh_name}${!access.valid ? " (needs review)" : ""}`
    : access && !access.valid
      ? " · needs review"
      : "";

  useEffect(() => {
    onSummaryRef.current(summarySuffix);
  }, [summarySuffix]);

  const sharedRevision = profileId ? remoteCtx?.revisions[profileId] : undefined;
  useEffect(() => {
    if (typeof sharedRevision !== "number") return;
    setAccess((prev) => applyReportRevision(prev, { profile_id: profileId, revision: sharedRevision }, profileId));
  }, [profileId, sharedRevision]);

  const trimmedUnit = unit.trim();
  const unitProblem = remoteUnitProblem(unit);

  async function runCheck() {
    if (!profileId || checking || savingLink || removingLink) return;
    const seq = ++actionSeq.current;
    const loadAtStart = loadSeq.current;
    setChecking(true);
    setError("");
    setNotice("");
    try {
      const report = await remoteCheck(profileId);
      if (actionSeq.current !== seq || loadSeq.current !== loadAtStart) return;
      setCheckReport(report);
      setCheckUnits(report.units || []);
      setAccess((prev) => applyReportRevision(prev, report, profileId));
      if (
        typeof report.revision === "number" &&
        Number.isInteger(report.revision) &&
        (!report.profile_id || report.profile_id === profileId)
      ) {
        remoteCtx?.recordRevision(profileId, report.revision);
      }
    } catch (err) {
      if (actionSeq.current !== seq || loadSeq.current !== loadAtStart) return;
      setError((err as Error).message || "Could not check the remote service.");
    } finally {
      if (actionSeq.current === seq) setChecking(false);
    }
  }

  async function saveLink() {
    if (!profileId || !sshId || unitProblem || savingLink || checking || removingLink) return;
    const seq = ++actionSeq.current;
    setSavingLink(true);
    setError("");
    setNotice("");
    try {
      const res = await remoteAccessSave({
        profile_id: profileId,
        ssh_connection_id: sshId,
        unit: trimmedUnit || null,
        expect_revision: access ? access.revision : null,
      });
      if (actionSeq.current !== seq) return;
      setAccess(res.access);
      setSshId(res.access.ssh_connection_id || "");
      setUnit(res.access.unit || "");
      remoteCtx?.setRevision(profileId, res.access.revision);
      setCheckReport(null);
      setCheckUnits([]);
      setNotice("Remote management link saved.");
    } catch (err) {
      if (actionSeq.current !== seq) return;
      if (isRevisionConflict(err)) {
        setError("The link changed elsewhere. Reloaded the latest settings.");
        void loadRemote(profileId, { keepNotice: false });
      } else {
        setError((err as Error).message || "Could not save the remote management link.");
      }
    } finally {
      if (actionSeq.current === seq) setSavingLink(false);
    }
  }

  async function removeLink() {
    if (!profileId || !access || removingLink || savingLink || checking) return;
    const seq = ++actionSeq.current;
    setRemovingLink(true);
    setError("");
    setNotice("");
    try {
      await remoteAccessDelete({
        profile_id: profileId,
        expect_revision: access.revision,
      });
      if (actionSeq.current !== seq) return;
      setAccess(null);
      setSshId("");
      setUnit("");
      remoteCtx?.clearRevision(profileId);
      setCheckReport(null);
      setCheckUnits([]);
      setNotice("Remote management link removed.");
    } catch (err) {
      if (actionSeq.current !== seq) return;
      if (isRevisionConflict(err)) {
        setError("The link changed elsewhere. Reloaded the latest settings.");
        void loadRemote(profileId, { keepNotice: false });
      } else {
        setError((err as Error).message || "Could not remove the remote management link.");
      }
    } finally {
      if (actionSeq.current === seq) setRemovingLink(false);
    }
  }

  // Build SSH select options: None + saved SSH connections + any referenced id not in the list.
  const sshOptions: [string, string][] = [["", "None"]];
  const seenSshIds = new Set<string>([""]);
  for (const c of sshList) {
    if (seenSshIds.has(c.id)) continue;
    seenSshIds.add(c.id);
    sshOptions.push([c.id, formatSshConnectionOption(c)]);
  }
  for (const s of suggestions) {
    if (seenSshIds.has(s.ssh_connection_id)) continue;
    seenSshIds.add(s.ssh_connection_id);
    sshOptions.push([s.ssh_connection_id, s.name]);
  }
  if (access?.ssh_connection_id && !seenSshIds.has(access.ssh_connection_id)) {
    seenSshIds.add(access.ssh_connection_id);
    sshOptions.push([access.ssh_connection_id, access.ssh_name || access.ssh_connection_id]);
  }

  const activeSuggestion = !access && sshId
    ? suggestions.find((s) => s.ssh_connection_id === sshId) || null
    : null;
  const linkDirty = !!access && !!sshId && (
    !access.valid ||
    (access.ssh_connection_id || "") !== sshId ||
    (access.unit || "") !== trimmedUnit
  );

  return (
    <div className="remote-settings-body">
      {loading && <p className="hint" role="status">Loading remote management settings…</p>}
      {loadError && (
        <div className="remote-load-error" role="alert">
          <span className="form-error">{loadError}</span>{" "}
          <button type="button" className="text-button" onClick={() => void loadRemote(profileId)}>
            Try again
          </button>
        </div>
      )}
      {!loading && !loadError && (
        <>
          {access && !access.valid && (
            <p className="hint safety-hint is-warning" role="note">
              {access.stale_reason === "ssh_target_changed"
                ? SSH_STALE_TEXT
                : "The saved database endpoint changed. Save the SSH link again."}
            </p>
          )}
          {access && !access.ssh_connection_id && (
            <p className="hint safety-hint is-warning" role="note">
              The previously linked SSH connection was removed. Choose an SSH connection and save the link.
            </p>
          )}
          <div className="connection-fields">
            <label className="field">
              SSH connection
              <Select
                label="SSH connection"
                value={sshId}
                options={sshOptions}
                onChange={(v) => {
                  setSshId(v);
                  setNotice("");
                  setError("");
                }}
              />
              {activeSuggestion && (
                <span className="hint" data-remote-suggestion={activeSuggestion.reason}>
                  Suggested: {suggestionReasonText(activeSuggestion.reason)}. Not saved until you click Save link.
                </span>
              )}
            </label>
            <label className="field">
              Service unit
              <input
                list={unitListId}
                value={unit}
                spellCheck={false}
                autoCapitalize="off"
                autoCorrect="off"
                placeholder="Auto-detect (e.g. mysqld.service)"
                aria-invalid={unitProblem ? true : undefined}
                aria-describedby={unitProblem ? unitProblemId : undefined}
                onChange={(e) => {
                  setUnit(e.target.value);
                  setNotice("");
                  setError("");
                }}
              />
              <datalist id={unitListId}>
                {checkUnits
                  .filter((u) => u.load_state !== "not-found")
                  .map((u) => (
                    <option key={u.unit} value={u.unit} />
                  ))}
              </datalist>
              {unitProblem && (
                <span className="form-error" id={unitProblemId} role="alert">
                  {unitProblem}
                </span>
              )}
            </label>
          </div>
          <div className="button-row remote-actions">
            <ActionButton
              busy={checking}
              busyLabel="Checking…"
              disabled={!checking && (savingLink || removingLink || !access?.ssh_connection_id)}
              title={!access?.ssh_connection_id ? "Save a link first to check this host." : undefined}
              onClick={() => void runCheck()}
            >
              Check
            </ActionButton>
            <ActionButton
              busy={savingLink}
              busyLabel="Saving link…"
              disabled={!savingLink && (checking || removingLink || !sshId || !!unitProblem)}
              onClick={() => void saveLink()}
            >
              Save link
            </ActionButton>
            {access && (
              <ActionButton
                busy={removingLink}
                busyLabel="Removing…"
                disabled={!removingLink && (checking || savingLink)}
                onClick={() => void removeLink()}
              >
                Remove link
              </ActionButton>
            )}
          </div>
          {linkDirty && (
            <p className="hint">
              Check tests the saved link. Click Save link first to apply changes.
            </p>
          )}
          {error && (
            <p className="form-error remote-feedback" role="alert">
              {error}
            </p>
          )}
          {notice && (
            <p className="hint remote-feedback" role="status">
              {notice}
            </p>
          )}
          {checkReport && (
            <div className="remote-check-result" role="status" data-check-state={checkReport.state}>
              {checkReport.state === "ready" ? (
                <>
                  <p className="remote-check-line">
                    {(() => {
                      const pm = remoteCheckProofTone(checkReport.proof.status);
                      const unitLabel = checkReport.service?.unit || checkReport.unit;
                      const proofText = decidingProofDetail(checkReport.proof);
                      return (
                        <>
                          <StatusPill tone={pm.tone} label={pm.label} />
                          <span>
                            {unitLabel ? `${unitLabel}: ` : ""}
                            {proofText}
                          </span>
                        </>
                      );
                    })()}
                  </p>
                  <p className="remote-check-line">
                    {(() => {
                      const sm = remoteCheckSudoSummary(checkReport);
                      return (
                        <>
                          <StatusPill tone={sm.tone} label={sm.label} />
                          <span>{sm.text}</span>
                        </>
                      );
                    })()}
                  </p>
                </>
              ) : checkReport.state === "ssh_error" ? (
                <p className="remote-check-line">
                  <StatusPill tone="problem" label="SSH error" />
                  <span>{remoteStateReason(checkReport)}</span>
                </p>
              ) : checkReport.state === "not_systemd" ? (
                <p className="remote-check-line">
                  <StatusPill tone="unknown" label="Not systemd" />
                  <span>{remoteStateReason(checkReport)}</span>
                </p>
              ) : checkReport.state === "invalid_link" ? (
                <p className="remote-check-line">
                  <StatusPill tone="watch" label="Link needs review" />
                  <span>{remoteStateReason(checkReport)}</span>
                </p>
              ) : (
                <p className="remote-check-line">
                  <StatusPill tone="unknown" label="Not linked" />
                  <span>{remoteStateReason(checkReport)}</span>
                </p>
              )}
            </div>
          )}
          <p className="hint remote-files-link">
            Need to add or trust an SSH connection?{" "}
            <button
              type="button"
              className="text-button"
              data-action="open-file-transfer"
              onClick={() => onOpenFiles?.()}
            >
              Open File transfer
            </button>
          </p>
        </>
      )}
    </div>
  );
}
