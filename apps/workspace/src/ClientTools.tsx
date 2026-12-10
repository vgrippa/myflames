// Client tools: one dialog (Settings > Client tools…) and one block
// (UsedForServer) that show, for the server in use, which MySQL/MariaDB
// program runs each job (queries, dumps, restores, MySQL Shell), its version,
// where it came from and why (client-tools-1.0). The same helper line
// (clientToolsText.ts) appears everywhere; nothing else builds that text.
import { useEffect, useRef, useState, type Ref, type RefObject } from "react";
import {
  type ClientToolUse,
  type ClientTools,
  type ClientToolsEngine,
  type ClientToolsInstallation,
  type ClientToolsShell,
  type ClientToolsUsed,
  type ManagedShellJob,
  type ManagedShellStatus,
} from "./api";
import { chooseClientTools, clientTools, shellCancel, shellInstall, shellStatus } from "./clientToolsApi";
import { connectionLabel } from "./binding";
import { toolUseLine, type ToolLineServer } from "./clientToolsText";
import { useConnectionInUse } from "./connectionInUse";
import { ActionButton, errorText, Select, useFocusScope } from "./kit";
import { droppedFilePath } from "./filesApi";
import { Icon } from "./components";
import { CLIENT_HINT } from "./ClientMissing";
import { WINDOWS } from "./platform";
import "./client-missing.css";

const ROLE_LABELS: { role: "client" | "dump" | "load" | "shell" | "backup"; label: string }[] = [
  { role: "client", label: "Queries" },
  { role: "dump", label: "Dumps" },
  { role: "load", label: "Restores" },
  { role: "shell", label: "MySQL Shell" },
  { role: "backup", label: "Physical backup" },
];

const engineWord = (engine: ClientToolsEngine) => (engine === "mariadb" ? "MariaDB" : "MySQL");

/** Which programs run each job for the server in use: one line per role, a
 * warning line for a role with no program, notes below. Change… (when given)
 * opens the Client tools dialog. */
export function UsedForServer({
  used,
  server,
  onChange,
  changeRef,
  className = "",
}: {
  used: ClientToolsUsed;
  server?: ToolLineServer;
  onChange?: () => void;
  /** Focus returns here when the dialog Change… opens closes. */
  changeRef?: Ref<HTMLButtonElement>;
  className?: string;
}) {
  return (
    <div className={`client-tools-used ${className}`.trim()} data-client-tools-used>
      <dl className="client-tools-roles">
        {ROLE_LABELS.map(({ role, label }) => {
          const use: ClientToolUse | null = used[role];
          const missing = used.missing.find((m) => m.role === role);
          // Physical backup appears only when it has something to say.
          if (!use && !missing) return null;
          return (
            <div className="client-tools-role" data-role={role} key={role}>
              <dt>{label}</dt>
              <dd>
                {use ? (
                  <span
                    className={use.warning ? "client-tools-warning" : undefined}
                    title={use.path}
                  >
                    {toolUseLine(use, server).line}
                  </span>
                ) : (
                  <span className="client-tools-warning">{missing?.text}</span>
                )}
              </dd>
            </div>
          );
        })}
      </dl>
      {used.notes.map((note, i) => (
        <p className="hint client-tools-note" key={i}>{note}</p>
      ))}
      {onChange && (
        <button ref={changeRef} type="button" className="button small client-tools-change" onClick={onChange}>
          Change…
        </button>
      )}
    </div>
  );
}

type ClientAction = "read" | "detect" | "choose" | "read-server" | "";

/** Whole megabytes (decimal) of a byte count, for download sizes. */
const wholeMB = (bytes: number) => Math.round(bytes / 1e6);

const versionTuple = (text: string) => text.split(".").map((part) => parseInt(part, 10) || 0);

/** True when *version* is at least *pinned*, compared numerically. */
function versionAtLeast(version: string, pinned: string): boolean {
  const a = versionTuple(version);
  const b = versionTuple(pinned);
  for (let i = 0; i < Math.max(a.length, b.length); i++) {
    const d = (a[i] || 0) - (b[i] || 0);
    if (d) return d > 0;
  }
  return true;
}

const SHELL_POLL_MS = 500;
/** Stop stays disarmed this long so a double click on Get cannot stop the job. */
const SHELL_STOP_ARM_MS = 600;
/** With no progress for this long, the line says what it is waiting for. */
const SHELL_STALL_MS = 10_000;
const ORACLE_DOWNLOADS = "https://dev.mysql.com/downloads/shell/";

const shellRunning = (job: ManagedShellJob | null) =>
  !!job && (job.state === "downloading" || job.state === "verifying" || job.state === "installing");

/** The MySQL Shell section of the Client tools dialog: when no usable MySQL
 * Shell is on this computer, myflames can download the pinned Oracle build
 * into its own data folder (managed-shell-status-1.0; nothing is
 * redistributed). While the download runs, a 500 ms poll drives the progress
 * bar; Stop cancels it. */
export function ManagedShell({
  shells,
  onReady,
}: {
  /** The MySQL Shell copies the Client tools read found, newest first. */
  shells: ClientToolsShell[];
  /** The pinned copy landed: the caller re-reads the client tools. */
  onReady?: () => void;
}) {
  const [status, setStatus] = useState<ManagedShellStatus | null>(null);
  const [readError, setReadError] = useState("");
  const [cancelError, setCancelError] = useState("");
  const [pending, setPending] = useState<"" | "install" | "cancel">("");
  const [stoppingId, setStoppingId] = useState("");
  const [retryAfterCleanup, setRetryAfterCleanup] = useState(false);
  const [armed, setArmed] = useState(false);
  const [stalled, setStalled] = useState(false);
  const getButton = useRef<HTMLSpanElement>(null);
  const progress = useRef({ id: "", received: -1, at: 0 });
  const live = useRef(false);
  const latestRequest = useRef(0);
  const reading = useRef<number | null>(null);
  const action = useRef<"" | "install" | "cancel">("");
  const currentStatus = useRef<ManagedShellStatus | null>(null);
  const retiredJobs = useRef(new Set<string>());
  const stoppingJob = useRef("");
  const ready = useRef(onReady);
  ready.current = onReady;

  const job = status?.job ?? null;
  const running = shellRunning(job);
  const finishing = !!job?.cleaning || retryAfterCleanup;
  const polling = running || finishing;

  const isCurrent = (request: number) => live.current && request === latestRequest.current;

  function accept(reply: ManagedShellStatus, request: number): boolean {
    if (!isCurrent(request)) return false;
    const previous = currentStatus.current;
    const next = reply.job;
    // Requests are ordered at dispatch, not arrival. Also retire known job
    // ids so even a newer read cannot resurrect an earlier attempt.
    if (next && retiredJobs.current.has(next.id)) return false;
    if (previous?.job && next && previous.job.id !== next.id) {
      retiredJobs.current.add(previous.job.id);
    }
    currentStatus.current = reply;
    setReadError("");
    if (next?.state === "downloading") {
      if (next.id !== progress.current.id || next.received !== progress.current.received) {
        progress.current = { id: next.id, received: next.received, at: Date.now() };
      }
      setStalled(Date.now() - progress.current.at >= SHELL_STALL_MS);
    } else {
      setStalled(false);
    }
    if (!shellRunning(next) || previous?.job?.id !== next?.id) {
      stoppingJob.current = "";
      setStoppingId("");
      setCancelError("");
    }
    setStatus(reply);
    if (previous && next?.state === "done" &&
        (previous.job?.id !== next.id || previous.job.state !== "done")) {
      ready.current?.();
    } else if (previous && shellRunning(previous.job) && !shellRunning(next) && next && !next.cleaning) {
      window.setTimeout(() => getButton.current?.querySelector("button")?.focus(), 0);
    }
    return true;
  }

  function readStatus(showError = false) {
    // Do not let a poll supersede an action or accumulate slow status reads.
    // An action invalidates a prior read, allowing its own polling to proceed.
    if (!live.current || action.current || reading.current === latestRequest.current) return;
    const request = ++latestRequest.current;
    reading.current = request;
    shellStatus().then(
      (reply) => accept(reply, request),
      (e) => { if (showError && isCurrent(request)) setReadError(errorText(e)); },
    ).finally(() => {
      if (reading.current === request) reading.current = null;
    });
  }

  useEffect(() => {
    live.current = true;
    readStatus(true);
    return () => {
      live.current = false;
      ++latestRequest.current;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Poll active work and cleanup only. Closing the dialog unmounts the section.
  useEffect(() => {
    if (!polling) return;
    const timer = window.setInterval(() => readStatus(), SHELL_POLL_MS);
    return () => window.clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [polling]);

  // An idle open dialog can miss a job started in another window. Refresh once
  // on focus/visibility, without introducing an idle polling loop.
  useEffect(() => {
    const refresh = () => {
      if (document.visibilityState === "visible" && !action.current &&
          !shellRunning(currentStatus.current?.job ?? null) && !currentStatus.current?.job?.cleaning) {
        readStatus(true);
      }
    };
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", refresh);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Arm Stop 600 ms into the run; disarm when it ends.
  useEffect(() => {
    setArmed(false);
    if (!running) return;
    const timer = window.setTimeout(() => setArmed(true), SHELL_STOP_ARM_MS);
    return () => window.clearTimeout(timer);
  }, [running, job?.id]);

  async function start() {
    if (!live.current || action.current) return;
    action.current = "install";
    const request = ++latestRequest.current;
    setPending("install");
    try {
      const reply = await shellInstall();
      if (accept(reply, request)) setRetryAfterCleanup(!!reply.job?.cleaning);
    } catch (e) {
      if (isCurrent(request)) {
        setRetryAfterCleanup(false);
        setReadError(errorText(e));
      }
    } finally {
      if (isCurrent(request)) {
        action.current = "";
        setPending("");
      }
    }
  }

  // Keep the user's single click until the old worker releases its files.
  useEffect(() => {
    if (retryAfterCleanup && job && !job.cleaning) void start();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [retryAfterCleanup, job?.cleaning]);

  async function stop() {
    if (action.current || !job || !armed || stoppingJob.current === job.id) return;
    action.current = "cancel";
    stoppingJob.current = job.id;
    setStoppingId(job.id);
    const request = ++latestRequest.current;
    setPending("cancel");
    try {
      if (accept(await shellCancel(job.id), request)) setCancelError("");
    } catch (e) {
      if (isCurrent(request)) {
        stoppingJob.current = "";
        setStoppingId("");
        setCancelError(errorText(e));
      }
    } finally {
      if (isCurrent(request)) {
        action.current = "";
        setPending("");
      }
    }
  }

  const pinned = status?.pinned ?? null;
  const downloadsUrl = pinned?.downloads_url || ORACLE_DOWNLOADS;
  const found = shells.find((s) => s.version) ?? null;
  const usable = !!pinned && (!!status?.installed || shells.some((s) => versionAtLeast(s.version, pinned.version)));
  const tooOld = !!pinned && !usable && !!found;
  const stalledLine = stalled && job?.state === "downloading";
  const busyLabel = job?.state === "verifying" ? "Verifying…" : job?.state === "installing" ? "Installing…" : "Downloading…";

  return (
    <section className="client-tools-section managed-shell" data-shell-section>
      <div className="managed-shell-head">
        <strong>MySQL Shell</strong>
        <span className="managed-shell-actions">
          {!status?.supported && status && (
            <a href={downloadsUrl} target="_blank" rel="noopener noreferrer">Open Oracle downloads</a>
          )}
          {status?.supported && pinned && !running && !finishing && (!usable || job?.state === "cancelled" || job?.state === "failed") && (
            <span ref={getButton} className="managed-shell-get">
              <ActionButton
                primary
                busy={pending === "install"}
                busyLabel="Starting…"
                onClick={() => void start()}
              >
                {tooOld || job?.state === "failed" ? `Get MySQL Shell ${pinned.version}` : "Get MySQL Shell"}
              </ActionButton>
            </span>
          )}
          {running && !finishing && (
            <>
              <ActionButton primary busy busyLabel={busyLabel}>{busyLabel}</ActionButton>
              <button
                type="button"
                className="button small"
                disabled={!armed || stoppingId === job?.id}
                onClick={() => void stop()}
              >
                {stoppingId === job?.id ? "Stopping…" : "Stop"}
              </button>
            </>
          )}
        </span>
      </div>

      <div className="managed-shell-status" role="status" aria-live="polite">
        {finishing && <span>Finishing the last attempt…</span>}
        {running && !finishing && job && (
          <span className="managed-shell-progress">
            {job.state === "downloading" ? (
              <>
                <progress
                  max={100}
                  value={job.total ? Math.min(100, Math.round((100 * job.received) / job.total)) : 0}
                  aria-label="MySQL Shell download progress"
                />
                <span>
                  {stalledLine
                    ? "Still waiting for cdn.mysql.com."
                    : `Downloading MySQL Shell ${job.version} from Oracle: ${
                        job.total ? Math.min(100, Math.round((100 * job.received) / job.total)) : 0
                      }% (${wholeMB(job.received)} MB of ${wholeMB(job.total)} MB)`}
                </span>
              </>
            ) : (
              <>
                <progress aria-label="MySQL Shell install progress" />
                <span>
                  {job.state === "verifying"
                    ? "Checking the SHA-256 checksum and archive files…"
                    : `Checking MySQL Shell ${job.version} and moving it into place…`}
                </span>
              </>
            )}
          </span>
        )}
        {!running && !finishing && job?.state === "done" && <span>{`MySQL Shell ${job.version} is ready.`}</span>}
        {!running && !finishing && job?.state === "cancelled" && <span>Download stopped; nothing was installed.</span>}
        {!running && !job && usable && status?.installed && <span>{`MySQL Shell ${status.installed.version} is ready.`}</span>}
      </div>

      {!finishing && job?.state === "failed" && (
        <p className="form-error" role="alert">
          Could not install MySQL Shell: {job.error} Nothing was installed.{" "}
          <button type="button" className="button small" disabled={!!pending} onClick={() => void start()}>
            Try again
          </button>
        </p>
      )}
      {readError && <p className="form-error" role="alert">{readError}</p>}
      {cancelError && <p className="form-error" role="alert">{cancelError}</p>}

      {status && !status.supported && (
        <p className="hint">{status.unsupported_reason}</p>
      )}
      {status?.supported && pinned && !usable && !running && !finishing && job?.state !== "done" && (
        <>
          {tooOld && (
            <p className="hint">
              {`MySQL Shell ${found?.version} on this computer is older than ${pinned.version}, the version myflames works with.`}
            </p>
          )}
          <p className="hint">
            {`Downloads MySQL Shell ${pinned.version} (${wholeMB(pinned.size)} MB, about ${
              WINDOWS ? "750" : "650"
            } MB installed) from Oracle into myflames's data folder; not redistributed by myflames.`}{" "}
            <a href={pinned.license_url} target="_blank" rel="noopener noreferrer">GPLv2 license (Oracle)</a>
            {" · "}
            <a href={downloadsUrl} target="_blank" rel="noopener noreferrer">Oracle downloads</a>
          </p>
        </>
      )}
    </section>
  );
}

/** The path a select choice sends for an installation: its client program's
 * path, or "bundled" for the bundled installation. */
function choicePath(installation: ClientToolsInstallation): string {
  if (installation.bundled) return "bundled";
  const client = installation.programs[installation.engine === "mariadb" ? "mariadb" : "mysql"];
  return client?.path || installation.folder;
}

/** Settings > Client tools…: what the server in use runs through, the choice
 * per engine (Automatic, an installation, or a chosen file), everything found
 * on this computer, and Detect again. Every action answers in place. */
export function ClientToolsDialog({
  onClose,
  returnFocus,
  onChanged,
}: {
  onClose: () => void;
  returnFocus?: RefObject<HTMLElement | null>;
  /** A stored choice changed: the caller re-reads what depended on it. */
  onChanged?: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const fileEngine = useRef<ClientToolsEngine>("mysql");
  const connection = useConnectionInUse();
  const [answer, setAnswer] = useState<ClientTools | null>(null);
  const [busy, setBusy] = useState<ClientAction>("read");
  const [error, setError] = useState("");
  // Every read of the dialog stops with it (a write, a choice, is never aborted).
  const lifetime = useRef<AbortController | null>(null);
  // The action in flight, readable between renders: a second one waits for it,
  // and a re-read after a Shell install waits for it too, so it can never
  // overwrite the answer of a newer Read server version.
  const busyRef = useRef<ClientAction>("read");
  const reloadWaiting = useRef(false);
  // A Read server version (or Read again) finished: focus goes to the Used for
  // section, or back to the button when the read failed.
  const focusAfterRead = useRef(false);
  const usedSection = useRef<HTMLElement>(null);
  const readButton = useRef<HTMLButtonElement>(null);
  const [pathText, setPathText] = useState<Record<ClientToolsEngine, string>>({ mysql: "", mariadb: "" });
  // The desktop app resolves a chosen File to its on-disk path; a plain
  // browser cannot, so there the path is typed.
  const canPickFile =
    typeof window !== "undefined" &&
    typeof (window as unknown as { myflamesDesktop?: { pathForFile?: unknown } }).myflamesDesktop?.pathForFile ===
      "function";

  useFocusScope(dialog, {
    open: true,
    onClose,
    initialFocus: () => closeButton.current,
    returnFocus: () => returnFocus?.current ?? null,
  });

  useEffect(() => {
    const d = dialog.current;
    if (d && !d.open) d.showModal();
    const controller = new AbortController();
    lifetime.current = controller;
    clientTools(connection ?? undefined, false, controller.signal).then(
      (reply) => { if (!controller.signal.aborted) { setAnswer(reply); busyRef.current = ""; setBusy(""); } },
      (e) => { if (!controller.signal.aborted) { setError(errorText(e)); busyRef.current = ""; setBusy(""); } },
    );
    return () => controller.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  async function apply(
    action: Exclude<ClientAction, "">,
    run: (signal: AbortSignal | undefined) => Promise<ClientTools>,
    { quiet = false, abortable = true }: { quiet?: boolean; abortable?: boolean } = {},
  ) {
    if (busyRef.current) return;
    const signal = abortable ? lifetime.current?.signal : undefined;
    busyRef.current = action;
    setBusy(action);
    setError("");
    try {
      const reply = await run(signal);
      if (signal?.aborted) return;
      setAnswer(reply);
      if (action === "choose") onChanged?.();
    } catch (e) {
      if (signal?.aborted) return;
      if (!quiet) setError(errorText(e));
    } finally {
      if (!signal?.aborted) {
        if (action === "read-server") focusAfterRead.current = true;
        busyRef.current = "";
        setBusy("");
      }
    }
  }

  const detect = () => void apply("detect", (signal) => clientTools(connection ?? undefined, true, signal));
  // The only request that signs in to the server: a click on Read server
  // version or Read again. Opening the dialog, Detect again, a choice and a
  // Shell install never do.
  const readServer = () =>
    void apply("read-server", (signal) => clientTools(connection ?? undefined, false, signal, true));
  // A finished managed MySQL Shell install re-probes so the Found list and
  // the Used for section show the new copy; a failed re-read keeps the page.
  // It waits for an action in flight (and runs after it), so it cannot
  // overwrite a newer answer.
  const reloadNow = () =>
    void apply("detect", (signal) => clientTools(connection ?? undefined, true, signal), { quiet: true });
  const reload = () => {
    if (busyRef.current) reloadWaiting.current = true;
    else reloadNow();
  };
  useEffect(() => {
    if (busy) return;
    if (reloadWaiting.current) {
      reloadWaiting.current = false;
      reloadNow();
      return;
    }
    if (focusAfterRead.current) {
      focusAfterRead.current = false;
      (usedSection.current ?? readButton.current ?? closeButton.current)?.focus();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [busy]);
  const choose = (engine: ClientToolsEngine, path: string | null) =>
    void apply("choose", () => chooseClientTools(engine, path, connection ?? undefined), { abortable: false });

  function onFileChosen(files: FileList | null) {
    const file = files?.[0];
    if (fileInput.current) fileInput.current.value = "";
    if (!file) return;
    const path = droppedFilePath(file);
    if (!path) {
      setError("myflames could not read the file's path. Type the full path instead.");
      return;
    }
    choose(fileEngine.current, path);
  }

  function engineSection(engine: ClientToolsEngine) {
    const installations = (answer?.installations || []).filter((i) => i.engine === engine);
    const choice = answer?.choice[engine];
    const resolved = choice?.installation && installations.some((i) => i.key === choice.installation)
      ? choice.installation
      : "";
    const value = !choice || choice.path === null ? "auto" : resolved || "broken";
    const options: [string, string][] = [
      ["auto", "Automatic (best match for each server)"],
      ...installations.map((i): [string, string] => [i.key, `${i.version} · ${i.origin_label}`]),
      ...(value === "broken" ? [["broken", `${choice?.path} (no longer works)`] as [string, string]] : []),
    ];
    const selected = installations.find((i) => i.key === value);
    return (
      <section className="client-tools-section" key={engine} data-engine={engine}>
        <label className="field client-tools-engine-field">
          {engineWord(engine)} servers
          <Select
            label={`${engineWord(engine)} servers`}
            value={value}
            options={options}
            disabled={!!busy}
            onChange={(v) => {
              if (v === "auto") choose(engine, null);
              else if (v !== "broken") {
                const installation = installations.find((i) => i.key === v);
                if (installation) choose(engine, choicePath(installation));
              }
            }}
          />
        </label>
        {selected && <p className="hint client-tools-folder">{selected.folder}</p>}
        {choice?.error && <p className="form-error" role="alert">{choice.error}</p>}
        {canPickFile ? (
          <button
            type="button"
            className="button small"
            disabled={!!busy}
            onClick={() => { fileEngine.current = engine; fileInput.current?.click(); }}
          >
            {busy === "choose" ? "Checking…" : "Choose file…"}
          </button>
        ) : (
          <form
            className="client-path-form"
            onSubmit={(e) => {
              e.preventDefault();
              if (pathText[engine].trim()) choose(engine, pathText[engine].trim());
            }}
          >
            <label className="field client-path-field">
              Full path of the {engineWord(engine)} client
              <input
                value={pathText[engine]}
                spellCheck={false}
                autoCapitalize="off"
                placeholder={WINDOWS ? "C:\\Program Files\\MySQL\\bin\\mysql.exe" : engine === "mariadb" ? "/usr/local/bin/mariadb" : "/usr/local/bin/mysql"}
                onChange={(e) => setPathText((t) => ({ ...t, [engine]: e.target.value }))}
              />
            </label>
            <button type="submit" className="button" disabled={!!busy || !pathText[engine].trim()}>
              {busy === "choose" ? "Checking…" : "Use this path"}
            </button>
          </form>
        )}
      </section>
    );
  }

  const usedConnection = connection && answer?.used && answer.server ? connection : null;
  const noneFound = !!answer && !answer.installations.length;
  // A connection is in use but myflames has not read its server: the roles
  // are chosen without server facts until the user asks for the read.
  const notRead = !!connection && !usedConnection && answer?.server_read === "not-read" && !answer.server_error;
  const readServerStatus = !connection ? "" :
    busy === "read-server" ? `Reading the server version for ${connectionLabel(connection)}…` :
    answer?.server_read === "read" && answer.server ? `Read the server for ${connectionLabel(connection)}: version ${answer.server.version}.` :
    answer?.server_read === "read" && answer.server_error ? `Could not read the server for ${connectionLabel(connection)}. ${answer.server_error.error}` : "";
  const remembered = !!usedConnection && answer?.server_read === "remembered";
  const readServerButton = (label: string) => (
    <button
      ref={readButton}
      type="button"
      className="button small"
      disabled={!!busy}
      aria-busy={busy === "read-server"}
      data-read-again={label === "Read again" ? "" : undefined}
      onClick={readServer}
    >
      {busy === "read-server" ? (
        <>
          <span className="spinner" aria-hidden="true" />
          <span>Reading the server…</span>
        </>
      ) : (
        label
      )}
    </button>
  );

  return (
    <dialog
      ref={dialog}
      className="import-dialog client-dialog client-tools-dialog"
      aria-labelledby="client-dialog-title"
      onCancel={(e) => {
        e.preventDefault();
        onClose();
      }}
    >
      <div className="dialog-heading">
        <h2 id="client-dialog-title">Client tools</h2>
        <button
          ref={closeButton}
          type="button"
          className="icon-button"
          aria-label="Close dialog"
          onClick={onClose}
        >
          <Icon name="close" size={14} />
        </button>
      </div>

      <div className="client-dialog-body">
        {busy === "read" && !answer && (
          <p className="hint" role="status">Reading the client tools on this computer…</p>
        )}
        {/* Always mounted (a live region that mounts with its text is not read
            out): announces the Read server version click, its progress and result. */}
        <p className="account-sr" role="status" data-read-server-status>{readServerStatus}</p>
        {usedConnection && answer?.used && answer.server && (
          <section
            ref={usedSection}
            tabIndex={-1}
            className="client-tools-section client-tools-used"
            aria-label={`Used for ${connectionLabel(usedConnection)}`}
            data-server-source={answer.server_read}
          >
            <strong>Used for {connectionLabel(usedConnection)}</strong>
            <UsedForServer used={answer.used} server={answer.server} />
            {remembered && (
              <div className="client-tools-reread">
                <p className="hint">myflames read this server earlier. Read it again after an upgrade or a failover.</p>
                {readServerButton("Read again")}
              </div>
            )}
          </section>
        )}
        {/* One section for both states, so the button keeps its place (and
            focus) when a read fails: not read yet, or the read failed. */}
        {connection && !usedConnection && (notRead || !!answer?.server_error) && (
          <section
            className="client-tools-section"
            aria-label={`Server of ${connectionLabel(connection)}`}
            data-server-read={notRead ? "not-read" : "failed"}
          >
            <p className="hint">{notRead ? `myflames has not read the server for ${connectionLabel(connection)} yet.` : answer?.server_error?.error}</p>
            {readServerButton("Read server version")}
          </section>
        )}

        {engineSection("mysql")}
        {engineSection("mariadb")}
        <input
          ref={fileInput}
          type="file"
          hidden
          aria-label="Choose the mysql or mariadb client binary"
          onChange={(e) => onFileChosen(e.target.files)}
        />

        <section className="client-tools-section">
          <div className="client-detected-head">
            <strong>Found on this computer</strong>
            <button type="button" className="button small" disabled={!!busy} onClick={detect}>
              {busy === "detect" ? (
                <>
                  <span className="spinner" aria-hidden="true" />
                  <span>Detecting…</span>
                </>
              ) : (
                "Detect again"
              )}
            </button>
          </div>
          {noneFound && <p className="hint">No client tools found in the usual places.</p>}
          {noneFound && <p className="hint client-missing-hint">{CLIENT_HINT}</p>}
          {!!answer?.installations.length && (
            <table className="client-tools-table">
              <thead>
                <tr><th>Engine and version</th><th>From</th><th>Folder</th><th>Programs</th></tr>
              </thead>
              <tbody>
                {answer.installations.map((i) => (
                  <tr key={i.key} data-installation={i.key}>
                    <td>{engineWord(i.engine)} {i.version}</td>
                    <td>{i.origin_label}</td>
                    <td><code className="client-path" title={i.found_in}>{i.folder}</code></td>
                    <td>{Object.keys(i.programs).join(", ")}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {!!answer?.shells.length && (
            <ul className="client-tools-shells">
              {answer.shells.map((s) => (
                <li key={s.path} title={s.realpath || s.path}>
                  MySQL Shell {s.version} · {s.origin_label} <code className="client-path hint">{s.path}</code>
                </li>
              ))}
            </ul>
          )}
        </section>

        <ManagedShell shells={answer?.shells || []} onReady={reload} />

        {error && (
          <p className="form-error" role="alert">{error}</p>
        )}
      </div>

      <div className="dialog-actions">
        <div className="action-spacer" />
        <button type="button" className="text-button" onClick={onClose}>
          Close
        </button>
      </div>
    </dialog>
  );
}
