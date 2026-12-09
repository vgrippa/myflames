// Remote management phase 1 (read-only) API client.
// Every type and request key matches contract revision 2
// (docs/schemas/remote-service-1.0.json, /api/remote/*).
import { api, ApiError, type Connection } from "./api";

export type RemoteSuggestionReason = "same_host" | "tunnel_host";

export type RemoteAccess = {
  profile_id: string;
  ssh_connection_id: string | null;
  ssh_name: string | null;
  unit: string | null;
  revision: number;
  valid: boolean;
  /** Why an invalid link is stale when the SSH connection's host or port was edited; null otherwise. */
  stale_reason?: string | null;
};

export type RemoteAccessSuggestion = {
  ssh_connection_id: string;
  name: string;
  reason: RemoteSuggestionReason;
};

export type RemoteAccessGetResult = {
  access: RemoteAccess | null;
  suggestions: RemoteAccessSuggestion[];
};

export type RemoteHostKeyState = "trusted" | "unknown" | "changed";

export type RemoteServiceSsh = {
  id: string;
  name: string;
  target: string;
  host_key: RemoteHostKeyState;
};

export type RemoteServiceUnit = {
  unit: string;
  load_state: string | null;
  active_state: string | null;
};

export type RemoteServiceDetails = {
  unit: string;
  load_state: string | null;
  active_state: string | null;
  sub_state: string | null;
  main_pid: number | null;
  started_at: string | null;
  restarts: number | null;
  fragment_path: string | null;
  timeout_stop_s: number | null;
  timeout_start_s: number | null;
};

export type RemoteProofStatus = "proved" | "warning" | "failed" | "unknown";
export type RemoteProofCheckId = "pid" | "start_time" | "hostname";

export type RemoteProofCheck = {
  id: RemoteProofCheckId;
  ok: boolean | null;
  detail: string;
};

export type RemoteServiceProof = {
  status: RemoteProofStatus;
  checks: RemoteProofCheck[];
  detail: string;
};

export type RemoteSudoStatus = "ok" | "denied" | "missing" | "unknown";

export type RemoteServiceSudo = {
  status: RemoteSudoStatus;
  detail: string;
  sudoers_line: string | null;
};

export type RemoteServiceState =
  | "no_link"
  | "invalid_link"
  | "ssh_error"
  | "not_systemd"
  | "ready";

export type RemoteServiceReport = {
  schema: "remote-service-1.0";
  profile_id: string | null;
  revision: number | null;
  read_at: string;
  ssh: RemoteServiceSsh | null;
  unit: string | null;
  units: RemoteServiceUnit[];
  service: RemoteServiceDetails | null;
  proof: RemoteServiceProof;
  sudo: RemoteServiceSudo;
  systemd: boolean | null;
  state: RemoteServiceState;
  reason: string | null;
  notes: string[];
};

/** Contract unit pattern: starts with ASCII letter/digit, ends with .service, no escapes. */
export const REMOTE_UNIT_RE = /^[A-Za-z0-9][A-Za-z0-9@._-]{0,199}\.service$/;

export function remoteUnitProblem(value: string): string {
  const trimmed = value.trim();
  if (!trimmed) return "";
  if (!REMOTE_UNIT_RE.test(trimmed)) {
    return "Enter a systemd service unit name ending in .service (letters, digits, @, ., _, -), or leave empty.";
  }
  return "";
}

export function isRevisionConflict(error: unknown): boolean {
  return error instanceof ApiError && (error.status === 409 || error.code === "revision_changed");
}

export function suggestionReasonText(reason: RemoteSuggestionReason): string {
  return reason === "tunnel_host" ? "The SSH tunnel's host" : "Same host as this connection";
}

export function proofCheckLabel(id: RemoteProofCheckId): string {
  switch (id) {
    case "pid":
      return "Process ID";
    case "start_time":
      return "Start time";
    case "hostname":
      return "Hostname";
    default:
      return id;
  }
}

/** Proof line text: names the deciding check(s) using backend details and,
 * for warning, includes proof.detail (the how-to sentence). */
export function decidingProofDetail(proof: RemoteServiceProof | undefined): string {
  if (!proof) return "";
  const direct = (proof.detail || "").trim();
  const checks = proof.checks || [];
  const pid = checks.find((c) => c.id === "pid");

  if (proof.status === "proved") {
    if (direct && pid?.ok === true && pid.detail) {
      return `${direct} ${pid.detail}`;
    }
    if (direct) return direct;
    const matched = checks.filter((c) => (c.id === "pid" || c.id === "start_time") && c.ok === true);
    if (matched.length) return matched.map((c) => `${proofCheckLabel(c.id)}: ${c.detail}`).join(" ");
  }

  if (proof.status === "warning") {
    const mismatched = checks.filter((c) => c.ok === false);
    if (mismatched.length) {
      if (direct) return direct;
      return mismatched
        .map((c) => (c.detail ? `${proofCheckLabel(c.id)}: ${c.detail}` : `${proofCheckLabel(c.id)} did not match.`))
        .join(" ");
    }
    const matched = checks.filter((c) => c.ok === true).map((c) => proofCheckLabel(c.id));
    const unavailable = checks.filter((c) => c.ok === null).map((c) => proofCheckLabel(c.id));
    let summary = "";
    if (matched.length && unavailable.length) {
      summary = `${matched.join(" and ")} matched; ${unavailable.join(", ")} unavailable.`;
    } else if (matched.length) {
      summary = `${matched.join(" and ")} matched.`;
    } else if (unavailable.length) {
      summary = `${unavailable.join(", ")} unavailable.`;
    }
    return [summary, direct].filter(Boolean).join(" ");
  }

  if (proof.status === "failed") {
    if (direct) {
      if (pid?.ok === false && pid.detail && /process ID/i.test(direct)) {
        return `${direct} ${pid.detail}`;
      }
      return direct;
    }
    const failed = checks.find((c) => c.ok === false);
    if (failed) return `${proofCheckLabel(failed.id)}: ${failed.detail}`;
  }

  return direct || checks[0]?.detail || "";
}

/** Sudo detail sentence from backend sudo.detail (with backend-matched fallbacks). */
export function sudoDetailSentence(report: RemoteServiceReport): string {
  const detail = (report.sudo?.detail || "").trim();
  if (detail) return detail;
  switch (report.sudo?.status) {
    case "missing":
      return "sudo is not installed on the SSH host.";
    case "denied":
      return "Cannot run systemctl restart through sudo without a password on this host.";
    case "ok":
      return "Can run systemctl restart through sudo without a password on this host.";
    default:
      return "The sudo permission check did not finish.";
  }
}

/** Report state reason from backend report.reason (with backend-matched fallbacks). */
export function remoteStateReason(report: RemoteServiceReport): string {
  const reason = (report.reason || "").trim();
  if (reason) return reason;
  switch (report.state) {
    case "no_link":
      return "Link an SSH connection in Remote management.";
    case "invalid_link":
      return "The saved database endpoint changed. Save the SSH link again.";
    case "not_systemd":
      return "This SSH host does not run Linux with systemd.";
    case "ssh_error":
      return "Could not connect over SSH.";
    default:
      return "";
  }
}

export function remoteAccessGet(profile_id: string, signal?: AbortSignal): Promise<RemoteAccessGetResult> {
  return api<RemoteAccessGetResult>("remote/access/get", { profile_id }, signal);
}

/** One database connection linked to an SSH connection (a server connection);
 * saved metadata only: nothing is read from either server. */
export type RemoteLink = {
  profile_id: string;
  ssh_connection_id: string;
  unit: string | null;
  state: "linked" | "stale" | "missing";
};

/** The Cluster place's Galera node SSH settings (Node access) of one database
 * connection; ssh_connection_id is null when node access has no SSH link. */
export type GaleraNodeLink = {
  profile_id: string;
  ssh_connection_id: string | null;
  state: "linked" | "stale" | "missing";
};

export type RemoteLinks = { links: RemoteLink[]; galera_nodes?: GaleraNodeLink[] };

export function remoteAccessList(signal?: AbortSignal): Promise<RemoteLinks> {
  return api<RemoteLinks>("remote/access/list", {}, signal);
}

export function remoteAccessSave(
  params: {
    profile_id: string;
    ssh_connection_id: string | null;
    unit: string | null;
    expect_revision: number | null;
  },
  signal?: AbortSignal,
): Promise<{ access: RemoteAccess }> {
  return api<{ access: RemoteAccess }>(
    "remote/access/save",
    {
      profile_id: params.profile_id,
      ssh_connection_id: params.ssh_connection_id,
      unit: params.unit,
      expect_revision: params.expect_revision,
    },
    signal,
  );
}

export function remoteAccessDelete(
  params: { profile_id: string; expect_revision: number },
  signal?: AbortSignal,
): Promise<{ deleted: true }> {
  return api<{ deleted: true }>(
    "remote/access/delete",
    {
      profile_id: params.profile_id,
      expect_revision: params.expect_revision,
    },
    signal,
  );
}

export function remoteService(connection: Connection, signal?: AbortSignal): Promise<RemoteServiceReport> {
  return api<RemoteServiceReport>("remote/service", { connection }, signal);
}

export function remoteCheck(profile_id: string, signal?: AbortSignal): Promise<RemoteServiceReport> {
  return api<RemoteServiceReport>("remote/check", { profile_id }, signal);
}
