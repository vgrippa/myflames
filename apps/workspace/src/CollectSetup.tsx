// Checklist for Workload > OS and eBPF: two fieldsets (OS statistics and eBPF
// recordings), readiness facts and copyable setup lines (install, sudoers,
// env_keep Defaults), and the collapsed one-line summary once results exist.
import { Commands } from "./Commands";
import {
  OS_SECTION_LIST,
  formatMaxDuration,
  optionLabel,
  optionValue,
  osAllState,
  recordingMaxSeconds,
  recordingsAllState,
  visibleOptions,
  type CollectDraft,
} from "./collectState";
import type { CatalogEntry, OsSection, TraceReadiness } from "./hostTypes";
import { Checkbox, FactStrip, NumberField, Pill } from "./kit";

const OVERHEAD_WORDS = { low: "Low overhead", medium: "Medium overhead", high: "High overhead" } as const;

export function CollectSetup({
  draft,
  catalog,
  readiness,
  connectionPort,
  locked,
  collapsed,
  summaryLabel,
  summaryText,
  checkingHost,
  checkDisabled,
  onExpand,
  onToggleAllOs,
  onToggleOs,
  onToggleAllRecordings,
  onToggleRecording,
  onOptionChange,
  onCheckHost,
}: {
  draft: CollectDraft;
  catalog: readonly CatalogEntry[];
  readiness: TraceReadiness | null;
  connectionPort?: number | null;
  /** True while planning, collecting, or stopping: disables every setup control. */
  locked: boolean;
  /** Collapsed from Start until the user opens the checklist again. */
  collapsed: boolean;
  summaryLabel: string;
  /** The running collection's own parts, or the ticks the next Start uses. */
  summaryText: string;
  checkingHost: boolean;
  checkDisabled: boolean;
  onExpand: () => void;
  onToggleAllOs: () => void;
  onToggleOs: (section: OsSection) => void;
  onToggleAllRecordings: () => void;
  onToggleRecording: (id: string) => void;
  onOptionChange: (id: string, name: string, value: number | boolean) => void;
  onCheckHost: () => void;
}) {
  if (collapsed) {
    return (
      <div className="collect-setup-summary" data-setup-summary>
        <span title={summaryText}>
          <strong>{summaryLabel}:</strong> {summaryText}
        </span>
        <button type="button" className="button" data-action="change-setup" disabled={locked} onClick={onExpand}>
          Change
        </button>
      </div>
    );
  }

  const osState = osAllState(draft.os);
  const recState = recordingsAllState(draft.recordings, catalog);
  const bt = readiness?.ebpf?.bpftrace;
  const sudo = readiness?.ebpf?.sudo;

  return (
    <div className="collect-setup" data-collect-setup>
      <fieldset className="collect-group" data-group="os" disabled={locked}>
        <legend>OS statistics</legend>
        <div className="collect-group-head">
          <Checkbox
            checked={osState === "all"}
            indeterminate={osState === "some"}
            disabled={locked}
            onChange={() => onToggleAllOs()}
            aria-label="All OS statistics"
          >
            All
          </Checkbox>
          <span className="hint">Reads files only. Needs no sudo and installs nothing.</span>
        </div>
        <div className="collect-os-grid">
          {OS_SECTION_LIST.map((section) => (
            <div key={section.id} data-os-section={section.id}>
              <Checkbox
                checked={draft.os.includes(section.id)}
                disabled={locked}
                onChange={() => onToggleOs(section.id)}
              >
                {section.label}
              </Checkbox>
            </div>
          ))}
        </div>
      </fieldset>

      <fieldset className="collect-group" data-group="recordings" disabled={locked}>
        <legend>eBPF recordings</legend>
        <div className="collect-readiness">
          {readiness?.ebpf ? (
            <>
              <div className="collect-readiness-bar">
                <FactStrip
                  label="Recording readiness"
                  facts={[
                    ["bpftrace", bt?.path ? `${bt.version || "unknown version"} (${bt.path})` : "Not installed"],
                    ["Sudo", readiness.ebpf.root_login ? "Root login (root-equivalent)" : sudo?.status === "allowed" ? "Allowed for bpftrace" : sudo?.status || "Unknown"],
                    ["BTF", readiness.ebpf.btf === null ? "Unknown" : readiness.ebpf.btf ? "Present" : "Missing"],
                    ["Lockdown", readiness.ebpf.lockdown || "Unknown"],
                  ]}
                />
                <button
                  type="button"
                  className="button"
                  data-action="check-host"
                  disabled={locked || checkDisabled || checkingHost}
                  onClick={onCheckHost}
                >
                  {checkingHost ? "Checking host..." : "Check this host"}
                </button>
              </div>
              {!bt?.path && readiness.ebpf.install_command && (
                <div className="collect-help" data-recordings-install>
                  <p>bpftrace is not installed on the host. Run this on the host as an administrator. myflames never installs anything.</p>
                  <Commands text={readiness.ebpf.install_command} label="Install command for bpftrace" />
                </div>
              )}
              {sudo && sudo.status !== "allowed" && !readiness.ebpf.root_login && (
                <div className="collect-help" data-recordings-sudo>
                  <p>{sudo.detail || "Passwordless sudo for bpftrace is not set up."}</p>
                  {sudo.sudoers_line && <Commands text={sudo.sudoers_line} label="sudoers line for bpftrace" />}
                </div>
              )}
              {sudo && sudo.status === "allowed" && !readiness.ebpf.root_login && (sudo.env_keep === "missing" || sudo.env_keep === "unknown") && (
                <div className="collect-help" data-recordings-env-keep>
                  <p>{sudo.detail || "sudoers does not confirm env_keep for bpftrace."} Add this line with visudo, then check the host again; stack recordings need it on this bpftrace version.</p>
                  {sudo.defaults_line && <Commands text={sudo.defaults_line} label="sudoers Defaults line for bpftrace" />}
                </div>
              )}
              {readiness.ebpf.root_login && (
                <p className="hint">This SSH login is root, so a recording runs with full root rights on the host.</p>
              )}
            </>
          ) : (
            <div className="collect-readiness-bar" data-readiness-pending>
              <span className="hint">bpftrace and sudo are checked when you press Start.</span>
              <button
                type="button"
                className="button"
                data-action="check-host"
                disabled={locked || checkDisabled || checkingHost}
                onClick={onCheckHost}
              >
                {checkingHost ? "Checking host..." : "Check this host"}
              </button>
            </div>
          )}
        </div>

        <div className="collect-group-head">
          <Checkbox
            checked={recState === "all"}
            indeterminate={recState === "some"}
            disabled={locked || catalog.length === 0}
            onChange={() => onToggleAllRecordings()}
            aria-label="All eBPF recordings"
          >
            All
          </Checkbox>
          <span className="hint">Overhead is how much a recording slows mysqld while it runs. Lower is better.</span>
        </div>

        {catalog.length === 0 ? (
          <p className="hint">No recordings listed yet.</p>
        ) : (
          <ul className="collect-rec-list">
            {catalog.map((entry) => {
              const ticked = draft.recordings.includes(entry.id);
              const unavailable = entry.enabled === false;
              const opts = visibleOptions(entry);
              return (
                <li
                  key={entry.id}
                  className="collect-rec-row"
                  data-catalog={entry.id}
                  data-enabled={unavailable ? "false" : "true"}
                >
                  <div className="collect-rec-main">
                    <Checkbox
                      checked={ticked}
                      disabled={locked || unavailable}
                      onChange={() => onToggleRecording(entry.id)}
                    >
                      <span className="collect-rec-title">{entry.title}</span>
                      <span className="hint collect-rec-question">{entry.question}</span>
                    </Checkbox>
                    <div className="collect-rec-meta">
                      <Pill tone={entry.overhead === "high" ? "danger" : entry.overhead === "medium" ? "warn" : "ok"}>
                        {OVERHEAD_WORDS[entry.overhead]}
                      </Pill>
                      <span className="hint collect-rec-max">{formatMaxDuration(recordingMaxSeconds(entry))}</span>
                    </div>
                  </div>
                  {unavailable && (
                    <p className="hint collect-rec-why" data-why>
                      {entry.why_not || "Not available on this host."}
                    </p>
                  )}
                  {ticked && !unavailable && entry.scope && (
                    <p className="hint collect-rec-why" data-scope>{entry.scope}</p>
                  )}
                  {ticked && !unavailable && opts.length > 0 && (
                    <div className="collect-rec-options">
                      {opts.map(([name, spec]) => {
                        const val = optionValue(entry, name, draft.options, connectionPort);
                        if ("type" in spec) {
                          return (
                            <Checkbox
                              key={name}
                              checked={val === true}
                              disabled={locked}
                              onChange={(v) => onOptionChange(entry.id, name, v)}
                            >
                              {optionLabel(name)}
                            </Checkbox>
                          );
                        }
                        return (
                          <label key={name} className="collect-rec-field">
                            <span>{optionLabel(name)}</span>
                            <NumberField
                              label={`${entry.title}: ${optionLabel(name)}`}
                              value={typeof val === "number" && Number.isFinite(val) ? String(val) : ""}
                              min={spec.min}
                              max={spec.max}
                              unit={name === "min_ms" ? "ms" : undefined}
                              disabled={locked}
                              onChange={(t) => onOptionChange(entry.id, name, t === "" ? NaN : Math.trunc(Number(t)))}
                            />
                          </label>
                        );
                      })}
                    </div>
                  )}
                </li>
              );
            })}
          </ul>
        )}
      </fieldset>
    </div>
  );
}
