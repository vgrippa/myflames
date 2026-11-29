// The Recovery advisor: the Cluster place's panel for recovering a stopped
// Galera or Percona XtraDB cluster. Group connections only: the server reads
// every node's evidence (SQL on running nodes, grastate.dat and gvwstate.dat
// over SFTP on stopped ones) and ranks them; the client sends only ids,
// pasted text, attestations and install facts it typed (galera-recovery-1.0,
// mocked in test/cluster.mjs while the backend endpoint is written in
// parallel). Host commands are shown (default) or run over SSH after a typed
// review; the mode is the galera_host_commands preference, asked once with
// "Don't ask again" and changeable in Settings > Clusters. No request leaves
// this panel before its entry click, and saving node access never opens a
// connection.
import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import type { Connection, Profile } from "./api";
import {
  collectClusterRecovery, readClusterRecoveryCommands, reviewClusterRecoveryCommand,
  runClusterRecoveryCommand, saveClusterRecoveryNodeAccess, sendClusterRecoveryEvidence,
  type ClusterRecoveryReport, type RecoveryCommandRow, type RecoveryEvidenceKind,
  type RecoveryNode, type RecoveryNodeAccess, type RecoveryReview, type RecoveryRunResult,
} from "./clusterApi";
import { Commands } from "./Commands";
import { Checkbox, Fields, Select, ToolbarButton } from "./kit";
import { currentUiPreferences, setUiPreference } from "./uiPreferences";
import { sshConnections as listSshConnections, type SshConnection } from "./filesApi";

/** Older than this the collected evidence is stale ("Collect again before acting"). */
const STALE_AFTER_MS = 5 * 60 * 1000;

const GROUP_SENTENCE =
  "Recovery advice compares every node, so it needs a Group connection with a saved connection for each node.";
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

/** The client-side marker for "Don't ask again" (the preference itself holds
 * the mode; this only records that the chooser was answered). localStorage is
 * per launch in the desktop renderer, so the chooser can reappear after a
 * restart; the stored preference still carries the mode. */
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

/** The review sheet for one host command: the exact command, target, host-key
 * fingerprint and runs-as from the server, its warnings, and the typed guard
 * (the node name) before Run. The run shows progress and Cancel, then the
 * capped output and the outcome; "unknown: it may have run" is said plainly. */
function ReviewSheet({ connection, session, node, rowId, onDone, onClose }: {
  connection: Connection;
  session: string;
  node: string;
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
  const runAbort = useRef<AbortController | null>(null);
  const dialogRef = useModalDialog();
  useEffect(() => {
    let active = true;
    reviewClusterRecoveryCommand(connection, session, node, rowId).then((r) => {
      if (active) setReview(r);
    }, (e: Error) => {
      if (active) setError(e.message || "The review could not be prepared.");
    });
    return () => { active = false; };
  }, [connection, session, node, rowId]);
  useEffect(() => () => {
    const controller = runAbort.current;
    runAbort.current = null;
    controller?.abort();
  }, []);
  const ready = !!review && typed === review.typed && !running && !result;
  function run() {
    if (!review || running) return;
    const controller = new AbortController();
    runAbort.current = controller;
    setRunning(true);
    setCancelled(false);
    runClusterRecoveryCommand(connection, session, node, rowId, review.token, typed, controller.signal).then((outcome) => {
      if (runAbort.current !== controller) return;
      runAbort.current = null;
      setRunning(false);
      setResult(outcome);
      onDone(outcome.report);
    }, (e: Error) => {
      if (runAbort.current !== controller) return;
      runAbort.current = null;
      setRunning(false);
      if (e.name === "AbortError") { setCancelled(true); return; }
      setResult({ outcome: "unknown", exit_code: null, output: "", truncated: false,
        reason: e.message || "The answer did not arrive.", report: null as unknown as ClusterRecoveryReport });
    });
  }
  function cancel() {
    const controller = runAbort.current;
    runAbort.current = null;
    controller?.abort();
    setRunning(false);
    setCancelled(true);
  }
  return (
    <dialog ref={dialogRef} className="cluster-recovery-review" role="dialog" aria-modal="true"
      aria-label={`Review the command for ${node}`}
      onCancel={(e) => { e.preventDefault(); onClose(); }}>
      <span className="eyebrow">Run over SSH on {node}</span>
      {error && <p className="hint error" role="alert">{error}</p>}
      {!review && !error && <p className="cluster-recovery-status" role="status">Preparing the review…</p>}
      {review && <>
        <Commands text={review.display} label={`Command for ${node}`} />
        <Fields rows={[
          ["Target", review.target],
          ["Host key fingerprint", <code className="ops-wrap">{review.fingerprint}</code>],
          ["Runs as", review.runs_as],
        ]} />
        {review.warnings.map((w, i) => <p key={i} className="hint cluster-recovery-warning">{w}</p>)}
        {result ? (
          <div className={`cluster-recovery-outcome is-${result.outcome}`} role="status">
            <p className="cluster-recovery-outcome-label">
              {result.outcome === "ok" ? `Done (exit ${result.exit_code ?? 0}).`
                : result.outcome === "error" ? `Failed${typeof result.exit_code === "number" ? ` (exit ${result.exit_code})` : ""}.${result.reason ? ` ${result.reason}` : ""}`
                : `Unknown: it may have run.${result.reason ? ` ${result.reason}` : ""}`}
            </p>
            {result.output && (
              <pre className="ops-pre cluster-recovery-output" tabIndex={0} aria-label="Command output"><code>{result.output}</code></pre>
            )}
            {result.truncated && <p className="hint">The output was cut at the limit; the rest was discarded.</p>}
          </div>
        ) : cancelled ? (
          <p className="cluster-recovery-outcome is-unknown" role="status">
            Cancelled: the command may have run. Collect again to see the node's state.
          </p>
        ) : running ? (
          <p className="cluster-recovery-status" role="status">
            <span className="cluster-window-busy" aria-hidden="true" />Running over SSH on {node}…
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
      <div className="sheet-buttons">
        <button type="button" className="button" onClick={onClose}>{result || cancelled ? "Close" : "Cancel"}</button>
        {review && !result && !cancelled && (
          <button type="button" className="button primary" disabled={!ready || running}
            onClick={run}>{running ? "Running…" : "Run over SSH"}</button>
        )}
      </div>
    </dialog>
  );
}

/** The chooser asked on first use: the host-commands mode, with "Don't ask
 * again" storing the galera_host_commands preference. Without the checkbox the
 * choice applies only until this panel closes. */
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
      <span className="eyebrow">Host commands</span>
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
        <button type="button" className="button" onClick={onClose}>Cancel</button>
        <button type="button" className="button primary" onClick={() => onChoose(mode, remember)}>Apply</button>
      </div>
    </dialog>
  );
}

export function ClusterRecovery({ connection, groupName, profiles, onClose }: {
  connection: Connection;
  /** The active connection group ("" outside one: the panel says why). */
  groupName: string;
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
  const [commandsNode, setCommandsNode] = useState<string | null>(null);
  const [commandRows, setCommandRows] = useState<RecoveryCommandRow[]>([]);
  const [commandsError, setCommandsError] = useState("");
  const [review, setReview] = useState<{ node: string; rowId: string } | null>(null);
  const [chooser, setChooser] = useState<{ pending: (mode: "show" | "ssh_after_review") => void } | null>(null);
  const [sessionMode, setSessionMode] = useState<"show" | "ssh_after_review" | null>(null);
  const [busyEvidence, setBusyEvidence] = useState(false);
  const report = collect.phase === "report" ? collect.report : null;
  const mode: "show" | "ssh_after_review" = sessionMode || report?.mode || currentUiPreferences().galera_host_commands;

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
  async function evidence(node: string | null, kind: RecoveryEvidenceKind, body?: { text?: string; facts?: Record<string, unknown> }) {
    if (!report || busyEvidence) return;
    setBusyEvidence(true);
    try {
      adopt(await sendClusterRecoveryEvidence(connection, report.session, node, kind, body));
    } catch {
      /* The panel keeps the last report; a failed send is visible in the status. */
    } finally {
      setBusyEvidence(false);
    }
  }
  function accessOf(node: RecoveryNode): RecoveryNodeAccess {
    return accessRows.get(node.name) || {
      profile_id: node.profile_id, name: node.name,
      db_connection: node.profile_id ? profiles?.find((p) => p.id === node.profile_id)?.name || node.name : null,
      ssh_connection_id: null, ssh_connection_name: null, sftp_state_dir: null, state_dir: null, sudo: false,
    };
  }
  async function saveAccess(node: RecoveryNode, write: { ssh_connection_id: string | null; sftp_state_dir: string | null; sudo: boolean }) {
    if (!node.profile_id) return;
    const row = await saveClusterRecoveryNodeAccess(connection, node.profile_id, write);
    setAccessRows((rows) => new Map(rows).set(node.name, { ...row, name: row.name || node.name, profile_id: row.profile_id ?? node.profile_id }));
  }
  /** A mode-dependent control: the chooser asks once, then the action runs. */
  function withMode(action: (mode: "show" | "ssh_after_review") => void) {
    if (modeChosen() || sessionMode) { action(mode); return; }
    setChooser({ pending: (chosen) => action(chosen) });
  }
  async function showCommands(node: string) {
    if (!report) return;
    setCommandsNode(node);
    setCommandsError("");
    try {
      setCommandRows((await readClusterRecoveryCommands(connection, report.session, node)).rows || []);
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

  let decisionBlock: ReactNode = null;
  if (plan?.decision === "refuse") {
    decisionBlock = (
      <section className="cluster-recovery-refused" aria-label="Refused">
        <span className="cluster-row-label">Refused</span>
        <ul>{plan.reasons.map((r, i) => <li key={i}>{r}</li>)}</ul>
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
            onChange={(on) => { if (on) void evidence(null, "ack"); }}>
            {plan.acknowledgement}
          </Checkbox>
        )}
      </section>
    );
  } else if (plan?.decision === "restart_all") {
    decisionBlock = (
      <section className="cluster-recovery-restart" aria-label="Restart all">
        <p className="cluster-recovery-lead">Start every node normally.</p>
        {plan.reasons.map((r, i) => <p key={i} className="hint">{r}</p>)}
      </section>
    );
  }

  const nodeRows = (report?.nodes || []).map((node) => {
    const access = accessOf(node);
    const sshName = access.ssh_connection_id
      ? sshConnections.find((c) => c.id === access.ssh_connection_id)?.name || access.ssh_connection_name || "Linked"
      : null;
    return (
      <li key={node.name} className="cluster-recovery-node" data-node={node.name}>
        <div className="cluster-recovery-node-head">
          <span className="cluster-recovery-node-name">{node.name}</span>
          <span className="cluster-recovery-node-access">
            {node.sql === "read" ? "Database read" : node.sql === "failed" ? `Database not read${node.sql_reason ? `: ${node.sql_reason}` : ""}` : "No database connection"}
            {" · "}
            {node.ssh === "linked" ? `SSH${sshName ? ` ${sshName}` : " linked"}` : node.ssh === "failed" ? `SSH failed${node.ssh_reason ? `: ${node.ssh_reason}` : ""}` : "No SSH connection"}
          </span>
        </div>
        {node.limits.map((s, i) => <p key={`limit-${i}`} className="hint cluster-recovery-limit">{s}</p>)}
        {node.running !== null && (
          <p className="cluster-recovery-running">{node.running ? "Running" : "Stopped"}{node.running_source === "attested" ? " (you confirmed)" : ""}</p>
        )}
        {node.evidence?.seqno && (
          <p className="cluster-recovery-position">seqno {node.evidence.seqno}{node.evidence.state_uuid ? ` · ${node.evidence.state_uuid}` : ""}</p>
        )}
        {node.verdict && <p className="cluster-recovery-verdict">{node.verdict}{node.why ? ` ${node.why}` : ""}</p>}
        {node.needs.map((s, i) => <p key={`need-${i}`} className="cluster-recovery-need">{s}</p>)}
        <div className="cluster-recovery-node-actions">
          {node.ssh === "linked" && (
            <button type="button" className="text-button" disabled={busyEvidence || collect.phase === "collecting"}
              onClick={() => startCollect(report?.session || null)}>Read files over SSH</button>
          )}
          <button type="button" className="text-button" disabled={busyEvidence}
            onClick={() => { setPasteNode(pasteNode === node.name ? null : node.name); setPasteText(""); }}>
            Paste…
          </button>
          {node.running !== false && (
            <button type="button" className="text-button" disabled={busyEvidence}
              onClick={() => void evidence(node.name, "stopped")}>Mark stopped</button>
          )}
          <button type="button" className="text-button" onClick={() => withMode(() => void showCommands(node.name))}>
            Show commands
          </button>
        </div>
        {pasteNode === node.name && (
          <div className="cluster-recovery-paste">
            <Select label="Kind of pasted evidence" value={pasteKind} onChange={(v) => setPasteKind(v as RecoveryEvidenceKind)}
              options={[["grastate_paste", "grastate.dat"], ["gvwstate_paste", "gvwstate.dat"], ["recovery_paste", "Recovery output (with the envelope)"]]} />
            <textarea value={pasteText} onChange={(e) => setPasteText(e.target.value)} rows={6}
              aria-label={`Pasted evidence for ${node.name}`} spellCheck={false} />
            <button type="button" className="button" disabled={!pasteText.trim() || busyEvidence}
              onClick={() => { setPasteNode(null); void evidence(node.name, pasteKind, { text: pasteText }); }}>
              Send
            </button>
          </div>
        )}
      </li>
    );
  });

  const commandsBlock = commandsNode && report ? (
    <section className="cluster-recovery-commands" aria-label={`Commands for ${commandsNode}`}>
      <span className="cluster-row-label">Commands · {commandsNode}</span>
      {commandsError && <p className="hint error" role="alert">{commandsError}</p>}
      {!commandsError && commandRows.length === 0 && <p className="hint">No commands for this node.</p>}
      <ul>
        {commandRows.map((row) => (
          <li key={row.id} className="cluster-recovery-command">
            <p className="cluster-recovery-purpose">{row.purpose}{row.after ? ` (after ${row.after})` : ""}</p>
            <Commands text={row.command} label={row.purpose} />
            {row.envelope && <Commands text={row.envelope} label={`Paste envelope for ${row.purpose}`} />}
            {mode === "ssh_after_review" && (
              row.runnable
                ? <button type="button" className="text-button" onClick={() => setReview({ node: commandsNode, rowId: row.id })}>Run over SSH…</button>
                : <DisabledWithReason label="Run over SSH…" reason={row.runnable_reason || "This row cannot run over SSH."} />
            )}
          </li>
        ))}
      </ul>
      {commandRows.some((r) => r.envelope) && (
        <div className="cluster-recovery-paste">
          <p className="hint">Paste the output back with its envelope line.</p>
          <textarea value={pasteText} onChange={(e) => setPasteText(e.target.value)} rows={6}
            aria-label={`Pasted recovery output for ${commandsNode}`} spellCheck={false} />
          <button type="button" className="button" disabled={!pasteText.trim() || busyEvidence}
            onClick={() => void evidence(commandsNode, "recovery_paste", { text: pasteText })}>
            Send pasted output
          </button>
        </div>
      )}
    </section>
  ) : null;

  const accessBlock = report ? (
    <section className="cluster-recovery-access" aria-label="Node access">
      <span className="cluster-row-label">Node access</span>
      <table>
        <thead>
          <tr><th>Node</th><th>Database connection</th><th>SSH connection</th><th>Path to provider files over SSH</th><th>Use sudo -n</th></tr>
        </thead>
        <tbody>
          {report.nodes.map((node) => {
            const access = accessOf(node);
            const sshId = `${base}-ssh-${node.name}`;
            const sudoId = `${base}-sudo-${node.name}`;
            return (
              <tr key={node.name} data-node={node.name}>
                <th scope="row">{node.name}</th>
                <td>{access.db_connection || "None in this group"}</td>
                <td>{node.profile_id ? (
                  <Select id={sshId} label={`SSH connection for ${node.name}`}
                    value={access.ssh_connection_id || ""}
                    options={[["", "Not linked"], ...sshConnections.map((c): [string, string] => [c.id, c.name])]}
                    onChange={(value) => void saveAccess(node, { ...access, ssh_connection_id: value || null })} />
                ) : "None in this group"}</td>
                <td className="cluster-recovery-sftp">{access.sftp_state_dir && access.sftp_state_dir !== access.state_dir ? access.sftp_state_dir : ""}</td>
                <td>{node.profile_id ? (
                  <Checkbox id={sudoId} checked={access.sudo}
                    onChange={(on) => void saveAccess(node, { ...access, sudo: on })}>
                    Use sudo -n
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
      <span className="eyebrow">Recovery advisor</span>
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
            <Checkbox className="cluster-recovery-inventory" checked={report.inventory_complete} disabled={busyEvidence}
              onChange={(on) => void evidence(null, "inventory_complete", { facts: { complete: on } })}>
              These are all the nodes of this cluster
            </Checkbox>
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
      <div className="sheet-buttons">
        <button type="button" className="button" onClick={onClose}>Close</button>
      </div>
      {chooser && (
        <ModeChooser initial={mode} onClose={() => setChooser(null)}
          onChoose={(chosen, remember) => {
            setChooser(null);
            setSessionMode(chosen);
            if (remember) {
              markModeChosen();
              void setUiPreference("galera_host_commands", chosen).catch(() => {});
            }
            chooser.pending(chosen);
          }} />
      )}
      {review && report && (
        <ReviewSheet connection={connection} session={report.session} node={review.node} rowId={review.rowId}
          onClose={() => setReview(null)} onDone={(next) => adopt(next)} />
      )}
    </dialog>
  );
}
