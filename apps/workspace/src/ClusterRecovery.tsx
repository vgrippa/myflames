// The Recovery advisor: the Cluster place's panel for recovering a stopped
// Galera or Percona XtraDB cluster. Group connections only: the server reads
// every node's evidence (SQL on running nodes, grastate.dat and gvwstate.dat
// over SFTP on stopped ones) and ranks them; the client sends only ids,
// pasted text, attestations and install facts it typed (galera-recovery-1.0,
// docs/schemas/galera-recovery-1.0.json, myflames/cluster_recovery.py). Host
// commands are shown (default) or run over SSH after a typed review; the mode
// is the galera_host_commands preference, asked once with "Don't ask again"
// and changeable in Settings > Clusters. No request leaves this panel before
// its entry click, and saving node access never opens a connection.
import { Fragment, useEffect, useId, useRef, useState, type ReactNode } from "react";
import { ApiError, type Connection, type Profile } from "./api";
import {
  cancelClusterRecoveryCommand, collectClusterRecovery, readClusterRecoveryCommands, reviewClusterRecoveryCommand,
  runClusterRecoveryCommand, saveClusterRecoveryNodeAccess, sendClusterRecoveryEvidence,
  type ClusterRecoveryReport, type RecoveryCommandRow, type RecoveryEvidenceKind,
  type RecoveryNode, type RecoveryNodeAccess, type RecoveryReview, type RecoveryRunResult,
} from "./clusterApi";
import { Commands } from "./Commands";
import { copyToClipboardResult } from "./clipboard";
import { Icon } from "./components";
import { Checkbox, DialogCloseButton, Disclosure, Fields, Popover, Select, StatusPill, ToolbarButton, closePopovers } from "./kit";
import { currentUiPreferences, setUiPreference, useUiPreferences } from "./uiPreferences";
import { sshConnections as listSshConnections, type SshConnection } from "./filesApi";

/** Older than this the collected evidence is stale ("Collect again before acting"). */
const STALE_AFTER_MS = 5 * 60 * 1000;

const GROUP_SENTENCE =
  "Recovery advice compares every node, so it needs a topology with a saved connection for each node.";
const HEADER_SENTENCE =
  "Full Galera use needs a database connection and an SSH connection for every node.";

/** A modal dialog (showModal on mount): the top layer centers it, Escape is
 * its cancel event, and unmounting closes it. The review sheet and the mode
 * chooser stack above the panel's own modal. */
function useModalDialog() {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const d = ref.current;
    if (d && !d.open) d.showModal();
    return () => { if (d?.open) d.close(); };
  }, []);
  return ref;
}

/** The per-viewer marker for "Don't ask again", a convenience only: the mode
 * itself is the server's galera_host_commands preference (the report's mode
 * field), and the chooser reappears wherever the marker is missing (the
 * desktop renderer's storage is per launch). */
const MODE_CHOSEN_KEY = "myflames.cluster.hostCommandsChosen";
function modeChosen(): boolean {
  if (currentUiPreferences().galera_host_commands === "ssh_after_review") return true;
  try { return localStorage.getItem(MODE_CHOSEN_KEY) === "1"; } catch { return false; }
}
function markModeChosen() {
  try { localStorage.setItem(MODE_CHOSEN_KEY, "1"); } catch { /* no browser storage */ }
}

/** How long ago the evidence was collected, in one short phrase. */
function staleAge(collectedAt: number): string {
  const s = Math.max(0, Math.round((Date.now() - collectedAt) / 1000));
  if (s < 120) return `${s} s`;
  if (s < 7200) return `${Math.round(s / 60)} min`;
  return `${Math.round(s / 3600)} h`;
}

/** One disabled-looking control whose reason opens on click (a small
 * WhyDisabled): it never runs, and the reason is its accessible description. */
function DisabledWithReason({ label, reason }: { label: string; reason: string }) {
  const id = useId();
  const [open, setOpen] = useState(false);
  return (
    <span className="cluster-recovery-disabled">
      <button type="button" aria-disabled="true" aria-expanded={open} aria-controls={id}
        title={reason} onClick={() => setOpen((o) => !o)}>{label}</button>
      <span id={id} className="cluster-recovery-why" hidden={!open}>{reason}</span>
    </span>
  );
}

/** The server's refusal of a run or review while a pending host-command audit
 * or a shutdown-interrupted unknown run claims the node (cluster_recovery.py
 * _pending). It offers the acknowledgement: the outcome_unknown evidence kind. */
const PENDING_AUDIT = /pending host-command audit|unknown outcome because myflames quit/;
const SHUTDOWN_UNKNOWN_AUDIT = /unknown outcome because myflames quit/;

/** The review sheet for one host command: the exact command, target, host-key
 * fingerprint and runs-as from the server, its warnings, and the typed guard
 * (the node name) before Run. The run shows progress and Cancel, then the
 * capped output and the outcome; "unknown: it may have run" is said plainly.
 * A run or review refused over a pending host-command audit offers the
 * stuck-claim acknowledgement for the node. */
function ReviewSheet({ session, node, name, rowId, onDone, onClose }: {
  session: string;
  /** The session's node key (the typed guard expects its display name). */
  node: string;
  /** The node's display name, for the acknowledgement sentence. */
  name: string;
  rowId: string;
  /** The run answered with the refreshed report. */
  onDone: (report: ClusterRecoveryReport) => void;
  onClose: () => void;
}) {
  const [review, setReview] = useState<RecoveryReview | null>(null);
  const [error, setError] = useState("");
  const [typed, setTyped] = useState("");
  const [running, setRunning] = useState(false);
  const [result, setResult] = useState<RecoveryRunResult | null>(null);
  const [cancelled, setCancelled] = useState(false);
  const [refused, setRefused] = useState("");
  const [ackConfirm, setAckConfirm] = useState(false);
  const [ackBusy, setAckBusy] = useState(false);
  const [ackError, setAckError] = useState("");
  const [ackDone, setAckDone] = useState(false);
  const runAbort = useRef<AbortController | null>(null);
  const cancelPosted = useRef(false);
  const dialogRef = useModalDialog();
  useEffect(() => {
    let active = true;
    reviewClusterRecoveryCommand(session, node, rowId).then((r) => {
      if (active) setReview(r);
    }, (e: Error) => {
      if (active) setError(e.message || "The review could not be prepared.");
    });
    return () => { active = false; };
  }, [session, node, rowId]);
  /** Cancel on the server, once per run: the review sheet's Cancel, and the
   * sheet or panel closing while a run is in flight. */
  function postCancel() {
    if (cancelPosted.current) return;
    cancelPosted.current = true;
    void cancelClusterRecoveryCommand(session, node).catch(() => {});
  }
  useEffect(() => () => {
    const controller = runAbort.current;
    if (!controller) return;
    postCancel();
    runAbort.current = null;
    controller.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  const ready = !!review && typed === review.typed && !running && !result;
  /** The command may have run but its outcome never arrived: an HTTP 500 with
   * outcome "unknown" (ui.py's RunOutcomeUnknown answer, for example a parse
   * failure after SSH started) or a dropped request. It reads "Unknown: it
   * may have run." with the server's message, never "Refused". */
  function unknownOutcome(reason: string, message: string | null = null, auditId = "", progressId = "") {
    setResult({ schema: "galera-recovery-1.0", session, node, row_id: rowId,
      status: "unknown", outcome: "unknown", message, audit_id: auditId, progress_id: progressId,
      result: { outcome: "unknown", exit_code: null, output: "", truncated: false, reason },
      report: null as unknown as ClusterRecoveryReport });
  }
  function run() {
    if (!review || running) return;
    const controller = new AbortController();
    runAbort.current = controller;
    cancelPosted.current = false;
    setRunning(true);
    setCancelled(false);
    setRefused("");
    runClusterRecoveryCommand(session, node, rowId, review.token, typed, controller.signal).then((outcome) => {
      if (runAbort.current !== controller) return;
      runAbort.current = null;
      setRunning(false);
      setCancelled(false);
      setResult(outcome);
      onDone(outcome.report);
    }, (e: Error) => {
      if (runAbort.current !== controller) return;
      runAbort.current = null;
      setRunning(false);
      if (e.name === "AbortError") { setCancelled(true); return; }
      if (e instanceof ApiError) {
        // An HTTP 500 with outcome "unknown" is the server's RunOutcomeUnknown
        // answer: the command may have started, so it is never "Refused".
        if (e.status === 500 && e.data.outcome === "unknown") {
          unknownOutcome(e.message || "The command's outcome is unknown.", e.message || null,
            typeof e.data.audit_id === "string" ? e.data.audit_id : "",
            typeof e.data.progress_id === "string" ? e.data.progress_id : "");
          return;
        }
        // An answered HTTP refusal: the server states nothing was run, so it is
        // never "unknown". Only an unknown outcome or a dropped request is.
        setRefused(e.message || "The server refused this command. Nothing was run.");
        return;
      }
      unknownOutcome(e.message || "The answer did not arrive.");
    });
  }
  /** The fetch stays: the run's final answer still shows when it arrives. */
  function cancel() {
    postCancel();
    setRunning(false);
    setCancelled(true);
  }
  const nodeName = review?.typed || name;
  /** A run or review refused over a pending host-command audit or a clean-quit
   * unknown outcome: the node's last command may have run. The acknowledgement
   * records the operator check (the outcome_unknown evidence) and unblocks a
   * new command. */
  const stuckClaim = !result && !ackDone && (PENDING_AUDIT.test(error) || PENDING_AUDIT.test(refused));
  const quitUnknown = SHUTDOWN_UNKNOWN_AUDIT.test(error) || SHUTDOWN_UNKNOWN_AUDIT.test(refused);
  function acknowledgeUnknown() {
    if (ackBusy) return;
    setAckBusy(true);
    setAckError("");
    sendClusterRecoveryEvidence(session, node, "outcome_unknown").then((next) => {
      setAckBusy(false);
      setAckDone(true);
      onDone(next);
    }, (e: Error) => {
      setAckBusy(false);
      setAckError(e.message || "The acknowledgement was not accepted.");
    });
  }
  return (
    <dialog ref={dialogRef} className="cluster-recovery-review" role="dialog" aria-modal="true"
      aria-label={`Review the command for ${nodeName}`}
      onCancel={(e) => { e.preventDefault(); onClose(); }}>
      <div className="dialog-heading">
        <span className="eyebrow">Run over SSH on {nodeName}</span>
        <DialogCloseButton onClick={onClose} />
      </div>
      {error && <p className="hint error" role="alert">{error}</p>}
      {!review && !error && <p className="cluster-recovery-status" role="status">Preparing the review…</p>}
      {review && <>
        <Commands text={review.command} label={`Command for ${review.typed}`} />
        <Fields rows={[
          ["Target", review.ssh_target],
          ["Host key fingerprint", <code className="ops-wrap">{review.host_key_fingerprint}</code>],
          ["Runs as", review.runs_as],
        ]} />
        {review.warnings.map((w, i) => <p key={i} className="hint cluster-recovery-warning">{w}</p>)}
        {result ? (
          <div className={`cluster-recovery-outcome is-${result.outcome}`} role="status">
            <p className="cluster-recovery-outcome-label">
              {result.outcome === "ok" ? `Done (exit ${result.result.exit_code ?? 0}).`
                : result.outcome === "error" ? `Failed${typeof result.result.exit_code === "number" ? ` (exit ${result.result.exit_code})` : ""}.${result.result.reason ? ` ${result.result.reason}` : ""}`
                : `Unknown: it may have run.${result.result.reason ? ` ${result.result.reason}` : ""}`}
            </p>
            {result.result.output && (
              <pre className="ops-pre cluster-recovery-output" tabIndex={0} aria-label="Command output"><code>{result.result.output}</code></pre>
            )}
            {result.result.truncated && <p className="hint">The output was cut at the limit; the rest was discarded.</p>}
          </div>
        ) : refused ? (
          <div className="cluster-recovery-outcome is-error" role="alert">
            <p className="cluster-recovery-outcome-label">Refused: {refused}</p>
          </div>
        ) : cancelled ? (
          <p className="cluster-recovery-outcome is-unknown" role="status">
            Cancelled: the command may have run. Collect again to see the node's state.
          </p>
        ) : running ? (
          <p className="cluster-recovery-status" role="status">
            <span className="cluster-window-busy" aria-hidden="true" />Running over SSH on {review.typed}…
            <button type="button" className="text-button" onClick={cancel}>Cancel</button>
          </p>
        ) : (
          <label className="cluster-recovery-typed">
            Type {review.typed} to run it:
            <input type="text" value={typed} onChange={(e) => setTyped(e.target.value)}
              autoComplete="off" spellCheck={false} aria-label={`Type ${review.typed} to run the command`} />
          </label>
        )}
      </>}
      {(stuckClaim || ackDone) && (
        <div className="cluster-recovery-ack-unknown">
          {ackDone ? (
            <p className="cluster-recovery-status" role="status">
              {quitUnknown
                ? `Confirmed: you can collect again and run a new command on ${nodeName}.`
                : `Recorded: the outcome is unknown. You can run a new command on ${nodeName}.`}
            </p>
          ) : !ackConfirm ? (
            <button type="button" className="text-button" onClick={() => setAckConfirm(true)}>
              {quitUnknown ? "Confirm I checked this node…" : "Mark the last run's outcome unknown…"}
            </button>
          ) : (
            <>
              <p className="hint">
                {quitUnknown
                  ? `myflames quit while the last command on ${nodeName} was running over SSH, so its outcome is unknown. Check the node before running another command.`
                  : `The last command on ${nodeName} may have run. myflames records its outcome as unknown and lets you run a new command.`}
              </p>
              {ackError && <p className="hint error" role="alert">{ackError}</p>}
              <div className="sheet-buttons">
                <button type="button" className="button" disabled={ackBusy} onClick={() => setAckConfirm(false)}>Back</button>
                <button type="button" className="button primary" disabled={ackBusy}
                  onClick={acknowledgeUnknown}>{ackBusy ? "Recording…" : quitUnknown ? "Confirm outcome checked" : "Record outcome unknown"}</button>
              </div>
            </>
          )}
        </div>
      )}
      <div className="sheet-buttons">
        <button type="button" className="button" onClick={onClose}>{result || cancelled || refused ? "Close" : "Cancel"}</button>
        {review && !result && !cancelled && !refused && (
          <button type="button" className="button primary" disabled={!ready || running}
            onClick={run}>{running ? "Running…" : "Run over SSH"}</button>
        )}
      </div>
    </dialog>
  );
}

/** The chooser asked on first use: the host-commands mode. Every Apply
 * stores the galera_host_commands preference; "Don't ask again" only skips
 * the chooser next time (a per-viewer marker). */
function ModeChooser({ initial, onChoose, onClose }: {
  initial: "show" | "ssh_after_review";
  onChoose: (mode: "show" | "ssh_after_review", remember: boolean) => void;
  onClose: () => void;
}) {
  const [mode, setMode] = useState(initial);
  const [remember, setRemember] = useState(false);
  const dialogRef = useModalDialog();
  return (
    <dialog ref={dialogRef} className="cluster-recovery-chooser" role="dialog" aria-modal="true" aria-label="Host commands"
      onCancel={(e) => { e.preventDefault(); onClose(); }}>
      <div className="dialog-heading">
        <span className="eyebrow">Host commands</span>
        <DialogCloseButton onClick={onClose} />
      </div>
      <p>How do you want to use the host commands the advisor lists?</p>
      <div className="cluster-recovery-choices" role="radiogroup" aria-label="Host commands mode">
        {([["show", "Show commands", "Each command is listed with Copy; you run it yourself and paste its output back."],
          ["ssh_after_review", "Run over SSH after review", "myflames runs the command on the node after a review that requires typing the node name."]] as const).map(([value, label, hint]) => (
          <label key={value} className="cluster-recovery-choice">
            <input type="radio" name="host-commands-mode" checked={mode === value} onChange={() => setMode(value)} />
            <span className="cluster-recovery-choice-label">{label}</span>
            <span className="hint">{hint}</span>
          </label>
        ))}
      </div>
      <Checkbox checked={remember} onChange={setRemember}>Don't ask again</Checkbox>
      <div className="sheet-buttons">
        <button type="button" className="button primary" onClick={() => onChoose(mode, remember)}>Apply</button>
      </div>
    </dialog>
  );
}

/** The per-node installation form (the install evidence kind): only fields
 * the server's _galera_installation accepts, pre-filled from the report node's
 * install facts so the user edits only what is missing. Engine and product are
 * asked only when no SQL facts exist for the node; otherwise they stay the SQL
 * read's identity and are not offered, and the provenance line dates the
 * pre-filled facts. The startup facts the advisor's _config_problem requires
 * are here too: the --wsrep-new-cluster checkbox (unknown until the user
 * states it either way) and wsrep_cluster_address. Every field has a visible
 * label in one aligned grid; a field the user never saw is never sent, and the
 * server merges the sent facts into what it already keeps. Paths are plain
 * text; the server validates them. */
function InstallForm({ node, busy, onSend }: {
  node: RecoveryNode;
  busy: boolean;
  onSend: (facts: Record<string, unknown>) => void;
}) {
  const base = useId();
  const install = node.install;
  const config = install.config || {};
  const provenance = install.provenance || {};
  const sqlFacts = Object.values(provenance).includes("sql");
  const sqlAt = typeof provenance.at === "string" ? provenance.at : "";
  const [kind, setKind] = useState<RecoveryNode["install"]["kind"]>(install.kind);
  const [unit, setUnit] = useState(install.unit || "");
  const [osUser, setOsUser] = useState(install.os_user || "");
  const [datadir, setDatadir] = useState(install.datadir || "");
  const [stateDir, setStateDir] = useState(install.state_dir || "");
  const defaultsKnown = Object.prototype.hasOwnProperty.call(config, "defaults_file");
  const [defaultsChoice, setDefaultsChoice] = useState(defaultsKnown ? (config.defaults_file === null ? "none" : "path") : "unknown");
  const [defaultsFile, setDefaultsFile] = useState(typeof config.defaults_file === "string" ? config.defaults_file : "");
  // The --wsrep-new-cluster fact is unknown until a read or the user states it
  // either way: checked sends false (starts without it), unchecked then sends
  // true; an untouched unknown checkbox sends nothing.
  const [newClusterKnown, setNewClusterKnown] = useState(typeof config.wsrep_new_cluster === "boolean");
  const [withoutNewCluster, setWithoutNewCluster] = useState(config.wsrep_new_cluster === false);
  const [clusterAddress, setClusterAddress] = useState(typeof config.wsrep_cluster_address === "string" ? config.wsrep_cluster_address : "");
  const [identity, setIdentity] = useState("mariadb|galera");
  const field = `${base}-defaults`;
  function facts(): Record<string, unknown> {
    const out: Record<string, unknown> = { kind };
    if (kind === "systemd") out.unit = unit.trim() || null;
    out.os_user = osUser.trim() || null;
    out.datadir = datadir.trim() || null;
    out.state_dir = stateDir.trim() || null;
    const startup: Record<string, unknown> = {};
    if (defaultsChoice === "none") startup.defaults_file = null;
    else if (defaultsChoice === "path" && defaultsFile.trim()) startup.defaults_file = defaultsFile.trim();
    if (newClusterKnown) startup.wsrep_new_cluster = !withoutNewCluster;
    const address = clusterAddress.trim();
    if (address) startup.wsrep_cluster_address = address;
    out.config = startup;
    if (!sqlFacts) {
      const [engine, product] = identity.split("|");
      out.engine = engine;
      out.product = product;
    }
    return out;
  }
  return (
    <div className="cluster-recovery-install" aria-label={`Installation facts for ${node.name}`}>
      {sqlFacts && (
        <p className="hint cluster-recovery-install-provenance">
          {sqlAt
            ? `Pre-filled from the last read at ${sqlAt}. Engine and product stay the SQL read's; edit only what is missing.`
            : "Pre-filled from the SQL read. Engine and product stay the SQL read's; edit only what is missing."}
        </p>
      )}
      <div className="cluster-recovery-install-grid">
        {!sqlFacts && <>
          <label htmlFor={`${base}-identity`}>Engine and product</label>
          <Select id={`${base}-identity`} label="Engine and product" value={identity} onChange={setIdentity}
            options={[["mariadb|galera", "MariaDB with Galera"], ["mysql|pxc", "MySQL, Percona XtraDB Cluster"], ["mysql|galera", "MySQL with Galera"]]} />
        </>}
        <label htmlFor={`${base}-kind`}>How it is installed</label>
        <Select id={`${base}-kind`} label="How it is installed" value={kind} onChange={(v) => setKind(v as RecoveryNode["install"]["kind"])}
          options={[["unknown", "Unknown"], ["systemd", "systemd service"], ["mysqld", "Direct server program"]]} />
        {kind === "systemd" && <>
          <label htmlFor={`${base}-unit`}>systemd unit</label>
          <input id={`${base}-unit`} type="text" value={unit} onChange={(e) => setUnit(e.target.value)}
            aria-label={`systemd unit for ${node.name}`} autoComplete="off" spellCheck={false} />
        </>}
        <label htmlFor={`${base}-os-user`}>Operating-system user</label>
        <input id={`${base}-os-user`} type="text" value={osUser} onChange={(e) => setOsUser(e.target.value)}
          aria-label={`Operating-system user for ${node.name}`} autoComplete="off" spellCheck={false} />
        <label htmlFor={`${base}-datadir`}>Data directory</label>
        <input id={`${base}-datadir`} type="text" value={datadir} onChange={(e) => setDatadir(e.target.value)}
          aria-label={`Data directory for ${node.name}`} autoComplete="off" spellCheck={false} />
        <label htmlFor={`${base}-state-dir`}>Provider state directory</label>
        <input id={`${base}-state-dir`} type="text" value={stateDir} onChange={(e) => setStateDir(e.target.value)}
          aria-label={`Provider state directory for ${node.name}`} autoComplete="off" spellCheck={false} />
        <label htmlFor={field}>Defaults file</label>
        <Select id={field} label="Defaults file" value={defaultsChoice} onChange={setDefaultsChoice}
          options={[["unknown", "Not verified"], ["none", "Standard defaults (no defaults file)"], ["path", "A defaults file"]]} />
        {defaultsChoice === "path" && <>
          <label htmlFor={`${base}-defaults-path`}>Defaults file path</label>
          <input id={`${base}-defaults-path`} type="text" value={defaultsFile} onChange={(e) => setDefaultsFile(e.target.value)}
            aria-label={`Defaults file path for ${node.name}`} autoComplete="off" spellCheck={false} />
        </>}
        <label htmlFor={`${base}-new-cluster`}>This node starts without --wsrep-new-cluster</label>
        <input id={`${base}-new-cluster`} type="checkbox" checked={withoutNewCluster}
          onChange={(e) => { setNewClusterKnown(true); setWithoutNewCluster(e.target.checked); }}
          aria-label={`This node starts without --wsrep-new-cluster for ${node.name}`} />
        <label htmlFor={`${base}-cluster-address`}>wsrep_cluster_address</label>
        <input id={`${base}-cluster-address`} type="text" value={clusterAddress} onChange={(e) => setClusterAddress(e.target.value)}
          aria-label={`wsrep_cluster_address for ${node.name}`} autoComplete="off" spellCheck={false} placeholder="gcomm://node1,node2" />
      </div>
      <div className="sheet-buttons">
        <button type="button" className="button primary" disabled={busy}
          onClick={() => onSend(facts())}>Save installation facts</button>
      </div>
    </div>
  );
}

/** How long ago an ISO timestamp was, in one short phrase ("4 min ago"). */
function relativeAge(iso: string | null | undefined): string | null {
  if (!iso) return null;
  const ms = Date.parse(iso);
  if (!Number.isFinite(ms)) return null;
  const s = Math.max(0, Math.round((Date.now() - ms) / 1000));
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.max(1, Math.round(s / 60))} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} d ago`;
}

/** Shorten a Galera state UUID for display; the full value stays in title and copy. */
function shortUuid(uuid: string): string {
  if (uuid.length <= 12) return uuid;
  const head = uuid.split("-")[0];
  return head && head.length >= 6 && head.length <= 12 ? `${head}…` : `${uuid.slice(0, 8)}…`;
}

/** True when both quorum overrides are known OFF (the still_off evidence, or
 * the provider read, set them explicitly False). */
function stillOffConfirmed(node: RecoveryNode): boolean {
  const config = node.install.config || {};
  return config["pc.ignore_sb"] === false && config["pc.ignore_quorum"] === false;
}

type ChecklistItem = { key: string; label: string; help: string; details: string[]; custom?: boolean };

const INSTALL_LIMIT_RE = /^Installation:\s/i;

const VERDICT_WHY_RE =
  /^(?:This node reports a Primary component\.|This node belongs to history |Highest observed sequence number:|This node has the highest sequence number |\d+ sequence numbers behind the highest observed position )/i;

const REASON_CONTINUATION_RE =
  /^(?:Reconcile possible divergent writes|Initialized can include an SST request|Read wsrep_local_state and wsrep_local_state_comment again|A grastate\.dat sequence of -1 is unknown|If running, read its database status|Do not override its safe flag|The provider would use the saved position|Read the actual normal unit and its effective startup configuration|You can paste their output instead|Add it to the group that owns the data directory)/i;

/** Split a combined why/reason string into logical units while keeping
 * follow-up sentences attached to their multi-sentence backend message. */
function splitReasonUnits(raw: string): string[] {
  const units: string[] = [];
  for (const part of raw.trim().split(/(?<=[.!?])\s+/)) {
    const s = part.trim();
    if (!s) continue;
    if (units.length > 0 && REASON_CONTINUATION_RE.test(s)) {
      units[units.length - 1] = `${units[units.length - 1]} ${s}`;
    } else {
      units.push(s);
    }
  }
  return units;
}

/** Map one backend need/limit/why sentence to a stable checklist item so
 * repeated advice appears once per node with all distinct details on hover or click. */
function classifyChecklistSentence(raw: string): ChecklistItem | null {
  const text = raw.trim();
  if (!text || INSTALL_LIMIT_RE.test(text)) return null;
  if (/^No database connection/i.test(text)) {
    return { key: "no_db", label: "Database connection", help: text, details: [text] };
  }
  if (/^No SSH connection/i.test(text)) {
    return { key: "no_ssh", label: "SSH connection", help: text, details: [text] };
  }
  if (/^Link it again:|SSH connection removed|host key|Trust this host/i.test(text)) {
    return { key: "ssh_link", label: "SSH link", help: text, details: [text] };
  }
  if (/permission denied/i.test(text)) {
    return { key: "ssh_perm", label: "File permissions", help: text, details: [text] };
  }
  if (/did not answer its SSH file read|could not be read|not valid UTF-8/i.test(text)) {
    return { key: "ssh_file", label: "SSH file read", help: text, details: [text] };
  }
  if (/unknown outcome because myflames quit/i.test(text)) {
    return { key: "shutdown_unknown", label: "Previous SSH run", help: text, details: [text] };
  }
  if (/pc\.ignore_sb/.test(text)) {
    const enabled = /is enabled/i.test(text);
    const observedOff = !enabled && /\bis OFF\b/i.test(text) && !/verify|read the effective/i.test(text);
    return {
      key: "ignore_sb",
      label: enabled ? "pc.ignore_sb is ON" : observedOff ? "pc.ignore_sb is OFF" : "pc.ignore_sb: verify OFF",
      help: text,
      details: [text],
    };
  }
  if (/pc\.ignore_quorum/.test(text)) {
    const enabled = /is enabled/i.test(text);
    const observedOff = !enabled && /\bis OFF\b/i.test(text) && !/verify|read the effective/i.test(text);
    return {
      key: "ignore_quorum",
      label: enabled ? "pc.ignore_quorum is ON" : observedOff ? "pc.ignore_quorum is OFF" : "pc.ignore_quorum: verify OFF",
      help: text,
      details: [text],
    };
  }
  if (/provider state directory|wsrep_data_home_dir/i.test(text)) {
    return { key: "state_dir", label: "State directory", help: text, details: [text] };
  }
  if (/Whether the server is running is unknown|Confirm whether this node is running/i.test(text)) {
    return { key: "running", label: "Running state", help: text, details: [text] };
  }
  if (/^Run position recovery/i.test(text)) {
    return { key: "position_recovery", label: "Position recovery", help: text, details: [text] };
  }
  if (
    /history or sequence number is unknown|position is unknown|source of its position|current SQL position|saved or recovered position|grastate\.dat.*-1|^Read its grastate\.dat|SSH access to read this stopped node|database connection to read wsrep_last_committed/i
      .test(text)
  ) {
    return { key: "position", label: "Position", help: text, details: [text] };
  }
  if (/current Primary status is unknown/i.test(text)) {
    return { key: "primary_status", label: "Primary status", help: text, details: [text] };
  }
  if (/local state is missing or is not Synced|Initialized can include an SST request|wsrep_local_state and wsrep_local_state_comment/i.test(text)) {
    return { key: "local_state", label: "Local state", help: text, details: [text] };
  }
  if (/complete grastate\.dat|original grastate\.dat|safe_to_bootstrap flag|saved sequence number conflicts|^grastate\.dat:/i.test(text)) {
    return { key: "grastate", label: "grastate.dat", help: text, details: [text] };
  }
  if (/^gvwstate\.dat:/i.test(text)) {
    return { key: "gvwstate", label: "gvwstate.dat", help: text, details: [text] };
  }
  if (/recovered MariaDB GTID/i.test(text)) {
    return { key: "gtid", label: "MariaDB GTID", help: text, details: [text] };
  }
  const queueMatch = text.match(/still applying (\d+) queued write sets/i);
  if (queueMatch) {
    return { key: "recv_queue", label: `Apply queue (${queueMatch[1]})`, help: text, details: [text] };
  }
  if (/wsrep_new_cluster|--wsrep-new-cluster|wsrep_cluster_address|defaults_file|defaults file|bootstrap unit|persistent bootstrap option/i.test(text)) {
    return { key: "startup_config", label: "Startup config", help: text, details: [text] };
  }
  return { key: `custom:${text}`, label: text, help: "", details: [], custom: true };
}

/** Build the per-node checklist from needs, limits, state issues in why and
 * node-prefixed plan reasons (independent of verdict), deduplicating identical
 * sentences only while preserving every distinct requirement in details. */
function nodeChecklist(
  node: RecoveryNode,
  planReasons: string[] = [],
): { items: ChecklistItem[]; represented: Set<string> } {
  const items = new Map<string, ChecklistItem>();
  const seen = new Set<string>();
  const represented = new Set<string>();
  const add = (raw: string) => {
    const text = raw.trim();
    if (!text) return;
    const item = classifyChecklistSentence(text);
    if (!item) return;
    represented.add(text);
    if (seen.has(text)) return;
    seen.add(text);
    const existing = items.get(item.key);
    if (existing) {
      if (!existing.custom && !existing.details.includes(text)) {
        existing.details.push(text);
        existing.help = existing.details.join(" ");
      }
      return;
    }
    const details = item.custom ? [] : [text];
    items.set(item.key, { ...item, help: item.custom ? "" : text, details });
  };
  for (const s of node.needs) add(s);
  for (const s of node.limits) add(s);
  if (node.why) {
    for (const unit of splitReasonUnits(node.why)) {
      if (!VERDICT_WHY_RE.test(unit)) add(unit);
    }
  }
  const prefix = `${node.name}: `;
  for (const raw of planReasons) {
    const text = raw.trim();
    if (text.startsWith(prefix)) {
      const body = text.slice(prefix.length);
      for (const unit of splitReasonUnits(body)) {
        if (!VIEW_CONFLICT_RE.test(unit) && PER_NODE_REASON_RE.test(unit)) {
          add(unit);
        }
      }
    } else if (text.startsWith(`${node.name} is still applying `) && /queued write sets/i.test(text)) {
      add(text);
    }
  }
  return { items: [...items.values()], represented };
}

/** One muted source phrase per node card, with the exact ISO timestamp in title. */
function nodeSourceMeta(node: RecoveryNode, sshName: string | null): { text: string; title: string | undefined } {
  const installLimit = node.limits.find((s) => INSTALL_LIMIT_RE.test(s)) || "";
  const iso = node.evidence?.collected_at || (typeof node.install?.provenance?.at === "string" ? node.install.provenance.at : "");
  const age = relativeAge(iso);
  let text: string;
  if (node.evidence?.source === "sql") {
    text = age ? `From SQL, ${age}` : "From SQL";
  } else if (node.evidence?.source === "grastate") {
    const base = node.evidence.read_on || node.ssh === "linked" ? "From grastate.dat over SSH" : "From pasted grastate.dat";
    text = age ? `${base}, ${age}` : base;
  } else if (node.evidence?.source === "recovered") {
    text = age ? `From recovery output, ${age}` : "From recovery output";
  } else if (node.evidence?.source === "pasted") {
    text = age ? `From pasted evidence, ${age}` : "From pasted evidence";
  } else {
    const db = !node.profile_id ? "No database connection" : node.sql === "read" ? "From SQL" : "Database not read";
    const ssh = node.ssh === "linked" ? (sshName ? `SSH ${sshName}` : "SSH linked")
      : node.ssh === "failed" ? "SSH failed" : "No SSH";
    text = `${db} · ${ssh}`;
  }
  const titleParts = [
    iso,
    node.evidence?.read_on ? `Path: ${node.evidence.read_on}` : "",
    installLimit,
    !node.evidence?.source && node.sql !== "read" && node.sql_reason ? node.sql_reason : "",
    !node.evidence?.source && node.ssh !== "linked" && node.ssh_reason ? node.ssh_reason : "",
  ].filter(Boolean);
  const uniqueTitle = [...new Set(titleParts)].join(" · ");
  return { text, title: uniqueTitle || undefined };
}

/** Per-node verdict pill (Primary / Most advanced / Behind / Other history). */
function nodeVerdictPill(node: RecoveryNode): { tone: "ok" | "neutral" | "danger"; label: string; title?: string } | null {
  if (node.verdict === "primary" || node.evidence?.cluster_status === "Primary") {
    return { tone: "ok", label: "Primary", title: node.why || "In the Primary component" };
  }
  if (node.verdict === "most_advanced") {
    return { tone: "ok", label: "Most advanced", title: node.why || "Highest observed sequence number" };
  }
  if (node.verdict === "behind") {
    return { tone: "neutral", label: "Behind", title: node.why || "Behind the highest observed position" };
  }
  if (node.verdict === "other_history") {
    return { tone: "danger", label: "Other history", title: node.why || "Belongs to another history" };
  }
  return null;
}

const PER_NODE_REASON_RE =
  /Its history or sequence number|Whether the server is running|Its current Primary status|A running server needs its current SQL position|A stopped server needs its saved or recovered position|source of its position|pc\.ignore_sb|pc\.ignore_quorum|grastate\.dat|local state is missing|Initialized can include an SST request|wsrep_local_state|Confirm whether this node is running|Use SSH access|Add SSH access|database connection to read wsrep_last_committed|recovered MariaDB GTID|Run position recovery|saved sequence number conflicts|wsrep_new_cluster|--wsrep-new-cluster|wsrep_cluster_address|defaults_file|defaults file|provider state directory|bootstrap unit|persistent bootstrap option/i;
const VIEW_CONFLICT_RE = /gvwstate\.dat|gcomm_uuid|saved Primary view/i;

/** Summarize a refused plan into 1-2 short cluster-wide lines at the top,
 * suppressing a node-prefixed reason only when its details are shown in that
 * node's card checklist. */
function summarizeRefusal(
  report: ClusterRecoveryReport,
  hasNodeChecks: boolean,
  representedByNodeName: Map<string, Set<string>>,
): { lead: string[]; extra: string[] } {
  const lead: string[] = [];
  const primaryNames = new Set<string>();
  for (const node of report.nodes) {
    if (node.verdict === "primary" || node.evidence?.cluster_status === "Primary") primaryNames.add(node.name);
  }
  for (const raw of report.plan.reasons) {
    const match = raw.match(/^(.+?)\s+reports Primary\./);
    if (match) primaryNames.add(match[1]);
  }
  if (primaryNames.size > 0) {
    const names = [...primaryNames];
    lead.push(
      names.length === 1
        ? `${names[0]} reports a Primary component. Do not bootstrap while one exists.`
        : `${names.join(", ")} report a Primary component. Do not bootstrap while one exists.`,
    );
  }
  const nodeNames = new Set(report.nodes.map((n) => n.name));
  const clusterReasons: string[] = [];
  const seen = new Set<string>(lead);
  let hasInventoryReason = false;
  let hasPerNodeReason = false;
  for (const raw of report.plan.reasons) {
    const text = raw.trim();
    if (!text) continue;
    if (/^Confirm that the inventory includes every node of this cluster\.?$/i.test(text)
        || /^The inventory is not confirmed complete\.?$/i.test(text)) {
      hasInventoryReason = true;
      continue;
    }
    if (/reports Primary\./i.test(text)) continue;
    const colon = text.indexOf(": ");
    if (colon > 0 && nodeNames.has(text.slice(0, colon))) {
      const name = text.slice(0, colon);
      const body = text.slice(colon + 2);
      const represented = representedByNodeName.get(name);
      const units = splitReasonUnits(body);
      const uncovered = represented ? units.filter((u) => !represented.has(u)) : units;
      if (uncovered.length === 0) {
        hasPerNodeReason = true;
        continue;
      }
      if (uncovered.length < units.length) hasPerNodeReason = true;
      const kept = uncovered.length === units.length ? text : `${name}: ${uncovered.join(" ")}`;
      if (!seen.has(kept)) {
        seen.add(kept);
        clusterReasons.push(kept);
      }
      continue;
    }
    const queueMatch = text.match(/^(.+?) is still applying \d+ queued write sets/);
    if (queueMatch && nodeNames.has(queueMatch[1])) {
      if (representedByNodeName.get(queueMatch[1])?.has(text)) {
        hasPerNodeReason = true;
        continue;
      }
    }
    if (!seen.has(text)) {
      seen.add(text);
      clusterReasons.push(text);
    }
  }
  const extra: string[] = [];
  if (clusterReasons.length > 0) {
    const slots = Math.max(1, 2 - lead.length);
    lead.push(...clusterReasons.slice(0, slots));
    extra.push(...clusterReasons.slice(slots));
  } else if (hasInventoryReason || !report.inventory_complete || hasPerNodeReason || hasNodeChecks) {
    if (!report.inventory_complete && (hasPerNodeReason || hasNodeChecks)) {
      lead.push("Confirm all nodes above and finish the missing checks below before comparing positions.");
    } else if (!report.inventory_complete) {
      lead.push("Confirm all nodes above before comparing positions.");
    } else {
      lead.push("Finish the missing checks on each node before comparing positions.");
    }
  }
  return { lead, extra };
}

export function ClusterRecovery({ connection, groupName, onClose }: {
  connection: Connection;
  /** The active connection group ("" outside one: the panel says why). */
  groupName: string;
  /** Accepted for callers; the panel shows only the server's node rows,
   * never a derivation from the saved profiles list. */
  profiles?: Profile[];
  onClose: () => void;
}) {
  const base = useId();
  type Collect =
    | { phase: "intro" }
    | { phase: "collecting"; session: string | null }
    | { phase: "error"; message: string; session: string | null }
    | { phase: "report"; report: ClusterRecoveryReport; collectedAt: number };
  const [collect, setCollect] = useState<Collect>({ phase: "intro" });
  const collectAbort = useRef<AbortController | null>(null);
  const [sshConnections, setSshConnections] = useState<SshConnection[]>([]);
  const [accessRows, setAccessRows] = useState<Map<string, RecoveryNodeAccess>>(new Map());
  const [pasteNode, setPasteNode] = useState<string | null>(null);
  const [pasteKind, setPasteKind] = useState<RecoveryEvidenceKind>("grastate_paste");
  const [pasteText, setPasteText] = useState("");
  const [commandsNode, setCommandsNode] = useState<{ key: string; name: string } | null>(null);
  const [commandRows, setCommandRows] = useState<RecoveryCommandRow[]>([]);
  const [commandsError, setCommandsError] = useState("");
  const [review, setReview] = useState<{ node: string; name: string; rowId: string } | null>(null);
  const [chooser, setChooser] = useState<{ pending: (mode: "show" | "ssh_after_review") => void } | null>(null);
  const [sessionMode, setSessionMode] = useState<"show" | "ssh_after_review" | null>(null);
  const [busyEvidence, setBusyEvidence] = useState(false);
  const [evidenceError, setEvidenceError] = useState("");
  const [accessError, setAccessError] = useState("");
  const [installNode, setInstallNode] = useState<string | null>(null);
  const [openHelp, setOpenHelp] = useState<Record<string, string>>({});
  const [copiedUuid, setCopiedUuid] = useState<{ node: string; uuid: string } | null>(null);
  const copyTimer = useRef<number | null>(null);
  const report = collect.phase === "report" ? collect.report : null;
  // The stored preference (galera_host_commands) decides whether Run buttons
  // exist; the chooser's session choice only lasts until the panel closes and
  // is always stored on Apply. useUiPreferences keeps this panel in step when
  // Settings changes it while the panel is open.
  const preferences = useUiPreferences();
  const mode: "show" | "ssh_after_review" = sessionMode || preferences.galera_host_commands;
  const runMode = preferences.galera_host_commands === "ssh_after_review";

  useEffect(() => () => {
    if (copyTimer.current !== null) window.clearTimeout(copyTimer.current);
  }, []);

  function copyUuid(nodeKey: string, uuid: string) {
    void copyToClipboardResult(uuid).then((res) => {
      if (!res.ok) return;
      setCopiedUuid({ node: nodeKey, uuid });
      if (copyTimer.current !== null) window.clearTimeout(copyTimer.current);
      copyTimer.current = window.setTimeout(() => {
        setCopiedUuid((cur) => (cur && cur.node === nodeKey && cur.uuid === uuid ? null : cur));
      }, 1500);
    });
  }

  useEffect(() => {
    if (!groupName) return;
    void listSshConnections().then((r) => setSshConnections(r.connections || []), () => setSshConnections([]));
    startCollect(null);
    return () => {
      const controller = collectAbort.current;
      collectAbort.current = null;
      controller?.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  function adopt(next: ClusterRecoveryReport) {
    setCollect({ phase: "report", report: next, collectedAt: Date.now() });
  }
  function startCollect(session: string | null) {
    const previous = collectAbort.current;
    collectAbort.current = null;
    previous?.abort();
    const controller = new AbortController();
    collectAbort.current = controller;
    setCollect({ phase: "collecting", session });
    setEvidenceError("");
    collectClusterRecovery(connection, session, controller.signal).then((next) => {
      if (collectAbort.current !== controller) return;
      collectAbort.current = null;
      adopt(next);
    }, (e: Error) => {
      if (collectAbort.current !== controller) return;
      collectAbort.current = null;
      setCollect({ phase: "error", message: e.message || "The evidence could not be collected.", session });
    });
  }
  function stopCollect() {
    const controller = collectAbort.current;
    collectAbort.current = null;
    controller?.abort();
    setCollect({ phase: "intro" });
  }
  async function evidence(node: string, kind: RecoveryEvidenceKind, body?: { text?: string; facts?: Record<string, unknown> }) {
    if (!report || busyEvidence) return;
    setBusyEvidence(true);
    setEvidenceError("");
    try {
      adopt(await sendClusterRecoveryEvidence(report.session, node, kind, body));
    } catch (e) {
      // The panel keeps the last report, so a failed send reverts the control
      // to it; the error line says why.
      setEvidenceError((e as Error).message || "The evidence was not accepted.");
    } finally {
      setBusyEvidence(false);
    }
  }
  function accessOf(node: RecoveryNode): RecoveryNodeAccess {
    return accessRows.get(node.node) || {
      node: node.node, profile_id: node.profile_id, name: node.name,
      ssh_connection_id: node.ssh_connection_id, sftp_state_dir: node.sftp_state_dir, sudo: node.sudo,
      revision: node.revision, ssh: node.ssh, ssh_reason: node.ssh_reason, limits: node.limits,
    };
  }
  async function saveAccess(node: RecoveryNode, write: { ssh_connection_id: string | null; sftp_state_dir: string | null; sudo: boolean }) {
    if (!node.profile_id) return;
    setAccessError("");
    try {
      // Exactly the five fields the server accepts: anything else is refused.
      const answer = await saveClusterRecoveryNodeAccess(connection, node.profile_id, {
        ssh_connection_id: write.ssh_connection_id, sftp_state_dir: write.sftp_state_dir, sudo: write.sudo,
      });
      const row = answer.node;
      setAccessRows((rows) => new Map(rows).set(node.node, { ...row, node: node.node, name: row.name || node.name }));
    } catch (e) {
      // A refused save keeps the server's row (the control reverts to it).
      setAccessError((e as Error).message || "The node access was not saved.");
    }
  }
  /** A mode-dependent control: the chooser asks once, then the action runs. */
  function withMode(action: (mode: "show" | "ssh_after_review") => void) {
    if (modeChosen() || sessionMode) { action(mode); return; }
    setChooser({ pending: (chosen) => action(chosen) });
  }
  async function showCommands(node: RecoveryNode) {
    if (!report) return;
    setCommandsNode({ key: node.node, name: node.name });
    setCommandsError("");
    try {
      setCommandRows((await readClusterRecoveryCommands(report.session, node.node)).commands || []);
    } catch (e) {
      setCommandRows([]);
      setCommandsError((e as Error).message || "The commands could not be read.");
    }
  }
  const collectedMs = collect.phase === "report" ? (Date.parse(collect.report.collected_at) || collect.collectedAt) : 0;
  const stale = report && collect.phase === "report" ? Date.now() - collectedMs > STALE_AFTER_MS : false;
  const dialogRef = useModalDialog();
  const plan = report?.plan || null;
  const recommendedNode = plan?.recommended ? report?.nodes.find((n) => n.name === plan.recommended) : null;
  const recommendedSeqno = recommendedNode?.evidence?.seqno || null;
  // Session-wide evidence (the inventory statement, the acknowledgement) names
  // any node of the session; the server re-checks that node's record.
  const firstNodeKey = report?.nodes[0]?.node || "";

  const planReasons = plan?.reasons || [];
  const nodeChecklists = new Map<string, ChecklistItem[]>();
  const representedByNodeName = new Map<string, Set<string>>();
  let anyNodeHasChecks = false;
  for (const node of report?.nodes || []) {
    const { items, represented } = nodeChecklist(node, planReasons);
    nodeChecklists.set(node.node, items);
    if (items.length > 0) anyNodeHasChecks = true;
    const prev = representedByNodeName.get(node.name);
    if (prev) {
      for (const s of represented) prev.add(s);
    } else {
      representedByNodeName.set(node.name, new Set(represented));
    }
  }

  let decisionBlock: ReactNode = null;
  if (plan?.decision === "refuse" && report) {
    const { lead, extra } = summarizeRefusal(report, anyNodeHasChecks, representedByNodeName);
    decisionBlock = (
      <section className="cluster-recovery-refused" aria-label="Refused">
        <span className="cluster-row-label">Refused</span>
        <ul>{lead.map((r, i) => <li key={i}>{r}</li>)}</ul>
        {extra.length > 0 && (
          <Disclosure title="More details" count={extra.length} className="cluster-recovery-refused-extra">
            <ul>{extra.map((r, i) => <li key={i}>{r}</li>)}</ul>
          </Disclosure>
        )}
      </section>
    );
  } else if (plan?.decision === "bootstrap") {
    decisionBlock = (
      <section className="cluster-recovery-ready" aria-label="Ready">
        <p className="cluster-recovery-lead">
          Most advanced: {plan.recommended}{recommendedSeqno ? ` (seqno ${recommendedSeqno})` : ""}. Bootstrap only {plan.recommended}. Starting another node first can lose committed transactions.
        </p>
        {plan.requires_ack && !!plan.acknowledgement && (
          <Checkbox className="cluster-recovery-ack" checked={!!report?.acknowledged} disabled={busyEvidence || !!report?.acknowledged}
            onChange={(on) => { if (on && firstNodeKey) void evidence(firstNodeKey, "ack"); }}>
            {plan.acknowledgement}
          </Checkbox>
        )}
      </section>
    );
  } else if (plan?.decision === "restart_all") {
    const reasons = [...new Set(plan.reasons.map((r) => r.trim()).filter(Boolean))];
    const shortSingle = reasons.length === 1 && reasons[0].length <= 160;
    decisionBlock = (
      <section className="cluster-recovery-restart" aria-label="Restart all">
        <p className="cluster-recovery-lead">Start every node normally.</p>
        {shortSingle ? (
          <p className="hint">{reasons[0]}</p>
        ) : reasons.length > 0 ? (
          <>
            <p className="hint">All nodes are stopped with a complete saved Primary view.</p>
            <Disclosure title="Details" className="cluster-recovery-refused-extra">
              <ul>{reasons.map((r, i) => <li key={i}>{r}</li>)}</ul>
            </Disclosure>
          </>
        ) : null}
      </section>
    );
  }

  const nodeRows = (report?.nodes || []).map((node) => {
    const access = accessOf(node);
    const sshName = access.ssh_connection_id
      ? sshConnections.find((c) => c.id === access.ssh_connection_id)?.name || "Linked"
      : null;
    const showStillOff = node.running === false && !stillOffConfirmed(node);
    const checks = nodeChecklists.get(node.node) || [];
    const activeHelpKey = openHelp[node.node] || "";
    const activeHelpItem = activeHelpKey ? checks.find((c) => c.key === activeHelpKey && c.help) : null;
    const sourceMeta = nodeSourceMeta(node, sshName);
    const verdictPill = nodeVerdictPill(node);
    const stateTone = node.running === true ? "ok" : node.running === false ? "off" : "unknown";
    const stateLabel = node.running === true ? "Running" : node.running === false ? "Stopped" : "Unknown";
    const stateTitle = node.running === false && node.running_source === "attested" ? "Confirmed stopped by you" : undefined;
    const uuid = node.evidence?.state_uuid || null;
    const isCopied = !!uuid && copiedUuid?.node === node.node && copiedUuid?.uuid === uuid;
    const hasSshRead = node.ssh === "linked";
    const moreItems: { key: string; label: string; disabled?: boolean; onSelect: () => void }[] = [];
    if (hasSshRead) {
      moreItems.push({
        key: "paste", label: "Paste…", disabled: busyEvidence,
        onSelect: () => { setPasteNode(pasteNode === node.name ? null : node.name); setPasteText(""); },
      });
    }
    if (node.running !== false) {
      moreItems.push({
        key: "stopped", label: "Mark stopped", disabled: busyEvidence,
        onSelect: () => { void evidence(node.node, "stopped"); },
      });
    }
    if (node.profile_id) {
      moreItems.push({
        key: "install", label: "Installation…", disabled: busyEvidence,
        onSelect: () => { setInstallNode(installNode === node.name ? null : node.name); },
      });
    }
    moreItems.push({
      key: "commands", label: "Show commands",
      onSelect: () => { withMode(() => void showCommands(node)); },
    });
    return (
      <li key={node.node} className="cluster-recovery-node" data-node={node.name}>
        <div className="cluster-recovery-node-head">
          <span className="cluster-recovery-node-name">{node.name}</span>
          <StatusPill tone={stateTone} label={stateLabel} title={stateTitle} />
          {node.evidence?.seqno && (
            <span className="cluster-recovery-position">seqno {node.evidence.seqno}</span>
          )}
          {verdictPill && (
            <span className={`pill is-${verdictPill.tone} cluster-recovery-verdict`} title={verdictPill.title}>
              {verdictPill.label}
            </span>
          )}
        </div>
        <div className="cluster-recovery-node-meta">
          <span className="cluster-recovery-node-source" title={sourceMeta.title}>{sourceMeta.text}</span>
          {uuid && (
            <span className="cluster-recovery-uuid-wrap">
              <span aria-hidden="true">·</span>
              <code className="cluster-recovery-uuid" title={uuid}>{shortUuid(uuid)}</code>
              <button
                type="button"
                className="icon-button cluster-recovery-uuid-copy"
                aria-label={isCopied ? `Copied UUID for ${node.name}` : `Copy UUID for ${node.name}`}
                title={isCopied ? "Copied" : `Copy ${uuid}`}
                onClick={() => copyUuid(node.node, uuid)}
              >
                <Icon name={isCopied ? "check" : "copy"} size={12} />
              </button>
            </span>
          )}
        </div>
        {checks.length > 0 && (
          <div className="cluster-recovery-checklist" aria-label={`Missing checks for ${node.name}`}>
            <span className="cluster-recovery-checklist-label">Missing</span>
            <ul className="cluster-recovery-checks">
              {checks.map((item) => {
                const expanded = activeHelpKey === item.key && !!item.help;
                return (
                  <li key={item.key} className="cluster-recovery-check" data-check={item.key}>
                    {item.help ? (
                      <button
                        type="button"
                        className={`cluster-recovery-check-item${expanded ? " is-open" : ""}`}
                        title={item.help}
                        aria-expanded={expanded}
                        onClick={() => setOpenHelp((prev) => ({
                          ...prev,
                          [node.node]: prev[node.node] === item.key ? "" : item.key,
                        }))}
                      >
                        <span className="cluster-recovery-check-mark" aria-hidden="true">○</span>
                        <span>{item.label}</span>
                      </button>
                    ) : (
                      <span className="cluster-recovery-check-item is-static">
                        <span className="cluster-recovery-check-mark" aria-hidden="true">○</span>
                        <span>{item.label}</span>
                      </span>
                    )}
                  </li>
                );
              })}
            </ul>
            {activeHelpItem && (
              <p className="hint cluster-recovery-check-help">
                {activeHelpItem.details.length > 0
                  ? activeHelpItem.details.map((detail, i) => (
                    <Fragment key={i}>{i > 0 && <><br />{" "}</>}{detail}</Fragment>
                  ))
                  : activeHelpItem.help}
              </p>
            )}
          </div>
        )}
        {showStillOff && (
          <div className="cluster-recovery-stilloff">
            <button type="button" className="text-button" disabled={busyEvidence}
              title={`Confirm pc.ignore_sb and pc.ignore_quorum remained OFF on ${node.name}`}
              onClick={() => void evidence(node.node, "still_off")}>
              {`pc.ignore_sb and pc.ignore_quorum stayed OFF on ${node.name}`}
            </button>
          </div>
        )}
        <div className="cluster-recovery-node-actions">
          {hasSshRead ? (
            <button type="button" className="button small" disabled={busyEvidence || collect.phase === "collecting"}
              onClick={() => startCollect(report?.session || null)}>Read files over SSH</button>
          ) : (
            <button type="button" className="button small" disabled={busyEvidence}
              onClick={() => { setPasteNode(pasteNode === node.name ? null : node.name); setPasteText(""); }}>
              Paste…
            </button>
          )}
          <Popover
            menu
            width={200}
            label={`More actions for ${node.name}`}
            buttonTitle={`More actions for ${node.name}`}
            className="cluster-recovery-more"
            buttonClassName="button small cluster-recovery-more-btn"
            trigger={<>More <Icon name="chevron-down" size={12} /></>}
          >
            <div className="cluster-recovery-menu">
              {moreItems.map((item) => (
                <button
                  key={item.key}
                  type="button"
                  role="menuitem"
                  disabled={item.disabled}
                  onClick={() => {
                    closePopovers();
                    item.onSelect();
                  }}
                >
                  {item.label}
                </button>
              ))}
            </div>
          </Popover>
        </div>
        {pasteNode === node.name && (
          <div className="cluster-recovery-paste">
            <Select label="Kind of pasted evidence" value={pasteKind} onChange={(v) => setPasteKind(v as RecoveryEvidenceKind)}
              options={[["grastate_paste", "grastate.dat"], ["gvwstate_paste", "gvwstate.dat"], ["recovery_paste", "Recovery output (with the envelope)"]]} />
            <textarea value={pasteText} onChange={(e) => setPasteText(e.target.value)} rows={6}
              aria-label={`Pasted evidence for ${node.name}`} spellCheck={false} />
            <button type="button" className="button" disabled={!pasteText.trim() || busyEvidence}
              onClick={() => { setPasteNode(null); void evidence(node.node, pasteKind, { text: pasteText }); }}>
              Send
            </button>
          </div>
        )}
        {installNode === node.name && (
          <InstallForm node={node} busy={busyEvidence}
            onSend={(facts) => { setInstallNode(null); void evidence(node.node, "install", { facts }); }} />
        )}
      </li>
    );
  });

  const commandsBlock = commandsNode && report ? (
    <section className="cluster-recovery-commands" aria-label={`Commands for ${commandsNode.name}`}>
      <span className="cluster-row-label">Commands · {commandsNode.name}</span>
      {commandsError && <p className="hint error" role="alert">{commandsError}</p>}
      {!commandsError && commandRows.length === 0 && <p className="hint">No commands for this node.</p>}
      <ul>
        {commandRows.map((row) => {
          // In Show commands mode a recover row lists only its paste envelope
          // (the one the paste needs); the bare command appears only in the
          // run review sheet.
          const envelope = mode === "show" ? row.paste_envelope : undefined;
          const shown = envelope || row.command;
          return (
            <li key={row.id} className="cluster-recovery-command">
              <p className="cluster-recovery-purpose">{row.purpose}{row.after ? ` (after ${row.after})` : ""}</p>
              {shown && <Commands text={shown} label={row.purpose} />}
              {envelope && (
                <p className="hint">The last line lets myflames check the exit status of what you paste.</p>
              )}
              {!shown && row.runnable_reason && <p className="hint">{row.runnable_reason}</p>}
              {runMode && (
                row.runnable
                  ? <button type="button" className="text-button" onClick={() => setReview({ node: commandsNode.key, name: commandsNode.name, rowId: row.id })}>Run over SSH…</button>
                  : <DisabledWithReason label="Run over SSH…" reason={row.runnable_reason || "This row cannot run over SSH."} />
              )}
            </li>
          );
        })}
      </ul>
      {commandRows.some((r) => r.paste_envelope) && (
        <div className="cluster-recovery-paste">
          <p className="hint">Paste the output back with its envelope line.</p>
          <textarea value={pasteText} onChange={(e) => setPasteText(e.target.value)} rows={6}
            aria-label={`Pasted recovery output for ${commandsNode.name}`} spellCheck={false} />
          <button type="button" className="button" disabled={!pasteText.trim() || busyEvidence}
            onClick={() => void evidence(commandsNode.key, "recovery_paste", { text: pasteText })}>
            Send pasted output
          </button>
        </div>
      )}
    </section>
  ) : null;

  const showProviderPath = report?.nodes.some((node) => {
    const path = accessOf(node).sftp_state_dir;
    return Boolean(path && path !== node.install?.state_dir);
  });

  const accessBlock = report ? (
    <section className="cluster-recovery-access" aria-label="Node access">
      <span className="cluster-row-label">Node access</span>
      {accessError && <p className="hint error cluster-recovery-access-error" role="alert">{accessError}</p>}
      <table>
        <thead>
          <tr><th>Node</th><th>Database connection</th><th>SSH connection</th>{showProviderPath && <th>Path to provider files over SSH</th>}<th>Use sudo -n</th></tr>
        </thead>
        <tbody>
          {report.nodes.map((node) => {
            const access = accessOf(node);
            const sshId = `${base}-ssh-${node.name}`;
            const sudoId = `${base}-sudo-${node.name}`;
            const stateDir = typeof node.install?.state_dir === "string" ? node.install.state_dir : null;
            // One source for the card and this table: the server's node row.
            // Its name is the saved connection's name in the group; a node
            // without one reads "None in this group", never a profiles lookup.
            const dbName = node.profile_id ? node.name : null;
            return (
              <tr key={node.node} data-node={node.name}>
                <th scope="row">{node.name}</th>
                <td>{dbName || "None in this topology"}</td>
                <td>{node.profile_id ? (
                  <Select id={sshId} label={`SSH connection for ${node.name}`}
                    value={access.ssh_connection_id || ""}
                    options={[["", "Not linked"], ...sshConnections.map((c): [string, string] => [c.id, c.name])]}
                    onChange={(value) => { saveAccess(node, {
                      ssh_connection_id: value || null, sftp_state_dir: access.sftp_state_dir, sudo: access.sudo,
                    }); }} />
                ) : "None in this topology"}</td>
                {showProviderPath && <td className="cluster-recovery-sftp">{access.sftp_state_dir && access.sftp_state_dir !== stateDir ? access.sftp_state_dir : ""}</td>}
                <td>{node.profile_id ? (
                  <Checkbox id={sudoId} checked={access.sudo} aria-label={`Use sudo -n for ${node.name}`}
                    onChange={(on) => { saveAccess(node, {
                      ssh_connection_id: access.ssh_connection_id, sftp_state_dir: access.sftp_state_dir, sudo: on,
                    }); }}>
                    {null}
                  </Checkbox>
                ) : ""}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </section>
  ) : null;

  return (
    <dialog ref={dialogRef} className="cluster-recovery" role="dialog" aria-modal="true" aria-label="Recovery advisor"
      onCancel={(e) => { e.preventDefault(); onClose(); }}>
      <div className="dialog-heading">
        <span className="eyebrow">Recovery advisor</span>
        <DialogCloseButton onClick={onClose} />
      </div>
      {!groupName ? (
        <p>{GROUP_SENTENCE}</p>
      ) : (
        <>
          <p className="cluster-recovery-header">{HEADER_SENTENCE}</p>
          {collect.phase === "intro" && (
            <div className="cluster-recovery-intro">
              <p>Collects every node's evidence and ranks them. Nothing changes on any node.</p>
              <ToolbarButton primary onClick={() => startCollect(null)}>Collect evidence</ToolbarButton>
            </div>
          )}
          {collect.phase === "collecting" && (
            <p className="cluster-recovery-status" role="status">
              <span className="cluster-window-busy" aria-hidden="true" />Collecting the nodes' evidence…
              <button type="button" className="text-button" onClick={stopCollect}>Cancel</button>
            </p>
          )}
          {collect.phase === "error" && (
            <div className="cluster-recovery-intro">
              <p className="hint error" role="alert">{collect.message}</p>
              <ToolbarButton primary onClick={() => startCollect(collect.session)}>Retry</ToolbarButton>
            </div>
          )}
          {report && <>
            {stale && (
              <div className="cluster-recovery-stale" role="alert">
                <p>Collected {staleAge(collectedMs)} ago: collect again before acting.</p>
                <ToolbarButton primary onClick={() => startCollect(report.session)}>Collect again</ToolbarButton>
              </div>
            )}
            <Checkbox className="cluster-recovery-inventory" checked={report.inventory_complete} busy={busyEvidence}
              onChange={(on) => { if (on && firstNodeKey) void evidence(firstNodeKey, "inventory_complete"); }}>
              These are all the nodes of this cluster
            </Checkbox>
            {evidenceError && <p className="hint error cluster-recovery-evidence-error" role="alert">{evidenceError}</p>}
            {decisionBlock}
            <section className="cluster-recovery-nodes" aria-label="Nodes">
              <span className="cluster-row-label">Nodes</span>
              <ul>{nodeRows}</ul>
            </section>
            {commandsBlock}
            {accessBlock}
          </>}
        </>
      )}
      {chooser && (
        <ModeChooser initial={mode} onClose={() => setChooser(null)}
          onChoose={(chosen, remember) => {
            setChooser(null);
            setSessionMode(chosen);
            // Every choice stores the server preference; "Don't ask again"
            // only skips the chooser next time (a per-viewer marker).
            if (remember) markModeChosen();
            void setUiPreference("galera_host_commands", chosen).catch(() => {});
            chooser.pending(chosen);
          }} />
      )}
      {review && report && (
        <ReviewSheet session={report.session} node={review.node} name={review.name} rowId={review.rowId}
          onClose={() => setReview(null)} onDone={(next) => adopt(next)} />
      )}
    </dialog>
  );
}
