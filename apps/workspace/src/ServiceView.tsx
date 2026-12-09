// Server > Setup > Service (Remote management phases 1-2).
// Reads /api/remote/service once when opened on screen per connection and on
// Refresh (never polled, never in Refresh all). Shows systemd unit state,
// facts, same-server proof (with checks on demand), per-verb sudo readiness
// with copyable sudoers lines, and the Service actions group (Restart, Stop,
// Start) backed by the shared lazy RemoteActionSheet.
import { useEffect, useRef, useState, type ReactNode } from "react";
import { revokeReview, type Connection } from "./api";
import { useConnectionReads, type Bound } from "./binding";
import { Commands } from "./Commands";
import { useWritePolicy } from "./Connections";
import {
  Disclosure,
  EmptyState,
  Fields,
  NotesButton,
  StatusPill,
  ViewLayout,
  ViewStatus,
  type Tone,
} from "./kit";
import { lazyComponent } from "./lazy";
import {
  decidingProofDetail,
  proofCheckLabel,
  remoteActionAcknowledge,
  remoteActionErrorInfo,
  remoteActionPlan,
  remoteService,
  remoteStateReason,
  sudoDetailSentence,
  type RemoteActionPlan,
  type RemoteActionResult,
  type RemoteProofCheck,
  type RemoteProofStatus,
  type RemoteServiceAction,
  type RemoteServiceDetails,
  type RemoteServiceReport,
  type RemoteSudoStatus,
} from "./remoteApi";
import { useOpenRead } from "./viewOnScreen";
import "./service.css";

// Loaded lazily: CatalogActions imports WhyDisabled, and the Server place
// keeps WhyDisabled out of its static imports so a failed chunk never
// blocks Workload or Setup (why-disabled-chunk.mjs).
const ActionGroup = lazyComponent(() => import("./CatalogActions").then((m) => m.ActionGroup));

const RemoteActionSheet = lazyComponent(() =>
  import("./RemoteActionSheet").then((m) => m.RemoteActionSheet),
);

export { decidingProofDetail, proofCheckLabel, sudoDetailSentence };

/** Client-side block precedence for Service actions (stale report, Read-only, write policy). */
export function serviceActionsBlockedReason({
  other,
  readOnly,
  policyBlocked,
}: {
  other: string | null;
  readOnly: boolean;
  policyBlocked?: string;
}): string {
  if (other) {
    return `This report was read on ${other}. Refresh before running service actions.`;
  }
  if (readOnly) {
    return "This database connection is Read-only. Turn off Read-only in its settings.";
  }
  if (policyBlocked) {
    return policyBlocked;
  }
  return "";
}

function capitalize(text: string): string {
  return text ? text.charAt(0).toUpperCase() + text.slice(1) : "";
}

/** Shared status mark for a systemd service state when SQL answered. */
export function serviceStateMark(service: RemoteServiceDetails | null): { tone: Tone; label: string } {
  if (!service) return { tone: "unknown", label: "Not detected" };
  const active = (service.active_state || "").toLowerCase();
  const sub = (service.sub_state || "").toLowerCase();
  if (active === "active") {
    if (!sub || sub === "running") {
      return { tone: "ok", label: sub ? `Active (${sub})` : "Active" };
    }
    return { tone: "watch", label: `Active (${sub})` };
  }
  if (active === "activating" || active === "reloading" || active === "deactivating") {
    const base = capitalize(active);
    return { tone: "watch", label: sub && sub !== active ? `${base} (${sub})` : base };
  }
  if (active === "failed") {
    return { tone: "problem", label: sub && sub !== "failed" ? `Failed (${sub})` : "Failed" };
  }
  if (active === "inactive") {
    return { tone: "problem", label: sub && sub !== "inactive" ? `Inactive (${sub})` : "Inactive" };
  }
  return { tone: "unknown", label: active ? capitalize(active) : "Unknown" };
}

export function proofMark(status: RemoteProofStatus | undefined): { tone: Tone; label: string } {
  switch (status) {
    case "proved":
      return { tone: "ok", label: "Proved" };
    case "warning":
      return { tone: "watch", label: "Warning" };
    case "failed":
      return { tone: "problem", label: "Failed" };
    default:
      return { tone: "unknown", label: "Unknown" };
  }
}

function proofCheckMark(ok: boolean | null): { tone: Tone; label: string } {
  if (ok === true) return { tone: "ok", label: "Matched" };
  if (ok === false) return { tone: "problem", label: "Mismatch" };
  return { tone: "unknown", label: "Unavailable" };
}

export function sudoMark(status: RemoteSudoStatus | undefined): { tone: Tone; label: string } {
  switch (status) {
    case "ok":
      return { tone: "ok", label: "Sudo ready" };
    case "denied":
      return { tone: "watch", label: "Sudo denied" };
    case "missing":
      return { tone: "watch", label: "sudo missing" };
    default:
      return { tone: "unknown", label: "Sudo unknown" };
  }
}

/** Local time for display, keeping the raw timestamp for hover tooltip. */
/** The status mark kept after the review sheet closes, in the order the sheet's
 * outcome summary uses: a failed verification is checked before any Done label
 * (the command exited 0, but the action failed). */
export function serviceOutcomeMark(result: RemoteActionResult): { tone: Tone; label: string } {
  if (result.status === "unknown") return { tone: "watch", label: "Outcome unknown" };
  if (result.status === "partial") return { tone: "problem", label: "Partial" };
  if (result.status === "refused") return { tone: "unknown", label: "Nothing sent" };
  const states = result.steps.map((s) => s.verification?.state);
  if (result.status !== "done" || states.includes("failed")) return { tone: "problem", label: "Failed" };
  if (states.includes("joining")) return { tone: "watch", label: "Done (still syncing)" };
  if (result.steps.some((s) => s.verification && s.verification.state !== "verified")) {
    return { tone: "watch", label: "Done (not fully verified)" };
  }
  return { tone: "ok", label: "Done" };
}

export function formatStartedAt(raw: string | null | undefined): { text: string; raw: string } | null {
  const trimmed = (raw || "").trim();
  if (!trimmed) return null;
  let ms = NaN;
  if (/^\d+(?:\.\d+)?$/.test(trimmed)) {
    ms = Number(trimmed) * 1000;
  } else {
    ms = Date.parse(trimmed);
  }
  if (Number.isFinite(ms)) {
    return { text: new Date(ms).toLocaleString(), raw: trimmed };
  }
  return { text: trimmed, raw: trimmed };
}

/** Sub-navigation dot tone derived from an already-loaded service report. */
export function serviceNavMarker(report: RemoteServiceReport): { tone: Tone; text: string } {
  if (report.state === "ready") {
    const state = serviceStateMark(report.service);
    const proof = proofMark(report.proof?.status);
    if (state.tone === "problem" || proof.tone === "problem") {
      return { tone: "problem", text: state.tone === "problem" ? state.label : `Same server: ${proof.label}` };
    }
    if (state.tone === "watch" || proof.tone === "watch") {
      return { tone: "watch", text: state.tone === "watch" ? state.label : `Same server: ${proof.label}` };
    }
    if (state.tone === "ok") {
      return { tone: "ok", text: state.label };
    }
    return { tone: "unknown", text: state.label };
  }
  if (report.state === "ssh_error") return { tone: "problem", text: "SSH error" };
  if (report.state === "invalid_link") return { tone: "watch", text: "Link needs review" };
  return { tone: "unknown", text: report.state === "not_systemd" ? "Not systemd" : "Not set up" };
}

function formatSshLabel(report: RemoteServiceReport): string {
  if (!report.ssh) return "Not linked";
  const name = (report.ssh.name || "").trim();
  const target = (report.ssh.target || "").trim();
  if (name && target && name !== target) return `${name} (${target})`;
  return name || target || "Linked";
}

function ProofChecksList({ checks }: { checks: RemoteProofCheck[] }) {
  if (!checks.length) return null;
  return (
    <Disclosure title="Same-server checks" count={checks.length} className="service-checks-disclosure">
      <ul className="service-checks">
        {checks.map((check) => {
          const mark = proofCheckMark(check.ok);
          return (
            <li key={check.id} className="service-check-item" data-check-id={check.id}>
              <span className="service-check-name">{proofCheckLabel(check.id)}</span>
              <StatusPill tone={mark.tone} label={mark.label} />
              <span className="service-check-detail">{check.detail}</span>
            </li>
          );
        })}
      </ul>
    </Disclosure>
  );
}

export function ServiceView({
  connection,
  disabled,
  onBack,
  report: bound,
  onReport,
  onOpenRemoteSetup,
  onOpenFiles,
}: {
  connection: Connection;
  disabled: boolean;
  onBack?: () => void;
  report: Bound<RemoteServiceReport> | null;
  onReport: (report: Bound<RemoteServiceReport>) => void;
  onOpenRemoteSetup?: (profileId?: string | null) => void;
  onOpenFiles?: () => void;
}) {
  const reads = useConnectionReads(connection);
  const policy = useWritePolicy();
  const report = bound?.report ?? null;
  const other = bound && bound.key !== reads.key ? bound.label : null;
  const [planning, setPlanning] = useState("");
  const [activePlan, setActivePlan] = useState<{
    key: string;
    connection: Connection;
    plan: RemoteActionPlan;
  } | null>(null);
  const [planError, setPlanError] = useState<{
    key: string;
    message: string;
    code: string;
    fix: string | null;
    sudoers_line: string | null;
  } | null>(null);
  const [lastOutcome, setLastOutcome] = useState<{
    key: string;
    result: RemoteActionResult;
  } | null>(null);
  const [ackBusy, setAckBusy] = useState(false);
  const [ackNotice, setAckNotice] = useState("");
  const currentKeyRef = useRef(reads.key);
  currentKeyRef.current = reads.key;
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // Close an unconfirmed sheet and clear stale inline errors if the active connection changes.
  // RemoteActionSheet's unmount cleanup revokes any unconsumed token once.
  useEffect(() => {
    setActivePlan((cur) => (cur && cur.key !== reads.key ? null : cur));
    setPlanError((cur) => (cur && cur.key !== reads.key ? null : cur));
    setAckNotice("");
  }, [reads.key]);

  async function load() {
    await reads.run(
      "service",
      "Reading service status…",
      (c, signal) => remoteService(c, signal),
      onReport,
    );
  }

  async function startAction(action: RemoteServiceAction, r: RemoteServiceReport) {
    if (planning || activePlan || reads.loading || other) return;
    const targetProfileId = connection.profile_id || r.profile_id || "";
    if (!targetProfileId) {
      setPlanError({
        key: reads.key,
        message: "Save this database connection before running service actions.",
        code: "unsaved_profile",
        fix: "Save the connection and link an SSH connection in Remote management.",
        sudoers_line: null,
      });
      return;
    }
    const reqKey = reads.key;
    const reqConn = { ...connection };
    setPlanning(action.id);
    setPlanError(null);
    setAckNotice("");
    try {
      const plan = await remoteActionPlan({
        connection: reqConn,
        profile_id: targetProfileId,
        action: action.id,
        options: {},
      });
      if (!mountedRef.current || currentKeyRef.current !== reqKey) {
        revokeReview(plan.review_token);
        return;
      }
      setActivePlan({ key: reqKey, connection: reqConn, plan });
    } catch (err) {
      if (!mountedRef.current || currentKeyRef.current !== reqKey) return;
      const info = remoteActionErrorInfo(err);
      setPlanError({
        key: reqKey,
        message: info.message,
        code: info.code,
        fix: info.fix,
        sudoers_line: info.sudoers_line,
      });
    } finally {
      if (mountedRef.current && currentKeyRef.current === reqKey) {
        setPlanning("");
      }
    }
  }

  async function acknowledgePending(r: RemoteServiceReport) {
    const targetProfileId = connection.profile_id || r.profile_id || "";
    if (!targetProfileId || ackBusy) return;
    const reqKey = reads.key;
    setAckBusy(true);
    setAckNotice("");
    try {
      const ack = await remoteActionAcknowledge({
        connection,
        profile_id: targetProfileId,
      });
      if (!mountedRef.current || currentKeyRef.current !== reqKey) return;
      setPlanError(null);
      setAckNotice(`Recorded unknown outcome for audit ${String(ack.audit_id)}. You can plan an action again.`);
      void load();
    } catch (err) {
      if (!mountedRef.current || currentKeyRef.current !== reqKey) return;
      const info = remoteActionErrorInfo(err);
      setPlanError({
        key: reqKey,
        message: info.message,
        code: info.code,
        fix: info.fix,
        sudoers_line: info.sudoers_line,
      });
    } finally {
      if (mountedRef.current) setAckBusy(false);
    }
  }

  useOpenRead({
    key: reads.key,
    reportKey: bound?.key,
    ready: !disabled,
    busy: !!reads.loading || reads.running(),
    read: () => {
      void load();
    },
  });

  const setupProfileId = connection.profile_id || (!other ? report?.profile_id : null) || null;
  const setupButton = (
    <button
      type="button"
      className="button primary"
      data-action="open-remote-setup"
      disabled={!!other}
      onClick={() => !other && onOpenRemoteSetup?.(setupProfileId)}
    >
      Set up Remote management
    </button>
  );

  const renderReady = (r: RemoteServiceReport) => {
    const unitName = r.service?.unit || r.unit || "No matching service unit detected";
    const stateMark = serviceStateMark(r.service);
    const proof = proofMark(r.proof?.status);
    const proofDetail = decidingProofDetail(r.proof);
    const started = formatStartedAt(r.service?.started_at);
    const mainPid = r.service && typeof r.service.main_pid === "number" && r.service.main_pid > 0
      ? <code className="service-mono">{r.service.main_pid}</code>
      : "None";
    const restarts = r.service && typeof r.service.restarts === "number"
      ? <span className="service-mono">{r.service.restarts.toLocaleString()}</span>
      : "Unknown";
    const unitFile = r.service?.fragment_path
      ? <code className="service-path">{r.service.fragment_path}</code>
      : "Not reported";
    const loadedUnits = r.units.filter((u) => u.load_state !== "not-found");

    const lastProved = r.last_proved?.proved_at
      ? formatStartedAt(r.last_proved.proved_at)
      : null;

    const rows: [ReactNode, ReactNode][] = [
      ["Since", started ? <span className="service-since" title={started.raw}>{started.text}</span> : "Unknown"],
      ["Main PID", mainPid],
      ["Restarts", restarts],
      ["Unit file", unitFile],
      ["SSH", formatSshLabel(r)],
      [
        "Same server",
        <span className="service-proof-cell" data-proof-status={r.proof?.status || "unknown"}>
          <StatusPill tone={proof.tone} label={proof.label} />
          {proofDetail && <span className="service-proof-detail">{proofDetail}</span>}
        </span>,
      ],
      ...(lastProved
        ? [[
            "Last proved",
            <span className="service-since" title={lastProved.raw}>
              {lastProved.text}
              {r.last_proved?.valid ? " (matches host)" : " (needs refresh)"}
            </span>,
          ] as [ReactNode, ReactNode]]
        : []),
    ];

    const showSudoWarning = r.sudo && r.sudo.status !== "ok";
    const noUnitNote = r.reason
      || r.notes.find((n) => /service unit/i.test(n))
      || "No single service unit could be selected. Save the service unit in Remote management.";
    const actionsList = Array.isArray(r.actions) ? r.actions : [];
    const actionBlocked = serviceActionsBlockedReason({
      other,
      readOnly: connection.read_only === true,
      policyBlocked: policy?.blocked,
    });
    const activeError = planError && planError.key === reads.key ? planError : null;
    const shownOutcome = lastOutcome && lastOutcome.key === reads.key ? lastOutcome.result : null;

    return (
      <div className="service-ready" data-service-state={r.state}>
        <div className="service-head">
          <div className="service-head-main">
            <h3 className="service-unit">{unitName}</h3>
            <StatusPill tone={stateMark.tone} label={stateMark.label} />
          </div>
          {r.notes && r.notes.length > 0 && <NotesButton notes={r.notes} />}
        </div>

        {actionsList.length > 0 && (
          <section className="service-section service-actions-section" aria-label="Service actions">
            <ActionGroup
              list={actionsList}
              label="Service actions"
              blocked={actionBlocked}
              planning={planning}
              busy={!!reads.loading || !!planning || !!activePlan}
              onStart={(a) => void startAction(a, r)}
              slot={(a) =>
                a.sudoers_line
                  ? {
                      hasReason: true,
                      content: (
                        <Commands
                          text={a.sudoers_line}
                          label={`sudoers entry for ${a.label.replace(/[….]+$/, "")}`}
                        />
                      ),
                    }
                  : null
              }
            />
            {activeError && (
              <div className="service-action-refusal" role="alert" data-error-code={activeError.code || undefined}>
                <p className="form-error">{activeError.message}</p>
                {activeError.fix && <p className="hint">{activeError.fix}</p>}
                {activeError.sudoers_line && (
                  <Commands text={activeError.sudoers_line} label="sudoers entry for service action" />
                )}
                {activeError.code === "pending_audit" && (
                  <div className="service-section-actions">
                    <button
                      type="button"
                      className="button"
                      disabled={ackBusy}
                      onClick={() => void acknowledgePending(r)}
                    >
                      {ackBusy ? "Acknowledging…" : "Acknowledge unknown outcome"}
                    </button>
                  </div>
                )}
              </div>
            )}
            {ackNotice && (
              <p className="hint service-action-notice" role="status">
                {ackNotice}
              </p>
            )}
            {shownOutcome && !activeError && (
              <div className="service-action-outcome" role="status" data-action-status={shownOutcome.status}>
                <StatusPill
                  tone={serviceOutcomeMark(shownOutcome).tone}
                  label={serviceOutcomeMark(shownOutcome).label}
                />
                <span className="service-action-outcome-text">{shownOutcome.message}</span>
                <button
                  type="button"
                  className="text-button"
                  onClick={() => setLastOutcome(null)}
                >
                  Dismiss
                </button>
              </div>
            )}
          </section>
        )}

        <section className="service-section" aria-label="Service details">
          <Fields label="Service details" rows={rows} />
          {r.proof?.checks && r.proof.checks.length > 0 && (
            <ProofChecksList checks={r.proof.checks} />
          )}
        </section>

        {!r.service && (
          <section className="service-section service-no-unit" aria-label="Detected service units">
            <p className="hint">
              {noUnitNote}
              {loadedUnits.length > 0 && ` Found: ${loadedUnits.map((u) => u.unit).join(", ")}.`}
            </p>
            {onOpenRemoteSetup && (
              <div className="service-section-actions">
                <button
                  type="button"
                  className="button"
                  data-action="open-remote-setup"
                  disabled={!!other}
                  onClick={() => !other && onOpenRemoteSetup(setupProfileId)}
                >
                  Choose unit in Remote management
                </button>
              </div>
            )}
          </section>
        )}

        {showSudoWarning && (
          <section className="service-section service-sudo" aria-label="Sudo access" data-sudo-status={r.sudo.status}>
            <p className="service-sudo-reason" role="note">
              <StatusPill tone={sudoMark(r.sudo.status).tone} label="Service actions unavailable" />
              <span>{sudoDetailSentence(r)}</span>
            </p>
            {r.sudo.sudoers_line && (
              <Commands text={r.sudo.sudoers_line} label="sudoers entry for systemctl" />
            )}
          </section>
        )}
      </div>
    );
  };

  return (
    <ViewLayout
      id="service"
      title="Service"
      className="service-view"
      onBack={onBack}
      info={
        <>
          <p>
            Reads the database host's systemd service over the linked SSH connection, verifies that SSH reaches the
            same server answering SQL, and checks whether passwordless sudo for systemctl is configured.
          </p>
          <p>
            Runs only when this view opens, when you click Refresh, or when you confirm a reviewed service action.
          </p>
        </>
      }
      onRefresh={() => void load()}
      refreshDisabled={disabled}
      loading={!!reads.loading}
      otherConnection={other}
      status={
        <ViewStatus
          loading={reads.loading}
          error={reads.error}
          errorCode={reads.errorCode}
          onStop={reads.loading ? reads.stop : undefined}
          onRetry={reads.error ? () => void load() : undefined}
          doneAt={reads.doneAt}
        />
      }
    >
      {!report && !reads.loading && !reads.error && (
        <EmptyState icon="server" title="Service">
          {disabled
            ? "Read when the Query editor finishes its capture."
            : "Inspect the database host's systemd service and same-server verification."}
        </EmptyState>
      )}
      {report && report.state === "no_link" && (
        <div className="service-state-wrap" data-service-state="no_link">
          <EmptyState icon="server" title="Set up Remote management" action={setupButton}>
            {remoteStateReason(report)}
          </EmptyState>
        </div>
      )}
      {report && report.state === "invalid_link" && (
        <div className="service-state-wrap" data-service-state="invalid_link">
          <EmptyState icon="warning" title="Remote management link needs review" action={setupButton}>
            {remoteStateReason(report)}
          </EmptyState>
        </div>
      )}
      {report && report.state === "ssh_error" && (
        <div className="service-state-wrap" data-service-state="ssh_error">
          <EmptyState
            icon="warning"
            title="Could not reach host over SSH"
            action={
              <button
                type="button"
                className="button primary"
                data-action="open-file-transfer"
                disabled={!!other}
                onClick={() => !other && onOpenFiles?.()}
              >
                Open File transfer
              </button>
            }
          >
            {remoteStateReason(report)}
          </EmptyState>
        </div>
      )}
      {report && report.state === "not_systemd" && (
        <div className="service-state-wrap" data-service-state="not_systemd">
          <EmptyState icon="info" title="Remote management is not available">
            {remoteStateReason(report)}
          </EmptyState>
        </div>
      )}
      {report && report.state === "ready" && renderReady(report)}
      {activePlan && (
        <RemoteActionSheet
          plan={activePlan.plan}
          connection={activePlan.connection}
          blocked={serviceActionsBlockedReason({
            other: activePlan.key !== reads.key ? "another connection" : null,
            readOnly: connection.read_only === true,
            policyBlocked: policy?.blocked,
          })}
          onDone={(result) => {
            if (currentKeyRef.current === activePlan.key) {
              setLastOutcome({ key: activePlan.key, result });
              void load();
            }
          }}
          onAcknowledged={() => {
            if (currentKeyRef.current === activePlan.key) {
              void load();
            }
          }}
          onClose={() => setActivePlan(null)}
        />
      )}
    </ViewLayout>
  );
}
