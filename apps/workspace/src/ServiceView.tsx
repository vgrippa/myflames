// Server > Setup > Service (Remote management phase 1, read-only).
// Reads /api/remote/service once when opened on screen per connection and on
// Refresh (never polled, never in Refresh all). Shows systemd unit state,
// facts, same-server proof (with checks on demand), sudo readiness with a
// copyable sudoers line when unavailable, and guided empty/error states.
import type { ReactNode } from "react";
import type { Connection } from "./api";
import { useConnectionReads, type Bound } from "./binding";
import { Commands } from "./Commands";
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
import {
  decidingProofDetail,
  proofCheckLabel,
  remoteService,
  remoteStateReason,
  sudoDetailSentence,
  type RemoteProofCheck,
  type RemoteProofStatus,
  type RemoteServiceDetails,
  type RemoteServiceReport,
  type RemoteSudoStatus,
} from "./remoteApi";
import { useOpenRead } from "./viewOnScreen";
import "./service.css";

export { decidingProofDetail, proofCheckLabel, sudoDetailSentence };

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
  const report = bound?.report ?? null;
  const other = bound && bound.key !== reads.key ? bound.label : null;

  async function load() {
    await reads.run(
      "service",
      "Reading service status…",
      (c, signal) => remoteService(c, signal),
      onReport,
    );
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
    ];

    const showSudoWarning = r.sudo && r.sudo.status !== "ok";
    const noUnitNote = r.reason
      || r.notes.find((n) => /service unit/i.test(n))
      || "No single service unit could be selected. Save the service unit in Remote management.";

    return (
      <div className="service-ready" data-service-state={r.state}>
        <div className="service-head">
          <div className="service-head-main">
            <h3 className="service-unit">{unitName}</h3>
            <StatusPill tone={stateMark.tone} label={stateMark.label} />
          </div>
          {r.notes && r.notes.length > 0 && <NotesButton notes={r.notes} />}
        </div>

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
            Runs only when this view opens or when you click Refresh. Phase 1 is read-only.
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
    </ViewLayout>
  );
}
