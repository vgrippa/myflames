// Workload > OS and eBPF: pick OS statistics and eBPF recordings, press Start,
// watch live trends and recording progress, press Stop, and read the results on
// the same page. Keeps running collections alive across view and place switches
// (mounted in Server.tsx keptViews). SSH opens only when Start or Check this
// host is pressed.
import { Component, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type PropsWithChildren } from "react";
import {
  ApiError,
  traceDelete,
  traceGet,
  traceList,
  tracePlan,
  traceReadiness,
  traceResult,
  traceRun,
  traceSave,
  traceStop,
  type Connection,
} from "./api";
import { connectionKey, useConnectionReads, type Bound } from "./binding";
import { CollectSetup } from "./CollectSetup";
import {
  HostReportSection,
  MAX_NOTE_CHARS,
  RecordingResultView,
  diagnosticInspector,
} from "./CollectResults";
import {
  INTERVAL_OPTIONS,
  LIMIT_OPTIONS,
  OS_SECTION_LABELS,
  buildPlanRequest,
  collectionDurationSeconds,
  collectionStatus,
  contextNote,
  defaultDraft,
  formatClockDuration,
  formatMaxDuration,
  isActiveCollection,
  isTerminalCollection,
  itemDurationSeconds,
  collectionCursor,
  reconcileCollectionList,
  rankDisks,
  mergeCollection,
  newestFirst,
  pruneDisabledRecordings,
  collectionSelection,
  selectionSummary,
  startBlocker,
  toggleAllOs,
  toggleAllRecordings,
  toggleOsSection,
  toggleRecording,
  whenLabel,
  type CollectDraft,
} from "./collectState";
import { Commands } from "./Commands";
import { Icon } from "./components";
import { linkGate, useHostLink } from "./hostLink";
import type {
  CatalogEntry,
  CollectionItem,
  CollectionView,
  HostResponse,
  OsSection,
  RecordingItemState,
  RecordingResult,
  SeriesPoint,
  TracePlan,
  TraceReadiness,
} from "./hostTypes";
import {
  ConfirmSheet,
  Disclosure,
  Pill,
  PrerequisiteGate,
  Select,
  StatusPill,
  ViewLayout,
  ViewStatus,
  type InspectorContent,
  type Selection,
  type Tone,
} from "./kit";
import { bytes } from "./PerfShared";
import { TimeChart, type TimeSeries } from "./TimeChart";
import { useViewOnScreen } from "./viewOnScreen";

const POLL_MS = 2000;
const TICK_MS = 1000;
const LAST_READING = "last-reading";

const OVERHEAD_WORDS = { low: "Low overhead", medium: "Medium overhead", high: "High overhead" } as const;
const ITEM_WORDS: Record<RecordingItemState, string> = {
  planned: "Waiting",
  running: "Recording",
  resolving: "Resolving names",
  done: "Done",
  failed: "Failed",
  cancelled: "Cancelled",
};
const ITEM_TONE: Record<RecordingItemState, Tone> = {
  planned: "info",
  running: "info",
  resolving: "info",
  done: "ok",
  failed: "problem",
  cancelled: "unknown",
};

type CollectError = { message: string; needsCheck: boolean; sudoersLine?: string | null };
const toCollectError = (e: unknown, fallback: string): CollectError => ({
  message: e instanceof Error && e.message ? e.message : fallback,
  needsCheck: e instanceof ApiError && e.code === "needs_check",
  sudoersLine: e instanceof ApiError && typeof e.data.sudoers_line === "string" && e.data.sudoers_line ? e.data.sudoers_line : null,
});

const commandText = (command: string | string[]) => (Array.isArray(command) ? command.join(" ") : command);
const clock = (iso: string | null | undefined) => {
  const t = iso ? Date.parse(iso) : NaN;
  return Number.isFinite(t) ? new Date(t).toLocaleTimeString() : "";
};

const fmtPct = (v: number) => `${v >= 10 || Number.isInteger(v) ? v.toFixed(0) : v.toFixed(1)}%`;
const fmtPctTick = (v: number) => `${Math.round(v)}%`;
const fmtMs = (v: number) => `${v < 10 ? v.toFixed(1) : Math.round(v)} ms`;
const fmtRate = (v: number) => `${v < 10 && !Number.isInteger(v) ? v.toFixed(1) : Math.round(v)}/s`;
const fmtPages = (v: number) => {
  const rounded = v < 10 && !Number.isInteger(v) ? Number(v.toFixed(1)) : Math.round(v);
  return `${rounded} ${rounded === 1 ? "page/s" : "pages/s"}`;
};
const fmtNumTick = (v: number) => (v < 10 && !Number.isInteger(v) ? v.toFixed(1) : String(Math.round(v)));
const fmtBytes = (v: number) => bytes(v);
const fmtBytesTick = (v: number) => bytes(v).replace(".0 ", " ");

function collectionPartsSummary(c: CollectionView, catalog: readonly CatalogEntry[]): string {
  const parts: string[] = [];
  if (c.os && c.os.sections.length > 0) {
    parts.push(c.os.sections.length === 6 ? "All OS statistics" : `OS: ${c.os.sections.map((s) => OS_SECTION_LABELS[s]).join(", ")}`);
  }
  const byId = new Map(catalog.map((e) => [e.id, e.title]));
  for (const item of c.items) parts.push(byId.get(item.catalog_id) || item.catalog_id);
  return parts.join(", ") || "Collection";
}

function LiveOsCharts({ sections, points, running }: { sections: readonly OsSection[]; points: readonly SeriesPoint[]; running: boolean }) {
  const times = useMemo(() => points.map((p) => p.s), [points]);

  const rankedDisks = useMemo(() => rankDisks(points), [points]);
  const diskNames = rankedDisks.slice(0, 3);
  // Retain a device's slot as ranking changes. Read and write use the same
  // device color, with different dashes. Both charts share this assignment.
  const diskSlots = useRef<ReadonlyMap<string, number>>(new Map());
  const slots = new Map([...diskSlots.current].filter(([name]) => diskNames.includes(name)));
  for (const name of diskNames) if (!slots.has(name)) {
    const used = new Set(slots.values());
    slots.set(name, [0, 1, 2].find((slot) => !used.has(slot)) ?? 0);
  }
  useLayoutEffect(() => { diskSlots.current = slots; });
  const diskNote = rankedDisks.length > diskNames.length
    ? `Shows the ${diskNames.length} busiest of ${rankedDisks.length} disks. ${running ? "The report after Stop" : "The report below"} lists every disk.`
    : undefined;

  const threadSeries = useMemo<TimeSeries[]>(() => {
    const peaks = new Map<string, number>();
    let hasOtherKey = false;
    for (const p of points) {
      if (!p.threads) continue;
      for (const [kind, val] of Object.entries(p.threads)) {
        if (kind === "other") {
          if (typeof val === "number" && val > 0) hasOtherKey = true;
          continue;
        }
        if (typeof val === "number" && Number.isFinite(val)) {
          peaks.set(kind, Math.max(peaks.get(kind) ?? 0, val));
        }
      }
    }
    const sorted = [...peaks.entries()].sort((a, b) => b[1] - a[1]);
    const top = sorted.slice(0, 5).map(([k]) => k);
    const rest = sorted.slice(5).map(([k]) => k);
    const list: TimeSeries[] = top.map((kind) => ({
      id: kind,
      label: kind,
      values: points.map((p) => {
        const v = p.threads?.[kind];
        return typeof v === "number" && Number.isFinite(v) ? v : null;
      }),
    }));
    if (rest.length > 0 || hasOtherKey) {
      list.push({
        id: "other",
        label: "Other",
        values: points.map((p) => {
          if (!p.threads) return null;
          let sum = 0;
          let seen = false;
          for (const k of rest) {
            const v = p.threads[k];
            if (typeof v === "number" && Number.isFinite(v)) { sum += v; seen = true; }
          }
          const backendOther = p.threads.other;
          if (typeof backendOther === "number" && Number.isFinite(backendOther)) { sum += backendOther; seen = true; }
          return seen ? sum : null;
        }),
      });
    }
    return list;
  }, [points]);

  const cards = [];
  if (sections.includes("cpu")) {
    cards.push(
      <TimeChart
        key="cpu"
        id="cpu"
        title="CPU"
        times={times}
        series={[
          { id: "busy", label: "Busy", values: points.map((p) => p.cpu_busy_pct ?? null) },
          { id: "iowait", label: "Waiting for disk", values: points.map((p) => p.cpu_iowait_pct ?? null) },
          { id: "steal", label: "Steal", values: points.map((p) => p.cpu_steal_pct ?? null) },
        ]}
        formatValue={fmtPct}
        formatTick={fmtPctTick}
        yAxisLabel="CPU (%)"
        yCeilingHint={100}
        direction="Lower is better."
        help={
          <p>
            Busy is total CPU time not idle. Waiting for disk is CPU time idle while waiting on I/O. Steal is time a
            virtual host took for another guest. Lower values leave more headroom.
          </p>
        }
      />,
    );
  }
  if (sections.includes("memory")) {
    cards.push(
      <TimeChart
        key="memory"
        id="memory"
        title="Memory available"
        times={times}
        series={[{ id: "available", label: "Available", values: points.map((p) => p.mem_available_bytes ?? null) }]}
        formatValue={fmtBytes}
        formatTick={fmtBytesTick}
        byteAxis
        yAxisLabel="Available memory"
        direction="Higher is better."
        help={
          <p>
            Memory the kernel can hand out without swapping or killing processes (MemAvailable). A downward trend means
            memory pressure is building. Higher is better.
          </p>
        }
      />,
    );
    cards.push(
      <TimeChart
        key="swap"
        id="swap"
        title="Swap traffic"
        times={times}
        series={[{ id: "swap", label: "Swap pages/s", values: points.map((p) => p.swap_pages_per_s ?? null) }]}
        formatValue={fmtPages}
        formatTick={fmtNumTick}
        yAxisLabel="Pages/s"
        direction="Lower is better."
        help={
          <p>
            Pages moving in and out of swap per second. Zero is healthy for a database host; sustained swap traffic
            stalls queries. Lower is better.
          </p>
        }
      />,
    );
  }
  if (sections.includes("pressure")) {
    cards.push(
      <TimeChart
        key="pressure"
        id="pressure"
        title="Pressure (PSI)"
        times={times}
        series={[
          { id: "psi_cpu", label: "CPU", values: points.map((p) => p.psi_cpu_pct ?? null) },
          { id: "psi_mem", label: "Memory", values: points.map((p) => p.psi_memory_pct ?? null) },
          { id: "psi_io", label: "I/O", values: points.map((p) => p.psi_io_pct ?? null) },
        ]}
        formatValue={fmtPct}
        formatTick={fmtPctTick}
        yAxisLabel="Stall (%)"
        yCeilingHint={100}
        direction="Lower is better."
        help={
          <p>
            Share of each interval where at least one task stalled waiting for CPU, memory, or I/O (Linux PSI some).
            Zero means no stall. Lower is better.
          </p>
        }
      />,
    );
  }
  if (sections.includes("disks")) {
    const busySeries: TimeSeries[] = diskNames.length
      ? diskNames.map((name) => ({
          id: name,
          label: name,
          styleIndex: slots.get(name),
          values: points.map((p) => p.disks?.[name]?.util_pct ?? null),
        }))
      : [{ id: "disk", label: "Disk", values: points.map(() => null) }];
    cards.push(
      <TimeChart
        key="disks-busy"
        id="disks-busy"
        title="Disk busy"
        times={times}
        series={busySeries}
        note={diskNote}
        formatValue={fmtPct}
        formatTick={fmtPctTick}
        yAxisLabel="Busy (%)"
        yCeilingHint={100}
        direction="Lower is better."
        help={
          <p>
            Share of each interval each database disk had work queued. Values near 100% mean the device is saturated.
            Lower is better.
          </p>
        }
      />,
    );

    const waitDisks = diskNames;
    const waitSeries: TimeSeries[] = waitDisks.length
      ? waitDisks.flatMap((name) => [
          { id: `${name}-write`, label: `${name} write`, styleIndex: slots.get(name), dash: "6 3", values: points.map((p) => p.disks?.[name]?.write_await_ms ?? null) },
          { id: `${name}-read`, label: `${name} read`, styleIndex: slots.get(name), dash: "2 2.5", values: points.map((p) => p.disks?.[name]?.read_await_ms ?? null) },
        ])
      : [
          { id: "write", label: "Write wait", values: points.map(() => null) },
          { id: "read", label: "Read wait", values: points.map(() => null) },
        ];
    cards.push(
      <TimeChart
        key="disks-wait"
        id="disks-wait"
        title="Disk wait"
        times={times}
        series={waitSeries}
        note={diskNote}
        formatValue={fmtMs}
        yAxisLabel="Wait (ms)"
        direction="Lower is better."
        help={
          <p>
            Average time write and read requests waited in the queue and on the disk. Spikes point to flushes, fsyncs,
            or shared storage contention. Lower is better.
          </p>
        }
      />,
    );
  }
  if (sections.includes("network")) {
    cards.push(
      <TimeChart
        key="network"
        id="network"
        title="Network"
        times={times}
        series={[
          { id: "retrans", label: "Retransmits", values: points.map((p) => p.retrans_per_s ?? null) },
          { id: "overflows", label: "Listen overflows", values: points.map((p) => p.listen_overflows_per_s ?? null) },
        ]}
        formatValue={fmtRate}
        yAxisLabel="Events/s"
        direction="Lower is better."
        help={
          <p>
            TCP segments retransmitted and incoming connections that overflowed the listen queue per second. Zero is
            healthy. Lower is better.
          </p>
        }
      />,
    );
  }
  if (sections.includes("threads")) {
    const tSeries = threadSeries.length
      ? threadSeries
      : [{ id: "threads", label: "mysqld", values: points.map(() => null) }];
    cards.push(
      <TimeChart
        key="threads"
        id="threads"
        title="mysqld threads"
        times={times}
        series={tSeries}
        formatValue={fmtPct}
        formatTick={fmtPctTick}
        yAxisLabel="CPU (% of 1 CPU)"
        direction="Lower is better."
        help={
          <p>
            CPU time of the top five mysqld thread kinds plus all other kinds combined. 100% equals one full CPU core.
            Lower is better.
          </p>
        }
      />,
    );
  }

  if (!cards.length) return null;
  return (
    <div className="collect-charts-grid" data-live-charts>
      {cards}
    </div>
  );
}

/** Per-connection workspace memory (survives connection switches while the
 * workspace is open, never saved to the session). */
type ConnMemory = {
  draft: CollectDraft;
  readiness: TraceReadiness | null;
  selectedId: string;
};

export function CollectView({
  connection,
  disabled,
  onBack,
  selection,
  lastReading,
  onHostCollected,
  onOpenRemoteSetup,
  onOpenView,
}: {
  connection: Connection;
  disabled: boolean;
  onBack?: () => void;
  selection: Selection;
  /** Result of Refresh every view (/api/remote/host), shown as "Last reading" when no collection is selected. */
  lastReading: Bound<HostResponse> | null;
  /** Marks this connection as having collected OS metrics (used by Server.tsx hostRefreshes). */
  onHostCollected?: (key: string, marker: object) => void;
  onOpenRemoteSetup?: (profileId?: string | null) => void;
  onOpenView?: (view: string) => void;
}) {
  const key = connectionKey(connection);
  const [memoryByConn, setMemoryByConn] = useState<Record<string, ConnMemory>>({});
  const mem = memoryByConn[key] || { draft: defaultDraft(), readiness: null, selectedId: "" };
  const updateMem = useCallback(
    (patch: (prev: ConnMemory) => ConnMemory) => {
      setMemoryByConn((all) => {
        const current = all[key] || { draft: defaultDraft(), readiness: null, selectedId: "" };
        return { ...all, [key]: patch(current) };
      });
    },
    [key],
  );
  const handleDraftChange = useCallback(
    (next: CollectDraft) => updateMem((m) => ({ ...m, draft: next })),
    [updateMem],
  );
  const handleReadinessChange = useCallback(
    (next: TraceReadiness) => updateMem((m) => ({ ...m, readiness: next })),
    [updateMem],
  );
  const handleSelectId = useCallback(
    (id: string) => {
      setMemoryByConn((all) => {
        const current = all[key] || { draft: defaultDraft(), readiness: null, selectedId: "" };
        if (current.selectedId === id) return all;
        return { ...all, [key]: { ...current, selectedId: id } };
      });
    },
    [key],
  );
  const carriedReadiness = lastReading && lastReading.key === key ? lastReading.report.readiness : null;
  const readingHere = lastReading && lastReading.key === key ? lastReading.report : null;

  return (
    <ShownBoundary key={key} onReset={() => handleSelectId("")}>
      <CollectFor
        connKey={key}
        connection={connection}
        disabled={disabled}
        onBack={onBack}
        selection={selection}
        draft={mem.draft}
        readiness={mem.readiness || carriedReadiness}
        selectedId={mem.selectedId}
        lastReading={readingHere}
        onDraftChange={handleDraftChange}
        onReadinessChange={handleReadinessChange}
        onSelectId={handleSelectId}
        onHostCollected={onHostCollected}
        onOpenRemoteSetup={onOpenRemoteSetup}
        onOpenView={onOpenView}
      />
    </ShownBoundary>
  );
}

/** The server checks what a kept file holds down to the parts of a result; a
 * file changed by hand can still break one. That must not take the workspace down. */
class ShownBoundary extends Component<PropsWithChildren<{ onReset: () => void }>, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  render() {
    if (!this.state.failed) return this.props.children;
    return (
      <div className="collect-error-box" role="alert" data-collection-broken>
        <p>This collection cannot be shown. Its file on this computer may be damaged.</p>
        <button type="button" className="button" data-action="leave-broken-collection" onClick={() => {
          this.props.onReset();
          this.setState({ failed: false });
        }}>Show the other collections</button>
      </div>
    );
  }
}

function CollectFor({
  connKey,
  connection,
  disabled,
  onBack,
  selection,
  draft,
  readiness,
  selectedId,
  lastReading,
  onDraftChange,
  onReadinessChange,
  onSelectId,
  onHostCollected,
  onOpenRemoteSetup,
  onOpenView,
}: {
  connKey: string;
  connection: Connection;
  disabled: boolean;
  onBack?: () => void;
  selection: Selection;
  draft: CollectDraft;
  readiness: TraceReadiness | null;
  selectedId: string;
  lastReading: HostResponse | null;
  onDraftChange: (next: CollectDraft) => void;
  onReadinessChange: (next: TraceReadiness) => void;
  onSelectId: (id: string) => void;
  onHostCollected?: (key: string, marker: object) => void;
  onOpenRemoteSetup?: (profileId?: string | null) => void;
  onOpenView?: (view: string) => void;
}) {
  const reads = useConnectionReads(connection);
  const { link, recheck } = useHostLink(connection);
  const onScreen = useViewOnScreen();
  const intervalReasonId = useId();
  const statusRef = useRef<HTMLDivElement>(null);

  const [staticCatalog, setStaticCatalog] = useState<CatalogEntry[]>([]);
  const [collections, setCollections] = useState<CollectionView[]>([]);
  const [resultsCache, setResultsCache] = useState<Record<string, Record<string, RecordingResult>>>({});
  const [detailReads, setDetailReads] = useState<Record<string, { loading: boolean; error: string }>>({});
  const [loadingResults, setLoadingResults] = useState<Record<string, boolean>>({});
  const [openParts, setOpenParts] = useState<Record<string, Record<string, boolean>>>({});
  // null is the untouched checklist; an empty string means a started
  // collection collapsed it. A refused Start opens it again.
  const [setupExpandedFor, setSetupExpandedFor] = useState<string | null>(null);

  const [planning, setPlanning] = useState(false);
  const [planError, setPlanError] = useState<CollectError | null>(null);
  const [review, setReview] = useState<TracePlan | null>(null);
  const [starting, setStarting] = useState(false);
  const [runError, setRunError] = useState<CollectError | null>(null);
  const [stoppingReq, setStoppingReq] = useState(false);
  const [pollWarning, setPollWarning] = useState("");
  const [actionError, setActionError] = useState("");
  const [deleteTarget, setDeleteTarget] = useState<CollectionView | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [nowMs, setNowMs] = useState(() => Date.now());

  const mounted = useRef(true);
  const checkingRef = useRef(false);
  const pollInFlight = useRef(false);
  const fetchedResults = useRef(new Set<string>());
  const fetchedDetails = useRef(new Set<string>());
  const finalDetails = useRef(new Set<string>());
  const removed = useRef(new Set<string>());
  const newestList = useRef(0);
  const notifiedCollected = useRef(new Set<string>());
  const collectionsRef = useRef(collections);
  collectionsRef.current = collections;
  const selectedRef = useRef(selectedId);
  selectedRef.current = selectedId;
  const draftRef = useRef(draft);
  draftRef.current = draft;

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  const gateLink = link === "unsaved" || link === "none" || link === "stale";
  const catalog = readiness?.catalog?.length ? readiness.catalog : staticCatalog;
  const entryOf = useCallback((id: string) => catalog.find((c) => c.id === id), [catalog]);

  const notifyCollectedIfNeeded = useCallback((c: CollectionView) => {
    if (!onHostCollected || !c.os) return;
    if (c.os.state !== "sampling" && c.os.state !== "done") return;
    const tag = `${c.collection_id}:${c.os.state}`;
    if (notifiedCollected.current.has(tag)) return;
    notifiedCollected.current.add(tag);
    onHostCollected(connKey, c.os.report || c);
  }, [onHostCollected, connKey]);

  const upsertDetail = useCallback((incoming: CollectionView, after: number) => {
    const cid = incoming.collection_id;
    if (removed.current.has(cid)) return;
    if (isTerminalCollection(incoming.state)) {
      fetchedDetails.current.add(cid);
      finalDetails.current.add(cid);
      setDetailReads((prev) => (prev[cid] ? { ...prev, [cid]: { loading: false, error: "" } } : prev));
    }
    setCollections((prev) => {
      const idx = prev.findIndex((c) => c.collection_id === cid);
      // A later list no longer has it: deleted from another window.
      if (idx < 0 && incoming.seq < newestList.current) return prev;
      if (idx < 0) return [mergeCollection(undefined, incoming, after), ...prev];
      const next = [...prev];
      next[idx] = mergeCollection(prev[idx], incoming, after);
      return next;
    });
    notifyCollectedIfNeeded(incoming);
  }, [notifyCollectedIfNeeded]);

  const forget = useCallback((cid: string) => {
    removed.current.add(cid);
    setCollections((prev) => prev.filter((c) => c.collection_id !== cid));
  }, []);

  // Every get uses the number of points actually loaded in this view.
  const readDetail = useCallback(async (cid: string) => {
    const after = collectionCursor(collectionsRef.current.find((c) => c.collection_id === cid));
    const detail = await traceGet(cid, after);
    if (mounted.current) upsertDetail(detail, after);
    return detail;
  }, [upsertDetail]);

  // Listing collections and the static catalog never opens SSH.
  const loadList = useCallback(async () => {
    try {
      const answer = await traceList(connection);
      if (!mounted.current) return;
      if (answer.seq < newestList.current) return; // A later list has answered already.
      newestList.current = answer.seq;
      if (Array.isArray(answer.catalog)) setStaticCatalog(answer.catalog);
      const merged = reconcileCollectionList(collectionsRef.current, answer, removed.current);
      setCollections((prev) => reconcileCollectionList(prev, answer, removed.current));
      for (const c of merged) notifyCollectedIfNeeded(c);
      const running = merged.find(isActiveCollection);
      if (running) {
        if (!selectedRef.current) onSelectId(running.collection_id);
        void readDetail(running.collection_id)
          .then(() => { if (mounted.current) setPollWarning(""); })
          .catch(() => {
            if (mounted.current) setPollWarning("Could not read the collection. Trying again.");
          });
      }
    } catch (e) {
      if (mounted.current) setActionError(e instanceof Error && e.message ? e.message : "Could not list collections.");
    }
  }, [connection, notifyCollectedIfNeeded, onSelectId, readDetail]);

  useEffect(() => {
    if (onScreen && link === "linked") void loadList();
  }, [onScreen, link, loadList]);

  const activeCollection = useMemo(() => collections.find(isActiveCollection) || null, [collections]);
  const activeId = activeCollection?.collection_id || "";
  const shownCollection = useMemo(
    () => selectedId === LAST_READING && lastReading?.host ? null
      : collections.find((c) => c.collection_id === selectedId) || activeCollection || null,
    [collections, selectedId, activeCollection, lastReading],
  );

  // Poll active collection every 2 s; keep everything on screen during poll loss.
  useEffect(() => {
    if (!activeId) return;
    const pollOnce = async () => {
      if (pollInFlight.current) return;
      const cur = collectionsRef.current.find((c) => c.collection_id === activeId);
      if (!cur || isTerminalCollection(cur.state)) return;
      pollInFlight.current = true;
      try {
        await readDetail(activeId);
        if (!mounted.current) return;
        setPollWarning("");
      } catch (e) {
        if (!mounted.current) return;
        if (e instanceof ApiError && e.code === "not_found") {
          forget(activeId);
          setPollWarning("");
        } else {
          setPollWarning("Could not read the collection. Trying again.");
        }
      } finally {
        pollInFlight.current = false;
      }
    };
    const timer = window.setInterval(() => { void pollOnce(); }, POLL_MS);
    return () => window.clearInterval(timer);
  }, [activeId, readDetail, forget]);

  // One-second clock tick while collecting or while any item is running.
  const needsClock = !!activeCollection && (
    activeCollection.state === "collecting" ||
    activeCollection.items.some((i) => i.state === "running")
  );
  useEffect(() => {
    if (!needsClock) return;
    setNowMs(Date.now());
    const id = window.setInterval(() => setNowMs(Date.now()), TICK_MS);
    return () => window.clearInterval(id);
  }, [needsClock]);

  const loadPastDetail = useCallback(async (cid: string) => {
    // Keep the attempted marker after failure: only Try again retries it.
    fetchedDetails.current.add(cid);
    setDetailReads((prev) => ({ ...prev, [cid]: { loading: true, error: "" } }));
    try {
      await readDetail(cid);
      if (mounted.current) setDetailReads((prev) => ({ ...prev, [cid]: { loading: false, error: "" } }));
    } catch (e) {
      // Another read may have brought the finished collection meanwhile.
      if (mounted.current && !finalDetails.current.has(cid)) setDetailReads((prev) => ({ ...prev, [cid]: {
        loading: false, error: toCollectError(e, "The collection could not be read.").message,
      } }));
    }
  }, [readDetail]);

  // Terminal summaries omit context as well as OS points and reports.
  useEffect(() => {
    if (!shownCollection || !isTerminalCollection(shownCollection.state)) return;
    const cid = shownCollection.collection_id;
    if (!fetchedDetails.current.has(cid)) void loadPastDetail(cid);
  }, [shownCollection, loadPastDetail]);

  const fetchItemResult = useCallback(async (collectionId: string, catalogId: string) => {
    const cacheKey = `${collectionId}:${catalogId}`;
    if (fetchedResults.current.has(cacheKey)) return;
    fetchedResults.current.add(cacheKey);
    setLoadingResults((m) => ({ ...m, [cacheKey]: true }));
    try {
      const resp = await traceResult(collectionId, catalogId);
      if (!mounted.current) return;
      const result: RecordingResult = resp.result || { error: resp.message || "The recording has no result." };
      setResultsCache((prev) => ({
        ...prev,
        [collectionId]: { ...(prev[collectionId] || {}), [catalogId]: result },
      }));
    } catch (e) {
      fetchedResults.current.delete(cacheKey);
      if (!mounted.current) return;
      const msg = e instanceof Error && e.message ? e.message : "Could not load the recording result.";
      setResultsCache((prev) => ({
        ...prev,
        [collectionId]: { ...(prev[collectionId] || {}), [catalogId]: { error: msg } },
      }));
    } finally {
      if (mounted.current) setLoadingResults((m) => ({ ...m, [cacheKey]: false }));
    }
  }, []);

  // The first result opens by itself; others open on click.
  const readyResultKeys = useMemo(() => {
    if (!shownCollection) return [];
    const list: string[] = [];
    if (shownCollection.os?.report) list.push("os");
    for (const item of shownCollection.items) {
      if (item.state === "done" && item.has_result) list.push(item.catalog_id);
    }
    return list;
  }, [shownCollection]);

  useEffect(() => {
    if (!shownCollection || readyResultKeys.length === 0) return;
    const cid = shownCollection.collection_id;
    const existing = openParts[cid];
    if (existing && Object.keys(existing).length > 0) return;
    const first = readyResultKeys[0];
    setOpenParts((prev) => ({ ...prev, [cid]: { [first]: true } }));
    if (first !== "os") void fetchItemResult(cid, first);
  }, [shownCollection, readyResultKeys, openParts, fetchItemResult]);

  // Also fetch any recording result that the user explicitly opened.
  const togglePart = (cid: string, partKey: string, open: boolean) => {
    setOpenParts((prev) => ({
      ...prev,
      [cid]: { ...(prev[cid] || {}), [partKey]: open },
    }));
    if (open && partKey !== "os") void fetchItemResult(cid, partKey);
  };

  const showItemResult = (cid: string, catalogId: string) => {
    togglePart(cid, catalogId, true);
    window.setTimeout(() => {
      document.querySelector(`[data-result-section="${cid}:${catalogId}"]`)?.scrollIntoView({ behavior: "auto", block: "start" });
    }, 30);
  };

  async function checkHost() {
    if (checkingRef.current || disabled || gateLink) return;
    checkingRef.current = true;
    recheck();
    try {
      await reads.run("collect:readiness", "Checking the host over SSH...", (c, signal) => traceReadiness(c, signal, true), (b) => {
        onReadinessChange(b.report);
        setActionError("");
        const pruned = pruneDisabledRecordings(draftRef.current.recordings, b.report.catalog || []);
        if (pruned.length !== draftRef.current.recordings.length) {
          onDraftChange({ ...draftRef.current, recordings: pruned });
        }
        if (planError?.needsCheck) setPlanError(null);
        if (runError?.needsCheck) { setRunError(null); setReview(null); }
      });
    } finally {
      checkingRef.current = false;
    }
  }

  const busyUntil = readiness?.busy_until && Date.parse(readiness.busy_until) > nowMs ? readiness.busy_until : null;
  const blocker = startBlocker({
    draft,
    catalog,
    connectionPort: connection.port,
    disabled,
    gateReason: gateLink ? linkGate(link) : "",
    hasActive: !!activeCollection,
    busyUntilText: busyUntil ? clock(busyUntil) : "",
  });

  async function startRun(plan: TracePlan) {
    const started = await traceRun(plan.token);
    if (!mounted.current) return;
    const nowIso = new Date().toISOString();
    const initial: CollectionView = {
      collection_id: started.collection_id,
      seq: started.seq,
      state: started.state,
      ended_by: null,
      created_at: nowIso,
      started_at: started.state === "collecting" ? nowIso : null,
      finished_at: null,
      limit_s: plan.limit_s,
      interval_s: plan.interval_s,
      stop: { requested_at: null, signal: null, message: null, ends_by: null },
      os: plan.os.length > 0
        ? { state: "waiting", sections: plan.os, points: [], next: 0, report: null, family: null, message: null, late_samples: 0 }
        : null,
      items: plan.recordings.map((r) => ({
        catalog_id: r.catalog_id,
        options: {},
        seconds: r.seconds,
        state: "planned",
        started_at: null,
        ended_at: null,
        message: null,
        has_result: false,
      })),
      context: null,
      saved: false,
      audit_id: null,
      host: connection.host || connection.name || null,
    };
    upsertDetail(initial, 0);
    onSelectId(started.collection_id);
    // The checklist gives way to the live charts only once something runs, so
    // a refused or cancelled Start leaves the choice open to change.
    setSetupExpandedFor("");
    statusRef.current?.scrollIntoView({ block: "start", behavior: "instant" });
    setPollWarning("");
    // Immediately read once so points / collecting state show without waiting 2 s.
    void readDetail(started.collection_id)
      .then(() => {
        if (!mounted.current) return;
        setPollWarning("");
      })
      .catch(() => {
        if (mounted.current) setPollWarning("Could not read the collection. Trying again.");
      });
  }

  async function handleStart() {
    if (planning || blocker) return;
    setPlanning(true);
    setPlanError(null);
    setActionError("");
    try {
      const req = buildPlanRequest(draft, catalog, connection.port);
      const plan = await tracePlan(connection, req);
      if (!mounted.current) return;
      if (!plan.needs_review) {
        await startRun(plan);
      } else {
        setReview(plan);
        setRunError(null);
      }
    } catch (e) {
      if (mounted.current) {
        setPlanError(toCollectError(e, "Could not plan the collection."));
        setSetupExpandedFor(shownCollection?.collection_id || "draft");
      }
    } finally {
      if (mounted.current) setPlanning(false);
    }
  }

  async function handleConfirm() {
    if (!review || starting) return;
    setStarting(true);
    setRunError(null);
    try {
      await startRun(review);
      if (mounted.current) setReview(null);
    } catch (e) {
      if (mounted.current) setRunError(toCollectError(e, "The collection did not start."));
    } finally {
      if (mounted.current) setStarting(false);
    }
  }

  async function handleStop() {
    if (!activeCollection || stoppingReq) return;
    setStoppingReq(true);
    setActionError("");
    try {
      const updated = await traceStop(activeCollection.collection_id);
      if (mounted.current) upsertDetail(updated, 0);
    } catch (e) {
      if (mounted.current) setActionError(e instanceof Error && e.message ? e.message : "Could not send Stop to the server.");
    } finally {
      if (mounted.current) setStoppingReq(false);
    }
  }

  async function handleKeep(c: CollectionView) {
    setActionError("");
    try {
      const kept = await traceSave(c.collection_id);
      if (mounted.current) upsertDetail(kept, 0);
    } catch (e) {
      if (mounted.current) setActionError(e instanceof Error && e.message ? e.message : "Could not keep the collection.");
    }
  }

  async function performDelete(c: CollectionView) {
    setDeleting(true);
    setActionError("");
    try {
      await traceDelete(c.collection_id);
      if (!mounted.current) return;
      forget(c.collection_id);
      if (selectedId === c.collection_id) onSelectId("");
      setDeleteTarget(null);
    } catch (e) {
      if (mounted.current) setActionError(e instanceof Error && e.message ? e.message : "Could not delete the collection.");
    } finally {
      if (mounted.current) setDeleting(false);
    }
  }

  const requestDelete = (c: CollectionView) => {
    if (c.saved) setDeleteTarget(c);
    else void performDelete(c);
  };

  // Diagnostics inspector (from either the shown collection's OS report or Refresh all's Last reading).
  const activeReport = shownCollection?.os?.report ?? (!shownCollection ? lastReading?.host ?? null : null);
  const activeFamily = shownCollection?.os?.family ?? (!shownCollection ? lastReading?.family ?? null : null);
  const diagnostics = activeFamily?.diagnostics ?? [];
  const [selType, selName] = selection.key.split(/:(.*)/s);
  const pickedDiag = selType === "diag" ? diagnostics.find((d) => d.key === selName) : undefined;
  const inspector: InspectorContent | null = pickedDiag ? diagnosticInspector(pickedDiag, selection.key) : null;

  const isRunning = !!activeCollection;
  const locked = isRunning || planning || starting;
  const stopDisabled = stoppingReq || (activeCollection?.state === "stopping" && activeCollection.stop?.signal !== "failed");
  const checkingHost = !!reads.loading;

  const statusParts = collectionStatus({
    collection: shownCollection || activeCollection,
    planning,
    stopping: stoppingReq,
    hostName: activeReport?.host?.hostname || connection.host || connection.name,
    nowMs,
  });

  const setupCollapsed = isRunning || setupExpandedFor === "" ||
    (!!shownCollection && setupExpandedFor !== shownCollection.collection_id);
  const notReady = readiness && readiness.state !== "ready";

  const linkButton = (
    <button
      type="button"
      className="button primary"
      data-action="link-ssh-host"
      disabled={!onOpenRemoteSetup}
      onClick={() => onOpenRemoteSetup?.(connection.profile_id || null)}
    >
      Link SSH host
    </button>
  );

  const checkAgainButton = (
    <button
      type="button"
      className="button"
      data-action="check-host-again"
      disabled={disabled || gateLink || checkingHost}
      onClick={() => void checkHost()}
    >
      {checkingHost ? "Checking host..." : "Check host again"}
    </button>
  );

  const osDisabledInterval = draft.os.length === 0;

  return (
    <ViewLayout
      id="host"
      title="OS and eBPF"
      className="host-view collect-view"
      onBack={onBack}
      info={
        <>
          <p>
            Collect Linux OS statistics (CPU, memory, pressure, disks, network, mysqld threads) and eBPF recordings
            (bpftrace) on the database host, on one timeline.
          </p>
          <p>
            Opening this view never opens SSH. SSH opens only when you press Start or Check this host. OS statistics
            only read files; eBPF recordings show every command and program before anything runs.
          </p>
        </>
      }
      controls={
        <div className="collect-toolbar">
          {isRunning ? (
            <button
              type="button"
              className="button primary collect-start-stop"
              data-action="collect-stop"
              disabled={stopDisabled}
              onClick={() => void handleStop()}
            >
              <Icon name="stop" size={14} />
              <span>{stoppingReq ? "Stopping..." : "Stop"}</span>
            </button>
          ) : (
            <button
              type="button"
              className="button primary collect-start-stop"
              data-action="collect-start"
              disabled={planning || !!blocker || checkingHost}
              title={blocker || undefined}
              onClick={() => void handleStart()}
            >
              <Icon name="run" size={14} />
              <span>{planning ? "Checking the host..." : "Start"}</span>
            </button>
          )}
          {!isRunning && (
            <>
              <label className="collect-toolbar-field">
                <span>Stop by itself after</span>
                <Select
                  label="Stop by itself after"
                  value={draft.limit_s}
                  options={[...LIMIT_OPTIONS]}
                  disabled={planning}
                  onChange={(v) => onDraftChange({ ...draft, limit_s: Number(v) })}
                />
              </label>
              <label className="collect-toolbar-field">
                <span>Sample every</span>
                <Select
                  label="Sample every"
                  value={draft.interval_s}
                  options={[...INTERVAL_OPTIONS]}
                  disabled={planning || osDisabledInterval}
                  describedBy={osDisabledInterval ? intervalReasonId : undefined}
                  onChange={(v) => onDraftChange({ ...draft, interval_s: Number(v) })}
                />
              </label>
              {osDisabledInterval && (
                <span id={intervalReasonId} className="hint collect-toolbar-reason" data-interval-reason>
                  No OS statistic ticked.
                </span>
              )}
              {blocker && !gateLink && (
                <span className="hint collect-toolbar-reason" data-start-blocker>
                  {blocker}
                </span>
              )}
            </>
          )}
        </div>
      }
      loading={checkingHost}
      inspector={inspector}
      inspectorEmpty={<p>Select a check to see its numbers, rule, and settings.</p>}
      status={
        <ViewStatus
          loading={reads.loading}
          error={reads.error || actionError}
          errorCode={reads.errorCode}
          onStop={reads.stop}
          onRetry={reads.error ? () => void checkHost() : undefined}
          doneAt={reads.doneAt}
        />
      }
    >
      {/* Status line (always mounted; ticking clock is aria-hidden so screen readers hear state changes only) */}
      <div className="collect-status-bar" ref={statusRef}>
        <p className="collect-status" role="status" data-collect-status data-phase={statusParts.phase}>
          {statusParts.before}
          {statusParts.clock && <span aria-hidden="true">{statusParts.clock}</span>}
          {statusParts.after}
        </p>
        {statusParts.stopFailed && activeCollection && (
          <button
            type="button"
            className="button"
            data-action="retry-stop"
            disabled={stoppingReq}
            onClick={() => void handleStop()}
          >
            {stoppingReq ? "Stopping..." : "Try Stop again"}
          </button>
        )}
      </div>

      {/* Poll loss warning (non-destructive; keeps everything on screen) */}
      <div className="collect-poll-warning" role="status" data-poll-warning>
        {pollWarning}
      </div>

      {/* Refusal from tracePlan (next to Start / top of view) */}
      {planError && (
        <div className="collect-error-box" role="alert" data-plan-error>
          <p className="form-error">{planError.message}</p>
          {planError.sudoersLine && (
            <Commands text={planError.sudoersLine} label="sudoers line for bpftrace" />
          )}
          {planError.needsCheck && <div className="collect-error-actions">{checkAgainButton}</div>}
        </div>
      )}

      {/* Prerequisite gates (no SSH link or not ready) */}
      {gateLink && (
        <div data-host-state="no_link">
          <PrerequisiteGate action={linkButton}>{linkGate(link)}</PrerequisiteGate>
        </div>
      )}
      {!gateLink && notReady && (
        <div data-host-state={readiness.state}>
          <PrerequisiteGate
            action={
              readiness.state === "no_session" ? (
                <button
                  type="button"
                  className="button primary"
                  data-action="open-ssh-session"
                  disabled={disabled || gateLink || checkingHost}
                  onClick={() => void checkHost()}
                >
                  Open SSH session
                </button>
              ) : readiness.state === "no_link" || readiness.state === "invalid_link" || readiness.state === "not_proved" ? (
                linkButton
              ) : undefined
            }
          >
            {readiness.state === "no_session"
              ? "The SSH session for this host is not open. myflames opens SSH only when you ask."
              : readiness.reason || "OS and eBPF needs a proved Remote management link for this connection."}
          </PrerequisiteGate>
        </div>
      )}

      {/* What to collect checklist */}
      {!gateLink && (
        <CollectSetup
          draft={draft}
          catalog={catalog}
          readiness={readiness}
          connectionPort={connection.port}
          locked={locked}
          collapsed={setupCollapsed}
          summaryLabel={activeCollection ? "Collecting" : "What to collect"}
          summaryText={selectionSummary(activeCollection ? collectionSelection(activeCollection) : draft, catalog)}
          checkingHost={checkingHost}
          checkDisabled={disabled || gateLink}
          onExpand={() => setSetupExpandedFor(shownCollection?.collection_id || "draft")}
          onToggleAllOs={() => onDraftChange({ ...draft, os: toggleAllOs(draft.os) })}
          onToggleOs={(s) => onDraftChange({ ...draft, os: toggleOsSection(draft.os, s) })}
          onToggleAllRecordings={() => onDraftChange({ ...draft, recordings: toggleAllRecordings(draft.recordings, catalog) })}
          onToggleRecording={(id) => onDraftChange({ ...draft, recordings: toggleRecording(draft.recordings, id, catalog) })}
          onOptionChange={(id, name, val) =>
            onDraftChange({ ...draft, options: { ...draft.options, [id]: { ...(draft.options[id] || {}), [name]: val } } })
          }
          onCheckHost={() => void checkHost()}
        />
      )}

      {/* Live section: trend cards + recording progress rows */}
      {shownCollection && (
        <section className="collect-section" aria-labelledby="collect-live-h" data-collect-live={shownCollection.collection_id}>
          <h3 id="collect-live-h">{isActiveCollection(shownCollection) ? "Live" : "Over time"}</h3>
          {detailReads[shownCollection.collection_id]?.loading && (
            <p className="hint" role="status" data-detail-loading>Reading collection...</p>
          )}
          {detailReads[shownCollection.collection_id]?.error && (
            <div className="collect-error-box" role="alert" data-detail-error>
              <p>Could not read this collection.</p>
              <p className="form-error">{detailReads[shownCollection.collection_id].error}</p>
              <button type="button" className="button" data-action="retry-detail"
                onClick={() => void loadPastDetail(shownCollection.collection_id)}>Try again</button>
            </div>
          )}
          {shownCollection.os?.message && (
            <p className="hint collect-os-note" role="status" data-os-message>
              {shownCollection.os.message}
            </p>
          )}
          {shownCollection.os && (
            <LiveOsCharts key={shownCollection.collection_id} sections={shownCollection.os.sections} points={shownCollection.os.points || []}
              running={isActiveCollection(shownCollection)} />
          )}
          {shownCollection.items.length > 0 && (
            <ul className="collect-items" aria-label="Recordings in this collection">
              {shownCollection.items.map((item: CollectionItem) => {
                const title = entryOf(item.catalog_id)?.title || item.catalog_id;
                const elapsed = itemDurationSeconds(item, nowMs);
                return (
                  <li key={item.catalog_id} className="collect-item-row" data-item={item.catalog_id} data-item-state={item.state}>
                    <StatusPill tone={ITEM_TONE[item.state]} label={ITEM_WORDS[item.state]} />
                    <span className="collect-item-title">{title}</span>
                    <span className="collect-item-detail">
                      {item.state === "running" && (
                        <span>
                          {formatClockDuration(Math.min(elapsed ?? 0, item.seconds ?? 0))} of up to {formatClockDuration(item.seconds)}
                        </span>
                      )}
                      {item.state === "planned" && <span className="hint">Starting...</span>}
                      {item.state === "resolving" && <span className="hint">Turning addresses into function names.</span>}
                      {item.state === "done" && item.has_result && (
                        <button
                          type="button"
                          className="button"
                          data-action="show-result"
                          data-catalog={item.catalog_id}
                          onClick={() => showItemResult(shownCollection.collection_id, item.catalog_id)}
                        >
                          Show result
                        </button>
                      )}
                      {item.state === "failed" && (
                        <span className="form-error" data-item-error>
                          {item.message || "The recording failed."}
                        </span>
                      )}
                      {item.state === "cancelled" && <span className="hint">Stopped before starting.</span>}
                    </span>
                  </li>
                );
              })}
            </ul>
          )}
        </section>
      )}

      {/* Results section: OS results appear as soon as ready even while recordings resolve */}
      {shownCollection && (readyResultKeys.length > 0 || isTerminalCollection(shownCollection.state)) && (
        <section className="collect-section collect-results" aria-labelledby="collect-results-h" data-collect-results={shownCollection.collection_id}>
          <h3 id="collect-results-h">Results</h3>
          {shownCollection.os?.report && (
            <div className="collect-result-part" data-result-section={`${shownCollection.collection_id}:os`}>
              <Disclosure
                title="OS statistics"
                open={!!openParts[shownCollection.collection_id]?.os}
                onToggle={(open) => togglePart(shownCollection.collection_id, "os", open)}
              >
                <HostReportSection
                  host={shownCollection.os.report}
                  family={shownCollection.os.family ?? null}
                  sections={shownCollection.os.sections}
                  selection={selection}
                  idPrefix="collect-os"
                />
              </Disclosure>
            </div>
          )}
          {shownCollection.items
            .filter((item) => item.state === "done" && item.has_result)
            .map((item) => {
              const cid = shownCollection.collection_id;
              const entry = entryOf(item.catalog_id);
              const title = entry?.title || item.catalog_id;
              const isOpen = !!openParts[cid]?.[item.catalog_id];
              const cacheKey = `${cid}:${item.catalog_id}`;
              const loadedResult = resultsCache[cid]?.[item.catalog_id] ?? null;
              const isLoading = !!loadingResults[cacheKey];
              return (
                <div key={item.catalog_id} className="collect-result-part" data-result-section={`${cid}:${item.catalog_id}`}>
                  <Disclosure
                    title={title}
                    open={isOpen}
                    onToggle={(open) => togglePart(cid, item.catalog_id, open)}
                  >
                    {isLoading ? (
                      <p className="hint">Loading result...</p>
                    ) : (
                      <>
                        <RecordingResultView item={item} result={loadedResult} entry={entry} />
                        {entry?.scope && <p className="hint" data-result-scope>{entry.scope}</p>}
                      </>
                    )}
                  </Disclosure>
                </div>
              );
            })}

          {isTerminalCollection(shownCollection.state) && shownCollection.context && (() => {
            const note = contextNote(shownCollection.context);
            return (
              <p className="hint collect-context" data-recording-context title={note.title}>
                {note.text}{" "}
                {note.link && onOpenView && (
                  <button type="button" className="text-button" onClick={() => onOpenView("top")}>
                    Open Top statements
                  </button>
                )}
              </p>
            );
          })()}

          {isTerminalCollection(shownCollection.state) && (
            <div className="collect-result-actions">
              {shownCollection.state === "done" && !shownCollection.saved && (
                <button
                  type="button"
                  className="button"
                  data-action="keep-collection"
                  onClick={() => void handleKeep(shownCollection)}
                >
                  Keep
                </button>
              )}
              {shownCollection.state === "done" && shownCollection.saved && (
                <span className="hint" data-collection-saved>Saved on this computer: parsed results only.</span>
              )}
              <button
                type="button"
                className="button"
                data-action="delete-collection"
                onClick={() => requestDelete(shownCollection)}
              >
                Delete
              </button>
            </div>
          )}
        </section>
      )}

      {/* Result from Refresh every view (/api/remote/host) when no collection is selected */}
      {!shownCollection && lastReading?.host && (
        <section className="collect-section" aria-labelledby="collect-last-reading-h" data-last-reading>
          <h3 id="collect-last-reading-h">Last reading</h3>
          <HostReportSection
            host={lastReading.host}
            family={lastReading.family}
            selection={selection}
            idPrefix="last-reading"
          />
        </section>
      )}

      {/* Collections list (this session's and saved ones, newest first) */}
      {(collections.length > 0 || lastReading?.host) && (
        <section className="collect-section" aria-labelledby="collect-history-h" data-collections-list>
          <h3 id="collect-history-h">Collections</h3>
          <ul className="collect-history-list">
            {lastReading?.host && (
              <li>
                <button type="button" className={`button collect-history-row${!shownCollection ? " is-current" : ""}`}
                  data-last-reading-row aria-current={!shownCollection ? "true" : undefined}
                  onClick={() => onSelectId(LAST_READING)}>
                  <span className="collect-history-when">{whenLabel(lastReading.host.read_at, nowMs)}</span>
                  <span className="collect-history-dur" />
                  <span className="collect-history-what">Last reading (Refresh every view)</span>
                </button>
              </li>
            )}
            {newestFirst(collections).map((c) => {
              const current = shownCollection?.collection_id === c.collection_id;
              const seconds = collectionDurationSeconds(c, nowMs);
              const when = whenLabel(c.started_at || c.created_at, nowMs);
              return (
                <li key={c.collection_id}>
                  <button
                    type="button"
                    className={`button collect-history-row${current ? " is-current" : ""}`}
                    data-collection-row={c.collection_id}
                    aria-current={current ? "true" : undefined}
                    onClick={() => {
                      onSelectId(c.collection_id);
                      setSetupExpandedFor("");
                    }}
                  >
                    <span className="collect-history-when">{when}</span>
                    <span className="collect-history-dur">{seconds === null ? "" : formatClockDuration(seconds)}</span>
                    <span className="collect-history-what">{collectionPartsSummary(c, catalog)}</span>
                    <span className="collect-history-meta">
                      {c.saved ? "Saved" : isActiveCollection(c) ? "Running" : "Not saved"}
                    </span>
                  </button>
                </li>
              );
            })}
          </ul>
        </section>
      )}

      {/* One ConfirmSheet for collections with any eBPF recording */}
      {review && (
        <ConfirmSheet
          eyebrow="Collection on the database host"
          title="Start collecting"
          description="This runs bpftrace on the host for the ticked recordings. It reads kernel events for mysqld only and writes nothing on the host."
          cancelButton
          confirmLabel="Start collecting"
          confirmTone="primary"
          busy={starting || checkingHost}
          busyLabel={checkingHost ? "Checking host..." : "Starting..."}
          progress="Waiting for the host"
          onCancel={() => { if (!starting) { setReview(null); setRunError(null); } }}
          onConfirm={() => void handleConfirm()}
          className="collect-confirm"
        >
          <div className="collect-confirm-body">
            <h4>Recordings ({review.recordings.length})</h4>
            <ul className="collect-confirm-list">
              {review.recordings.map((r) => (
                <li key={r.catalog_id} data-confirm-item={r.catalog_id}>
                  <div className="collect-confirm-item-head">
                    <strong>{r.title}</strong>
                    <Pill tone={r.overhead === "high" ? "danger" : r.overhead === "medium" ? "warn" : "ok"}>
                      {OVERHEAD_WORDS[r.overhead]}
                    </Pill>
                    <span className="hint">{formatMaxDuration(r.seconds)}</span>
                  </div>
                  {!r.early_stop && (
                    <p className="hint" data-no-early-stop>
                      Ends only at its own limit ({formatMaxDuration(r.seconds)}). Stop cannot end this recording early on this host.
                    </p>
                  )}
                  {r.note && (
                    <p className="hint" data-plan-note>
                      {Array.from(r.note).slice(0, MAX_NOTE_CHARS).join("")}
                    </p>
                  )}
                </li>
              ))}
            </ul>

            {review.os.length > 0 && (
              <p className="collect-confirm-os">
                <strong>OS statistics:</strong> {review.os.map((s) => OS_SECTION_LABELS[s]).join(", ")} (every {review.interval_s} s, up to {formatClockDuration(review.limit_s)}).
              </p>
            )}

            <h4>Commands that run on the host</h4>
            {review.recordings[0]?.command && (
              <Commands
                text={commandText(review.recordings[0].command)}
                label="bpftrace command on the host"
              />
            )}
            {review.stop_command && (
              <div className="collect-confirm-stop" data-stop-command>
                <Commands text={commandText(review.stop_command)} label="Stop command on the host" />
                <p className="hint">
                  Stop sends this harmless signal to a process number that cannot exist; the recordings watch for it and end.
                </p>
              </div>
            )}

            <h4>Programs</h4>
            <div className="collect-confirm-programs">
              {review.recordings.map((r) => (
                <Disclosure key={r.catalog_id} title={r.title}>
                  <div className="rec-program">
                    <Commands text={r.program} label={`${r.title} bpftrace program`} />
                  </div>
                </Disclosure>
              ))}
            </div>

            {runError && (
              <div className="collect-error-box" role="alert" data-run-error>
                <p className="form-error">{runError.message}</p>
                {runError.sudoersLine && <Commands text={runError.sudoersLine} label="sudoers line for bpftrace" />}
                {runError.needsCheck && <div className="collect-error-actions">{checkAgainButton}</div>}
              </div>
            )}
          </div>
        </ConfirmSheet>
      )}

      {/* Ask once before deleting a saved (kept) collection */}
      {deleteTarget && (
        <ConfirmSheet
          eyebrow="Saved collection"
          title="Delete saved collection"
          description="This deletes the kept collection and its parsed results from this computer."
          cancelButton
          confirmLabel="Delete"
          confirmTone="danger"
          busy={deleting}
          busyLabel="Deleting..."
          onCancel={() => { if (!deleting) setDeleteTarget(null); }}
          onConfirm={() => void performDelete(deleteTarget)}
          className="collect-delete-confirm"
        />
      )}
    </ViewLayout>
  );
}
