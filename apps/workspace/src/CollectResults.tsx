// Results rendering for Workload > OS and eBPF: the Host report (moved from
// Host.tsx, limited to the ticked OS sections) and eBPF recording results
// (moved from Recordings.tsx: flame graph, histogram, table, events, notes,
// and SQL context). Server and host text is rendered as text only.
import { useLayoutEffect, useMemo, useRef, useState } from "react";
import type { HealthDiagnostic } from "./api";
import { mount, type ChartHandle } from "./charts";
import { itemDurationSeconds } from "./collectState";
import { foldStacks, percent, seriesBins } from "./hostFold";
import type {
  CatalogEntry,
  CollectionItem,
  EventsResult,
  HistogramResult,
  HostDisk,
  HostFamily,
  HostReport,
  OsSection,
  RecordingContext,
  RecordingResult,
  StacksResult,
  TableResult,
} from "./hostTypes";
import { mostCalls, rangeText } from "./latencyHistogram";
import { bytes, count } from "./PerfShared";
import {
  DataTable,
  Disclosure,
  Fields,
  GroupedList,
  GroupedRow,
  InspectorSection,
  StatusPill,
  SummaryLine,
  isIdentifier,
  type Column,
  type InspectorContent,
  type Selection,
  type Tone,
} from "./kit";
import { MetricTile, TileGrid } from "./tiles";

// Match ebpf_catalog._MAX_TEXT_NOTES and its 400-character warning cap.
export const MAX_NOTES = 10;
export const MAX_NOTE_CHARS = 400;

const pct = (v: number | null | undefined, digits = 1) =>
  typeof v === "number" && Number.isFinite(v) ? `${v.toFixed(digits)}` : "—";
const rate = (v: number | null | undefined) =>
  typeof v === "number" && Number.isFinite(v) ? count(v) : "—";
const msText = (v: number | null | undefined) =>
  typeof v === "number" && Number.isFinite(v) ? `${v < 10 ? v.toFixed(1) : Math.round(v)} ms` : "—";

const clock = (iso: string | null | undefined) => {
  const t = iso ? Date.parse(iso) : NaN;
  return Number.isFinite(t) ? new Date(t).toLocaleTimeString() : "";
};

const errorText = (e: unknown, fallback: string) => (e instanceof Error && e.message ? e.message : fallback);

function diagnosticWords(x: HealthDiagnostic): string {
  switch (x.status) {
    case "ok": return "OK";
    case "watch": return "Watch";
    case "problem": return "Problem";
    case "unknown": return "Unknown";
    default: return "Info";
  }
}

function rank(status: string): number {
  return status === "problem" ? 0 : status === "watch" ? 1 : status === "unknown" ? 2 : status === "info" ? 3 : 4;
}

/** The inspector of one host diagnostic: verdict, rule, why, numbers, settings. */
export function diagnosticInspector(x: HealthDiagnostic, key: string): InspectorContent {
  return {
    key,
    title: x.title,
    meta: (
      <>
        <StatusPill tone={x.status} label={diagnosticWords(x)} />
        <span>{x.headline}</span>
      </>
    ),
    body: (
      <>
        <InspectorSection title="Verdict">
          <p>{x.verdict}</p>
        </InspectorSection>
        {x.recommendation && (x.status === "watch" || x.status === "problem") && (
          <InspectorSection title="What to do">
            <p>{x.recommendation.text}</p>
            <p className="hint">Caveat: {x.recommendation.caveat}</p>
          </InspectorSection>
        )}
        <InspectorSection title="Rule">
          <p>{x.rule}</p>
        </InspectorSection>
        <InspectorSection title="Why it matters">
          <p>{x.why}</p>
        </InspectorSection>
        {x.numbers.length > 0 && (
          <InspectorSection title="Numbers">
            <Fields
              label={`${x.title}: numbers`}
              rows={x.numbers.map((n) => [isIdentifier(n.label) ? <code>{n.label}</code> : n.label, n.text])}
            />
          </InspectorSection>
        )}
        {x.settings.length > 0 && (
          <InspectorSection title="Settings">
            <Fields label={`${x.title}: settings`} rows={x.settings.map((v) => [<code key="n">{v.name}</code>, v.display])} />
          </InspectorSection>
        )}
        {x.sources.length > 0 && <p className="hint">From {x.sources.join(", ")}</p>}
      </>
    ),
  };
}

function DiskTable({ disks }: { disks: HostDisk[] }) {
  const columns: Column<HostDisk>[] = [
    {
      key: "disk", flex: true, label: "Disk", sort: (d) => d.partition || d.device,
      render: (d) => (
        <span>
          <code>{d.partition || d.device}</code>
          {d.mount && <span className="hint"> {d.mount}</span>}
          {d.roles.length > 0 && <span className="hint"> · {d.roles.join(", ")}</span>}
        </span>
      ),
    },
    { key: "util", label: "Busy (%)", num: true, title: "Share of the window the disk had work queued. Lower is better.", sort: (d) => d.util_pct, render: (d) => pct(d.util_pct, 0) },
    { key: "rawait", label: "Read wait", num: true, title: "Average time a read took. Lower is better.", sort: (d) => d.read_await_ms, render: (d) => msText(d.read_await_ms) },
    { key: "wawait", label: "Write wait", num: true, title: "Average time a write took. Lower is better.", sort: (d) => d.write_await_ms, render: (d) => msText(d.write_await_ms) },
    { key: "read", label: "Read (KiB/s)", num: true, title: "Read throughput. Neither direction is better by itself.", sort: (d) => d.read_kib_per_s, render: (d) => rate(d.read_kib_per_s) },
    { key: "write", label: "Written (KiB/s)", num: true, title: "Write throughput. Neither direction is better by itself.", sort: (d) => d.write_kib_per_s, render: (d) => rate(d.write_kib_per_s) },
    { key: "free", label: "Free space", num: true, title: "Free bytes on the file system. Higher is better.", sort: (d) => d.free_bytes, render: (d) => bytes(d.free_bytes) },
  ];
  return (
    <DataTable
      id="host.disks"
      label="Disks"
      columns={columns}
      rows={disks}
      rowKey={(d) => d.partition || d.device}
      defaultSort={{ key: "util", dir: "desc" }}
      empty="No disk was read."
    />
  );
}

function ThreadTable({ report }: { report: HostReport }) {
  const columns: Column<HostReport["threads_by_name"][number]>[] = [
    { key: "name", flex: true, label: "Thread kind", sort: (t) => t.name, render: (t) => <code>{t.name}</code> },
    { key: "threads", label: "Threads", num: true, sort: (t) => t.threads, render: (t) => count(t.threads) },
    {
      key: "cpu", label: "CPU (% of one CPU)", num: true,
      title: "CPU time of every thread of this kind over the window. 100 is one full CPU. Lower is better.",
      sort: (t) => t.cpu_pct, render: (t) => pct(t.cpu_pct, 1),
    },
  ];
  return (
    <DataTable
      id="host.threads"
      label="mysqld threads by kind"
      columns={columns}
      rows={report.threads_by_name}
      rowKey={(t) => t.name}
      defaultSort={{ key: "cpu", dir: "desc" }}
      empty="No thread was read."
    />
  );
}

/** The Host report section (tiles, Checks, threads, disks, pressure, network,
 * What could not be read), limited to `sections` when provided. */
export function HostReportSection({
  host,
  family,
  sections,
  selection,
  idPrefix = "host",
}: {
  host: HostReport;
  family: HostFamily | null;
  sections?: readonly OsSection[];
  selection: Selection;
  idPrefix?: string;
}) {
  const [disclosed, setDisclosed] = useState(false);
  const pickedSections = sections && sections.length > 0 ? sections : host.sections;
  const has = (section: OsSection) => !pickedSections || pickedSections.length === 0 || pickedSections.includes(section);

  const diagnostics = [...(family?.diagnostics ?? [])];
  const cpuBusy = host.cpu.idle_pct === null ? null : Math.max(0, 100 - host.cpu.idle_pct);
  const swapMove = host.memory.swap_in_per_s !== null && host.memory.swap_out_per_s !== null
    ? host.memory.swap_in_per_s + host.memory.swap_out_per_s : null;
  const worstDisk = host.disks.reduce<HostDisk | null>(
    (w, d) => (d.util_pct !== null && (!w || (w.util_pct ?? -1) < d.util_pct) ? d : w),
    null,
  );
  const tone = (value: number | null, watch: number, problem: number): Tone | undefined =>
    value === null ? undefined : value >= problem ? "problem" : value >= watch ? "watch" : undefined;

  const unreadable = host.unreadable ?? [];
  const summaryTone: Tone | undefined = family ? family.status : undefined;
  const summaryText = `${host.host.hostname || "Host"} over ${Math.round(host.interval_s)} s, read at ${new Date(host.read_at).toLocaleTimeString()}. ${diagnostics.length ? `${diagnostics.filter((d) => d.status === "problem").length} problems, ${diagnostics.filter((d) => d.status === "watch").length} to watch.` : ""}`;

  const showTiles = has("cpu") || has("memory") || has("disks");

  return (
    <div className="host-report" data-host-report>
      <SummaryLine
        tone={summaryTone}
        toneLabel={family ? diagnosticWords({ status: family.status } as HealthDiagnostic) : undefined}
        notes={host.notes.length ? host.notes : undefined}
      >
        {summaryText}
      </SummaryLine>
      {showTiles && (
        <TileGrid label="Host numbers">
          {has("cpu") && (
            <MetricTile rowKey="tile:cpu" label="CPU busy" value={pct(cpuBusy, 0)} unit="%" tone={tone(cpuBusy, 70, 90)}
              compare="Lower is better" attrs={{ "data-metric": "cpu" }} />
          )}
          {has("cpu") && (
            <MetricTile rowKey="tile:iowait" label="Waiting for disk" value={pct(host.cpu.iowait_pct)} unit="%" tone={tone(host.cpu.iowait_pct, 10, 25)}
              compare="Lower is better" attrs={{ "data-metric": "iowait" }} />
          )}
          {has("memory") && (
            <MetricTile rowKey="tile:memory" label="Memory available" value={bytes(host.memory.available_bytes)}
              compare="Higher is better" attrs={{ "data-metric": "memory" }} />
          )}
          {has("memory") && (
            <MetricTile rowKey="tile:swap" label="Swap traffic" value={rate(swapMove)} unit="pages/s" tone={swapMove !== null && swapMove > 0 ? "watch" : undefined}
              compare="Lower is better" attrs={{ "data-metric": "swap" }} />
          )}
          {has("memory") && (
            <MetricTile rowKey="tile:rss" label="mysqld memory" value={bytes(host.mysqld ? (host.mysqld.rss_anon_bytes ?? 0) + (host.mysqld.rss_file_bytes ?? 0) : null)}
              compare="Lower leaves more room" attrs={{ "data-metric": "rss" }} />
          )}
          {has("disks") && (
            <MetricTile rowKey="tile:disk" label={worstDisk ? `Busiest disk (${worstDisk.partition || worstDisk.device})` : "Busiest disk"} value={pct(worstDisk?.util_pct ?? null, 0)} unit="%"
              tone={tone(worstDisk?.util_pct ?? null, 70, 95)} compare="Lower is better" attrs={{ "data-metric": "disk" }} />
          )}
        </TileGrid>
      )}
      {diagnostics.length > 0 && (
        <GroupedList id={`${idPrefix}-checks-h`} title="Checks" className="host-checks">
          {[...diagnostics].sort((a, b) => rank(a.status) - rank(b.status)).map((x) => (
            <GroupedRow
              key={x.key}
              rowKey={`diag:${x.key}`}
              selection={selection}
              tone={x.status}
              toneLabel={diagnosticWords(x)}
              label={x.title}
              value={<span title={x.headline}>{x.headline}</span>}
              attrs={{ "data-diagnostic": x.key }}
              wrap
            />
          ))}
        </GroupedList>
      )}
      {has("threads") && (
        <section className="host-section" aria-labelledby={`${idPrefix}-threads-h`}>
          <h4 id={`${idPrefix}-threads-h`}>mysqld threads by kind</h4>
          <p className="hint">CPU over the window; 100% is one full CPU (lower is better).{host.mysqld?.threads_truncated ? " Only the first 4,096 threads were read." : ""}</p>
          <ThreadTable report={host} />
        </section>
      )}
      {has("disks") && (
        <section className="host-section" aria-labelledby={`${idPrefix}-disks-h`}>
          <h4 id={`${idPrefix}-disks-h`}>Disks</h4>
          <p className="hint">Database, redo, binary, and temporary files. Busy and wait: lower; free space: higher.</p>
          <DiskTable disks={host.disks} />
        </section>
      )}
      {has("pressure") && (
        <section className="host-section" aria-labelledby={`${idPrefix}-pressure-h`}>
          <h4 id={`${idPrefix}-pressure-h`}>Pressure</h4>
          <p className="hint">Resource stall time (PSI); lower is better, 0 means no stall.</p>
          <Fields
            label="Pressure"
            rows={(["cpu", "memory", "io"] as const).map((k) => {
              const p = host.pressure[k];
              return [
                k === "io" ? "I/O" : k === "cpu" ? "CPU" : "Memory",
                p ? `some ${pct(p.some_pct)}%${p.full_pct === null || p.full_pct === undefined ? "" : `, full ${pct(p.full_pct)}%`}` : "Not available",
              ];
            })}
          />
        </section>
      )}
      {has("network") && (
        <section className="host-section" aria-labelledby={`${idPrefix}-network-h`}>
          <h4 id={`${idPrefix}-network-h`}>Network</h4>
          <p className="hint">Listen queue overflows, drops, and retransmitted segments (lower is better, 0 is healthy).</p>
          <Fields
            label="Network"
            rows={[
              ["Listen queue overflows", rate(host.network.listen_overflows)],
              ["Listen queue drops", rate(host.network.listen_drops)],
              ["Retransmitted segments", `${rate(host.network.retrans_segs_per_s)}/s (${pct(host.network.retrans_pct, 2)}% of sent)`],
            ]}
          />
        </section>
      )}
      <Disclosure title="What could not be read" open={disclosed} onToggle={setDisclosed}>
        {unreadable.length === 0 ? (
          <p className="hint">Every file was read.</p>
        ) : (
          <ul className="host-unreadable">
            {unreadable.map((u) => (
              <li key={u.path}><code>{u.path}</code> ({u.reason})</li>
            ))}
          </ul>
        )}
      </Disclosure>
    </div>
  );
}

/** The sentence under a finished collection about its SQL context. Server-derived:
 * read every field as optional and never throw on a missing or malformed one. */
export function contextNote(
  context: RecordingContext | null | undefined,
  startedAt?: string | null,
  finishedAt?: string | null,
): { text: string; title?: string; link: boolean } {
  if (!context || typeof context !== "object") return { text: "", link: false };
  if (context.state === "unavailable") {
    const reason = typeof context.reason === "string" && context.reason ? context.reason : "SQL context could not be sampled.";
    return { text: `No SQL context for this collection. ${reason}`, link: false };
  }
  const top = context.top && typeof context.top === "object" ? context.top : null;
  // Rows are digests present in both samples; a zero delta is not a change.
  const statements = Array.isArray(top?.statements)
    ? top.statements.filter((s) => !!s && typeof s === "object" && (Number(s.count) > 0 || Number(s.total_ms) > 0)).length
    : null;
  const waits = context.waits && typeof context.waits === "object" ? context.waits : null;
  const waitsWindow = waits?.window && typeof waits.window === "object" ? waits.window : null;
  const from = clock(startedAt);
  const to = clock(finishedAt);
  const span = from && to ? ` (${from} to ${to})` : "";
  const parts: string[] = [];
  if (top?.state === "reset") parts.push("Top statements could not be compared because the server's counters were reset");
  else if (top?.state === "unknown" || statements === null) parts.push("Top statements could not be compared because the two samples are not from the same running server");
  else parts.push(`${statements} top ${statements === 1 ? "statement" : "statements"} changed`);
  if (!waitsWindow) {
    parts.push("no wait events were compared");
  } else if (waitsWindow.status === "reset") {
    parts.push("wait events could not be compared because the server's wait counters were reset");
  } else if (waitsWindow.status === "restarted") {
    parts.push("wait events could not be compared because the server restarted");
  } else if (waitsWindow.status !== "ok") {
    parts.push("wait events could not be compared");
  } else if (Array.isArray(waitsWindow.events)) {
    const more = typeof waitsWindow.more === "number" && Number.isFinite(waitsWindow.more) && waitsWindow.more > 0
      ? Math.floor(waitsWindow.more) : 0;
    const untimed = Array.isArray(waitsWindow.untimed) ? waitsWindow.untimed.length : 0;
    const events = waitsWindow.events.length + more + untimed;
    parts.push(`${events} wait ${events === 1 ? "event" : "events"} changed`);
  } else {
    parts.push("no wait events were compared");
  }
  const note = typeof top?.note === "string" ? top.note.slice(0, 300) : "";
  return { text: `Over the same window${span}: ${parts.join("; ")}.`, title: note || undefined, link: true };
}

/** The flame graph of a stacks result, drawn by the shared chart runtime. */
function FlameChart({ result, durationS, title }: { result: StacksResult; durationS: number; title: string }) {
  const host = useRef<HTMLDivElement>(null);
  const data = useMemo(() => foldStacks(result, durationS, title), [result, durationS, title]);
  const [failed, setFailed] = useState("");
  useLayoutEffect(() => {
    const element = host.current;
    if (!element) return;
    let chart: ChartHandle | null = null;
    let timer = 0;
    const draw = () => {
      chart?.destroy();
      element.replaceChildren();
      const width = Math.max(720, Math.floor(element.clientWidth) || 1200);
      try {
        setFailed("");
        chart = mount(element, data, { view: "flamegraph", width, bridge: false, options: { workspace: true } });
      } catch (e) {
        setFailed(errorText(e, "The chart could not be drawn."));
      }
    };
    draw();
    const observer = new ResizeObserver(() => {
      window.clearTimeout(timer);
      timer = window.setTimeout(() => {
        if (Math.abs((element.clientWidth || 0) - lastWidth.current) > 24) { lastWidth.current = element.clientWidth; draw(); }
      }, 150);
    });
    const lastWidth = { current: element.clientWidth };
    observer.observe(element);
    return () => {
      window.clearTimeout(timer);
      observer.disconnect();
      chart?.destroy();
    };
  }, [data]);
  return (
    <>
      {failed && <p className="form-error" role="alert">{failed}</p>}
      <div ref={host} className="rec-chart" data-chart="flamegraph" />
    </>
  );
}

function Histogram({ result }: { result: HistogramResult }) {
  return (
    <div className="rec-hist-series">
      {result.series.map((series) => {
        const bins = seriesBins(series, result.unit);
        const peak = bins.reduce((m, b) => Math.max(m, b.count), 0);
        const most = mostCalls(bins, series.count);
        const unit = result.unit === "us" ? "µs" : result.unit;
        return (
          <section key={series.label} className="rec-hist" data-series={series.label}>
            <h4>{series.label}</h4>
            <p>
              {series.count.toLocaleString()} calls.{" "}
              {most ? `Most took ${rangeText(most.low_ms, most.high_ms)}. ` : ""}
              {series.p50 !== null && series.p95 !== null && series.p99 !== null
                ? `Median ${series.p50} ${unit}, 95th percentile ${series.p95} ${unit}, 99th ${series.p99} ${unit}${series.estimated ? " (estimates from doubling buckets)" : ""}.`
                : ""}
            </p>
            {bins.map((b) => (
              <div key={b.index} className="rec-hist-row" data-empty={b.count === 0 ? "true" : undefined}>
                <span className="rec-hist-label">{rangeText(b.low_ms, b.high_ms)}</span>
                <span className="rec-hist-bar" style={{ width: `${peak ? Math.max(0.5, (b.count / peak) * 100) : 0}%` }} role="img"
                  aria-label={`${b.count} calls from ${rangeText(b.low_ms, b.high_ms)}`} />
                <span className="rec-hist-count">{b.count.toLocaleString()}</span>
              </div>
            ))}
          </section>
        );
      })}
      <p className="hint">Bars run from fast at the top to slow at the bottom, on a time axis that doubles at each step. A recording with fewer slow calls is better.</p>
    </div>
  );
}

function ResultTable({ result }: { result: TableResult }) {
  type Row = Record<string, string | number | null>;
  const columns: Column<Row>[] = result.columns.map((c, i) => ({
    key: c.key,
    label: c.unit ? `${c.label} (${c.unit})` : c.label,
    flex: i === 0,
    num: result.rows.some((r) => typeof r[c.key] === "number"),
    sort: (r: Row) => r[c.key] ?? null,
    render: (r: Row) => (r[c.key] === null || r[c.key] === undefined ? "—" : String(r[c.key])),
  }));
  return (
    <>
      <DataTable label="Recording result" columns={columns} rows={result.rows} rowKey={(r) => JSON.stringify(r)} empty="The recording saw nothing." />
      <p className="hint">Time columns: lower is better. Count columns show how often something happened; they are not good or bad by themselves.</p>
    </>
  );
}

// Event names from ebpf_catalog._parse_fault_oom_line; anything else shows as sent.
const EVENT_LABELS: Record<string, string> = {
  major_fault: "Major page fault",
  oom_kill: "OOM kill of a mysqld thread",
  oom_unclassified: "OOM kill of another process",
};
const FIELD_LABELS: Record<string, string> = { event: "Event", thread: "Thread kind", comm: "Thread name", tid: "Thread ID", count: "Count" };
const eventText = (k: string, v: string | number | null | undefined) =>
  v === null || v === undefined ? "—" : k === "event" && typeof v === "string" && EVENT_LABELS[v] ? EVENT_LABELS[v] : String(v);

function ResultEvents({ result }: { result: EventsResult }) {
  const keys = Array.from(new Set(result.events.flatMap((e) => Object.keys(e.fields))));
  type Row = { at_s: number; fields: Record<string, string | number | null> };
  const columns: Column<Row>[] = [
    { key: "at", label: "At (s)", num: true, sort: (r) => r.at_s, render: (r) => r.at_s.toFixed(3) },
    ...keys.map((k) => ({ key: `f:${k}`, label: FIELD_LABELS[k] || k, render: (r: Row) => eventText(k, r.fields[k]) })),
  ];
  const summary = result.fault_summary || [];
  type FaultRow = (typeof summary)[number];
  const faultColumns: Column<FaultRow>[] = [
    { key: "thread", label: "Thread kind", flex: true, sort: (r) => r.thread, render: (r) => r.thread || "—" },
    { key: "comm", label: "Thread name", sort: (r) => r.comm, render: (r) => r.comm || "—" },
    { key: "tid", label: "Thread ID", num: true, sort: (r) => r.tid, render: (r) => (r.tid === null ? "—" : String(r.tid)) },
    { key: "count", label: "Major faults", num: true, sort: (r) => r.count, render: (r) => r.count.toLocaleString() },
  ];
  return (
    <>
      {result.fault_summary && (
        <section className="rec-fault-summary" aria-label="Major page faults over the recording">
          <h4>Major page faults over the whole recording</h4>
          <DataTable
            label="Major page faults"
            columns={faultColumns}
            rows={summary}
            rowKey={(r) => `${r.tid ?? ""}:${r.comm}`}
            empty="No thread of the server had a major page fault."
          />
          <p className="hint">Each major fault waited for a read from disk. Counts cover the whole recording; fewer is better.</p>
        </section>
      )}
      <DataTable
        label="Recording events"
        columns={columns}
        rows={result.events}
        rowKey={(r) => `${r.at_s}:${JSON.stringify(r.fields)}`}
        empty="No event was recorded."
      />
      <p className="hint">Each row is one event in time order. Fewer events is better.{result.dropped > 0 ? ` ${result.dropped.toLocaleString()} rows were dropped because there were too many.` : ""}</p>
    </>
  );
}

/** One recording item's parsed result and capped notes. "over N s" uses the
 * item's own started_at and ended_at. */
export function RecordingResultView({
  item,
  result,
  entry,
}: {
  item: CollectionItem;
  result: RecordingResult | null;
  entry: CatalogEntry | undefined;
}) {
  const title = entry?.title || item.catalog_id;
  const durationS = itemDurationSeconds(item);
  if (!result) return <p className="hint">This recording has no result.</p>;
  if ("error" in result) return <p className="form-error" role="alert">{result.error}</p>;
  const notes = result.notes && result.notes.length > 0 ? (
    <section className="rec-notes" aria-label="Notes">
      <h4>Notes</h4>
      <ul>
        {result.notes.slice(0, MAX_NOTES).map((note, index) => (
          <li key={index}>{Array.from(note).slice(0, MAX_NOTE_CHARS).join("")}</li>
        ))}
      </ul>
    </section>
  ) : null;
  switch (result.kind) {
    case "stacks":
      return (
        <div className="rec-result" data-result-item={item.catalog_id} data-kind="stacks">
          <p>
            {result.total.toLocaleString()} samples over {durationS} s. {result.truncated ? "Only the heaviest stacks are kept. " : ""}
            {result.early_stop_note || (result.early_stop_ratio > 0 ? `${percent(result.early_stop_ratio)} of samples stop early.` : "")}
          </p>
          <FlameChart result={result} durationS={durationS || 30} title={title} />
          <p className="hint" data-direction="flamegraph">
            Wider means more samples, so more CPU time spent there: a wide frame near the top is where the time goes, and narrower is better. Hot color marks frames with more time of their own.
            Times are each frame's share of the {durationS} s recording, so they are estimates; the tooltip gives the sample counts. Click a frame to zoom.
          </p>
          {notes}
        </div>
      );
    case "histogram":
      return (
        <div className="rec-result" data-result-item={item.catalog_id} data-kind="histogram">
          <Histogram result={result} />
          {notes}
        </div>
      );
    case "table":
      return (
        <div className="rec-result" data-result-item={item.catalog_id} data-kind="table">
          <ResultTable result={result} />
          {notes}
        </div>
      );
    case "events":
      return (
        <div className="rec-result" data-result-item={item.catalog_id} data-kind="events">
          <ResultEvents result={result} />
          {notes}
        </div>
      );
  }
}
