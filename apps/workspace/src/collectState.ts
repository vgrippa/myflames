// Pure state helpers for Workload > OS and eBPF: selection rules, status
// sentences, option defaults and validation, incremental point merging, and
// min/max bucket downsampling. No React and no DOM imports, so node tests run it.
import {
  OS_SECTIONS,
  type CatalogEntry,
  type CatalogOption,
  type CollectionItem,
  type CollectionState,
  type CollectionView,
  type OsSection,
  type RecordingItemState,
  type RecordingContext,
  type SeriesPoint,
  type StacksResult,
  type TracePlanRequest,
} from "./hostTypes";
import { foldStacks } from "./hostFold";

export const OS_SECTION_LIST: readonly { id: OsSection; label: string }[] = [
  { id: "cpu", label: "CPU" },
  { id: "memory", label: "Memory and swap" },
  { id: "pressure", label: "Pressure" },
  { id: "disks", label: "Disks" },
  { id: "network", label: "Network" },
  { id: "threads", label: "mysqld threads" },
];

export const OS_SECTION_LABELS: Record<OsSection, string> = {
  cpu: "CPU",
  memory: "Memory and swap",
  pressure: "Pressure",
  disks: "Disks",
  network: "Network",
  threads: "mysqld threads",
};

export const LIMIT_OPTIONS: readonly [number, string][] = [
  [60, "1 min"],
  [120, "2 min"],
  [300, "5 min"],
  [600, "10 min"],
  [1800, "30 min"],
  [3600, "60 min"],
];

export const INTERVAL_OPTIONS: readonly [number, string][] = [
  [2, "2 s"],
  [5, "5 s"],
  [10, "10 s"],
  [30, "30 s"],
];

export const DEFAULT_LIMIT_S = 300;
export const DEFAULT_INTERVAL_S = 5;

export type CollectDraft = {
  os: OsSection[];
  recordings: string[];
  options: Record<string, Record<string, number | boolean>>;
  limit_s: number;
  interval_s: number;
};

export function defaultDraft(): CollectDraft {
  return {
    os: [...OS_SECTIONS],
    recordings: [],
    options: {},
    limit_s: DEFAULT_LIMIT_S,
    interval_s: DEFAULT_INTERVAL_S,
  };
}

/** Newest first, whatever order the server listed them in. */
export function newestFirst<T extends Pick<CollectionView, "created_at">>(list: readonly T[]): T[] {
  return [...list].sort((a, b) => (Date.parse(b.created_at) || 0) - (Date.parse(a.created_at) || 0));
}

/** Time of day, with the date in front when it was not today. */
export function whenLabel(iso: string | null | undefined, nowMs = Date.now()): string {
  const t = iso ? Date.parse(iso) : NaN;
  if (!Number.isFinite(t)) return "";
  const at = new Date(t);
  const time = at.toLocaleTimeString();
  return at.toDateString() === new Date(nowMs).toDateString() ? time : `${at.toLocaleDateString()} ${time}`;
}

export function isTerminalCollection(state: CollectionState): boolean {
  return state === "done" || state === "failed";
}

export function isActiveCollection(c: Pick<CollectionView, "state">): boolean {
  return !isTerminalCollection(c.state);
}

export function isTerminalItem(state: RecordingItemState): boolean {
  return state === "done" || state === "failed" || state === "cancelled";
}

/** True when a catalog entry requires explicit high-overhead hand ticking. */
export function requiresHandTick(entry: CatalogEntry): boolean {
  if (entry.id === "syscalls") return true;
  const ack = entry.options?.acknowledge_overhead;
  return !!ack && "type" in ack && ack.type === "bool" && ack.required === true;
}

/** Entries eligible for the eBPF recordings "All" checkbox: skips rows the
 * host cannot run (enabled === false) and Syscall summary (must be ticked by hand). */
export function eligibleRecordingsForAll(catalog: readonly CatalogEntry[]): CatalogEntry[] {
  return catalog.filter((entry) => entry.enabled !== false && !requiresHandTick(entry));
}

export type TriState = "all" | "some" | "none";

export function osAllState(selected: readonly OsSection[]): TriState {
  if (selected.length === 0) return "none";
  if (OS_SECTIONS.every((id) => selected.includes(id))) return "all";
  return "some";
}

export function toggleAllOs(selected: readonly OsSection[]): OsSection[] {
  return osAllState(selected) === "all" ? [] : [...OS_SECTIONS];
}

export function toggleOsSection(selected: readonly OsSection[], section: OsSection): OsSection[] {
  if (selected.includes(section)) return selected.filter((s) => s !== section);
  return OS_SECTIONS.filter((s) => s === section || selected.includes(s));
}

export function recordingsAllState(selected: readonly string[], catalog: readonly CatalogEntry[]): TriState {
  const eligible = eligibleRecordingsForAll(catalog);
  if (eligible.length === 0) return selected.length > 0 ? "some" : "none";
  const allEligibleTicked = eligible.every((e) => selected.includes(e.id));
  if (allEligibleTicked) return "all";
  return selected.length > 0 ? "some" : "none";
}

export function toggleAllRecordings(selected: readonly string[], catalog: readonly CatalogEntry[]): string[] {
  if (recordingsAllState(selected, catalog) === "all") return [];
  const eligibleIds = eligibleRecordingsForAll(catalog).map((e) => e.id);
  const keep = selected.filter((id) => !eligibleIds.includes(id));
  return [...eligibleIds, ...keep];
}

export function toggleRecording(selected: readonly string[], id: string, catalog: readonly CatalogEntry[]): string[] {
  if (selected.includes(id)) return selected.filter((x) => x !== id);
  const order = catalog.map((c) => c.id);
  const next = new Set([...selected, id]);
  const ordered = order.filter((cid) => next.has(cid));
  for (const cid of next) if (!ordered.includes(cid)) ordered.push(cid);
  return ordered;
}

/** Drop recordings the host confirmed it cannot run (enabled === false). */
export function pruneDisabledRecordings(selected: readonly string[], catalog: readonly CatalogEntry[]): string[] {
  const disabled = new Set(catalog.filter((c) => c.enabled === false).map((c) => c.id));
  if (disabled.size === 0) return [...selected];
  return selected.filter((id) => !disabled.has(id));
}

/** Displayable option entries for a catalog item (never includes `seconds`). */
export function visibleOptions(entry: CatalogEntry): [string, CatalogOption][] {
  return Object.entries(entry.options || {}).filter(([name]) => name !== "seconds");
}

export function optionLabel(key: string): string {
  if (key === "acknowledge_overhead") return "I accept the high overhead on this server";
  if (key === "min_ms") return "Minimum latency (ms)";
  if (key === "port") return "MySQL port";
  return key.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase());
}

/** Maximum recording duration in seconds from the catalog entry's `seconds` option. */
export function recordingMaxSeconds(entry: CatalogEntry): number {
  const spec = entry.options?.seconds;
  if (spec && "max" in spec && Number.isFinite(spec.max)) return spec.max;
  return 120;
}

/** Effective recording duration for a collection with `limitS`. */
export function recordingEffectiveSeconds(entry: CatalogEntry, limitS: number): number {
  return Math.min(limitS, recordingMaxSeconds(entry));
}

/** "up to 2 min" for whole minutes >= 60 s, else "up to 30 s". */
export function formatMaxDuration(seconds: number): string {
  const s = Math.max(0, Math.round(seconds));
  if (s >= 60 && s % 60 === 0) return `up to ${s / 60} min`;
  return `up to ${s} s`;
}

/** Clock duration as m:ss (for example "0:42", "5:00", "60:00"). */
export function formatClockDuration(seconds: number | null): string {
  const total = seconds !== null && Number.isFinite(seconds) ? Math.max(0, Math.floor(seconds)) : 0;
  const mins = Math.floor(total / 60);
  const secs = total % 60;
  return `${mins}:${String(secs).padStart(2, "0")}`;
}

/** Option value for a catalog item, filling `port` from the connection when known. */
export function optionValue(
  entry: CatalogEntry,
  name: string,
  values: Record<string, Record<string, number | boolean>>,
  connectionPort?: number | null,
): number | boolean {
  const spec = entry.options?.[name];
  const mine = values[entry.id]?.[name];
  if (mine !== undefined) return mine;
  if (!spec) return false;
  if ("type" in spec) return false;
  if (
    name === "port" &&
    typeof connectionPort === "number" &&
    Number.isInteger(connectionPort) &&
    connectionPort >= spec.min &&
    connectionPort <= spec.max
  ) {
    return connectionPort;
  }
  return spec.default;
}

/** Build the `/api/remote/trace/plan` request payload (never sends `seconds`). */
export function buildPlanRequest(
  draft: CollectDraft,
  catalog: readonly CatalogEntry[],
  connectionPort?: number | null,
): TracePlanRequest {
  const byId = new Map(catalog.map((c) => [c.id, c]));
  const recordings = draft.recordings.map((id) => {
    const entry = byId.get(id);
    const options: Record<string, number | boolean> = {};
    if (entry) {
      for (const [name] of visibleOptions(entry)) {
        options[name] = optionValue(entry, name, draft.options, connectionPort);
      }
    }
    return { catalog_id: id, options };
  });
  return {
    os: OS_SECTIONS.filter((s) => draft.os.includes(s)),
    recordings,
    limit_s: draft.limit_s,
    interval_s: draft.interval_s,
  };
}

/** Reason Start is disabled, or "" when Start can run. */
export function startBlocker({
  draft,
  catalog,
  connectionPort,
  disabled,
  gateReason,
  hasActive,
  busyUntilText,
}: {
  draft: CollectDraft;
  catalog: readonly CatalogEntry[];
  connectionPort?: number | null;
  disabled?: boolean;
  gateReason?: string;
  hasActive?: boolean;
  busyUntilText?: string;
}): string {
  if (gateReason) return gateReason;
  if (disabled) return "Wait for the active query capture to finish.";
  if (hasActive) return "A collection is already running on this host.";
  if (busyUntilText) return `The host is busy with an earlier recording until ${busyUntilText}.`;
  if (draft.os.length === 0 && draft.recordings.length === 0) {
    return "Tick at least one OS statistic or recording.";
  }
  const byId = new Map(catalog.map((c) => [c.id, c]));
  for (const id of draft.recordings) {
    const entry = byId.get(id);
    if (!entry) continue;
    if (entry.enabled === false) {
      return `${entry.title}: ${entry.why_not || "Not available on this host."}`;
    }
    for (const [name, spec] of visibleOptions(entry)) {
      const value = optionValue(entry, name, draft.options, connectionPort);
      if ("type" in spec) {
        if (spec.required && value !== true) {
          return `${entry.title}: tick "${optionLabel(name)}" first.`;
        }
      } else {
        const n = Number(value);
        if (!Number.isInteger(n) || n < spec.min || n > spec.max) {
          return `${entry.title}: ${optionLabel(name)} must be a whole number from ${spec.min} to ${spec.max}.`;
        }
      }
    }
  }
  return "";
}

/** One-line summary of what is ticked (for the collapsed checklist summary). */
export function selectionSummary(draft: Pick<CollectDraft, "os" | "recordings">, catalog: readonly CatalogEntry[]): string {
  const parts: string[] = [];
  if (draft.os.length === OS_SECTIONS.length) parts.push("All OS statistics");
  else if (draft.os.length > 0) parts.push(`OS: ${draft.os.map((s) => OS_SECTION_LABELS[s]).join(", ")}`);
  if (draft.recordings.length > 0) {
    const byId = new Map(catalog.map((c) => [c.id, c.title]));
    const names = draft.recordings.map((id) => byId.get(id) || id);
    parts.push(names.length <= 2 ? names.join(", ") : `${names.length} recordings`);
  }
  return parts.length ? parts.join("; ") : "Nothing selected";
}

/** What one collection was started with, which can differ from the current ticks. */
export function collectionSelection(c: Pick<CollectionView, "os" | "items">): Pick<CollectDraft, "os" | "recordings"> {
  return { os: c.os?.sections ?? [], recordings: c.items.map((item) => item.catalog_id) };
}

/** Duration of a collection in seconds from its started_at and finished_at (or
 * nowMs while active); null when it ended and nothing says how long it took. */
export function collectionDurationSeconds(c: Pick<CollectionView, "state" | "created_at" | "started_at" | "finished_at">, nowMs = Date.now()): number | null {
  if (isTerminalCollection(c.state) && !c.finished_at) return null;
  const start = Date.parse(c.started_at || c.created_at);
  const end = c.finished_at ? Date.parse(c.finished_at) : nowMs;
  if (!Number.isFinite(start) || !Number.isFinite(end)) return 0;
  return Math.max(0, Math.round((end - start) / 1000));
}

/** Elapsed seconds for one recording item using its own started_at and ended_at. */
export function itemDurationSeconds(item: Pick<CollectionItem, "started_at" | "ended_at" | "seconds">, nowMs?: number): number | null {
  const start = item.started_at ? Date.parse(item.started_at) : NaN;
  const end = item.ended_at ? Date.parse(item.ended_at) : (nowMs ?? NaN);
  if (Number.isFinite(start) && Number.isFinite(end)) {
    return Math.max(0, Math.round((end - start) / 1000));
  }
  return item.seconds;
}

export type StatusParts = {
  phase: "idle" | "planning" | "planned" | "collecting" | "stopping" | "stop_failed" | "done" | "failed";
  /** Text before the ticking clock (or the full sentence when there is no ticking clock). */
  before: string;
  /** Ticking clock rendered inside aria-hidden so screen readers do not announce every second. */
  clock?: string;
  /** Text after the ticking clock. */
  after?: string;
  /** Stable sentence without the ticking clock. */
  announce: string;
  stopFailed?: boolean;
};

export function collectionStatus({
  collection,
  planning,
  stopping,
  hostName,
  nowMs = Date.now(),
}: {
  collection: CollectionView | null;
  planning?: boolean;
  stopping?: boolean;
  hostName?: string;
  nowMs?: number;
}): StatusParts {
  if (planning) {
    return { phase: "planning", before: "Checking the host...", announce: "Checking the host..." };
  }
  if (!collection) {
    return {
      phase: "idle",
      before: "Nothing is being collected on this host.",
      announce: "Nothing is being collected on this host.",
    };
  }
  if (collection.state === "planned") {
    return { phase: "planned", before: "Checking the host...", announce: "Checking the host..." };
  }
  if (!isTerminalCollection(collection.state) && collection.stop?.signal === "failed") {
    const msg = collection.stop.message || "Could not send the stop signal to the host.";
    return { phase: "stop_failed", before: msg, announce: msg, stopFailed: true };
  }
  if (stopping || collection.state === "stopping") {
    return {
      phase: "stopping",
      before: "Stopping. Finishing the results...",
      announce: "Stopping. Finishing the results...",
    };
  }
  if (collection.state === "collecting") {
    const start = Date.parse(collection.started_at || collection.created_at);
    const elapsed = Number.isFinite(start) ? Math.max(0, Math.floor((nowMs - start) / 1000)) : 0;
    const clock = formatClockDuration(elapsed);
    const limit = formatClockDuration(collection.limit_s);
    return {
      phase: "collecting",
      before: "Collecting for ",
      clock,
      after: `. Stops by itself at ${limit}.`,
      announce: `Collecting. Stops by itself at ${limit}.`,
    };
  }
  const host = collection.os?.report?.host?.hostname || collection.host || hostName || "this host";
  const seconds = collectionDurationSeconds(collection, nowMs);
  if (seconds === null) {
    const text = `Saved recording from ${host}.`;
    return { phase: "done", before: text, announce: text };
  }
  const dur = formatClockDuration(seconds);
  if (collection.state === "failed") {
    const text = `Collection failed on ${host} after ${dur}.`;
    return { phase: "failed", before: text, announce: text };
  }
  const reason =
    collection.ended_by === "user" ? ", stopped by you."
      : collection.ended_by === "limit" ? ", at its limit."
        : collection.ended_by === "finished" ? ", every recording ended."
          : collection.ended_by === "closed" ? ", connection closed."
            : collection.ended_by === "error" ? ", ended with an error."
              : ".";
  const text = `Collected ${dur} on ${host}${reason}`;
  return { phase: "done", before: text, announce: text };
}

/** A summary's server cursor says nothing about points loaded in this view. */
export function collectionCursor(collection: Pick<CollectionView, "os"> | undefined): number {
  return collection?.os?.points?.length ?? 0;
}

/** The list as the server gave it, plus the collections learned about after it
 * was made. `removed` holds what this view deleted or found gone: an older
 * answer never brings it back. */
export function reconcileCollectionList(
  current: readonly CollectionView[],
  answer: { seq: number; collections: readonly CollectionView[] },
  removed: ReadonlySet<string>,
): CollectionView[] {
  const held = new Map(current.map((c) => [c.collection_id, c]));
  const returned = new Set(answer.collections.map((c) => c.collection_id));
  return [
    ...answer.collections.filter((c) => !removed.has(c.collection_id))
      .map((c) => mergeCollection(held.get(c.collection_id), c)),
    ...current.filter((c) => !returned.has(c.collection_id) && c.seq > answer.seq),
  ];
}

/** Peak utilization over the whole window, then peak combined throughput,
 * then device name. Missing readings rank below measured idle devices. */
export function rankDisks(points: readonly SeriesPoint[]): string[] {
  const peaks = new Map<string, { util: number; throughput: number }>();
  const finite = (v: number | null) => typeof v === "number" && Number.isFinite(v) ? v : null;
  for (const point of points) for (const [name, disk] of Object.entries(point.disks ?? {})) {
    const prior = peaks.get(name) ?? { util: -1, throughput: -1 };
    const read = finite(disk.read_kib_per_s);
    const write = finite(disk.write_kib_per_s);
    peaks.set(name, {
      util: Math.max(prior.util, finite(disk.util_pct) ?? -1),
      throughput: Math.max(prior.throughput, read === null && write === null ? -1 : (read ?? 0) + (write ?? 0)),
    });
  }
  return [...peaks.keys()].sort((a, b) => peaks.get(b)!.util - peaks.get(a)!.util ||
    peaks.get(b)!.throughput - peaks.get(a)!.throughput || (a < b ? -1 : a > b ? 1 : 0));
}

const clock = (iso: string | null | undefined) => {
  const t = iso ? Date.parse(iso) : NaN;
  return Number.isFinite(t) ? new Date(t).toLocaleTimeString() : "";
};

/** The sentence under a finished collection about its SQL context. Server-derived:
 * read every field as optional and never throw on a missing or malformed one. */
export function contextNote(
  context: RecordingContext | null | undefined,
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
  const from = clock(context.started_at);
  const to = clock(context.ended_at);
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
  return { text: `SQL context${span}: ${parts.join("; ")}.`, title: note || undefined, link: true };
}

/** Null is an explicit sample-only recording. The renderer uses thousandths
 * internally for widths; these coordinates represent counts, never duration. */
export function recordingFlameData(result: StacksResult, durationS: number | null, title: string) {
  const data = foldStacks(result, durationS ?? 0, title);
  if (durationS !== null) return data;
  const total = result.stacks.reduce((sum, stack) => sum +
    (Number.isFinite(stack.count) && stack.count > 0 ? stack.count : 0), 0);
  data.display_unit = "samples";
  data.timing_available = false;
  data.metrics_meta.self_time.unit = "samples";
  data.metrics_meta.total_time.unit = "samples";
  for (const node of data.nodes) {
    node.self_ms = (node.self_ms ?? 0) * total / 1_000_000;
    node.total_ms = (node.total_ms ?? 0) * total / 1_000_000;
  }
  return data;
}

/** Text for the sample-only chart, including its accessible frame labels. */
export function sampleFrameLabel(label: string, samples: number, total: number): string {
  return `${label} (${Math.round(samples).toLocaleString("en-US")} samples, ${total > 0 ? (100 * samples / total).toFixed(2) : "0.00"}%)`;
}

/** Merge incremental OS series points received for request `after`. */
export function mergeSeriesPoints(
  existing: readonly SeriesPoint[],
  incoming: readonly SeriesPoint[] | undefined,
  after: number,
  nextHint?: number,
): { points: SeriesPoint[]; next: number } {
  // Points after some this view does not hold: the next read asks from the start.
  if (after > existing.length) return { points: [...existing], next: Math.max(existing.length, nextHint ?? 0) };
  const safeAfter = Math.max(0, after);
  if (!incoming || incoming.length === 0) {
    const next = Math.max(existing.length, nextHint ?? 0);
    return { points: [...existing], next };
  }
  // Ignore a stale response that does not advance past what we already hold
  // unless it starts from 0 with at least as many points.
  if (safeAfter + incoming.length <= existing.length && !(safeAfter === 0 && incoming.length === existing.length)) {
    return { points: [...existing], next: Math.max(existing.length, nextHint ?? 0) };
  }
  const merged = [...existing.slice(0, safeAfter), ...incoming];
  const next = Math.max(merged.length, nextHint ?? 0);
  return { points: merged, next };
}

/** Merge a server answer into the local view. Answers can arrive in another
 * order than the server made them, so each half changes only with a newer one:
 * the summary every answer carries, and the points, reports and context only a
 * detail carries (a list never does). `after` is the first point asked for. */
export function mergeCollection(
  existing: CollectionView | undefined,
  incoming: CollectionView,
  after = 0,
): CollectionView {
  const summary = existing && existing.seq > incoming.seq ? existing : incoming;
  const isDetail = incoming.context !== undefined;
  const takeDetail = isDetail && incoming.seq >= (existing?.detail_seq ?? 0);
  const detail = takeDetail ? incoming : existing;
  const points = takeDetail
    ? mergeSeriesPoints(existing?.os?.points ?? [], incoming.os?.points, after).points
    : existing?.os?.points;
  return {
    ...existing,
    ...summary,
    detail_seq: takeDetail ? incoming.seq : existing?.detail_seq,
    context: detail?.context ?? null,
    os: summary.os && {
      ...summary.os,
      points,
      next: Math.max(points?.length ?? 0, summary.os.next ?? 0),
      report: detail?.os?.report ?? null,
      family: detail?.os?.family ?? null,
    },
  };
}

export type SamplePoint = { x: number; y: number | null; index: number };

/** Min/max buckets with a budget for gap markers. At most two numeric
 * points per bucket need two separators, plus a possible leading separator.
 * Scanning selected indexes in input order also preserves cross-bucket gaps.
 * Budgets below five cannot represent two extrema and all three possible
 * gaps; in that case return only a gap, never a misleading connecting line. */
export function downsampleSeries(points: readonly SamplePoint[], maxPoints = 300): SamplePoint[] {
  const limit = Number.isFinite(maxPoints) ? Math.max(0, Math.floor(maxPoints)) : 300;
  if (limit === 0) return [];
  if (points.length <= limit) return [...points];
  const gap = (p: SamplePoint) => p.y === null || !Number.isFinite(p.y);
  const buckets = Math.max(1, Math.floor((limit - 1) / 4));
  const kept = new Set<number>();
  for (let b = 0; b < buckets; b++) {
    const start = Math.floor(b * points.length / buckets);
    const end = Math.floor((b + 1) * points.length / buckets);
    let min = -1;
    let max = -1;
    for (let i = start; i < end; i++) {
      if (gap(points[i])) continue;
      if (min < 0 || points[i].y! < points[min].y!) min = i;
      if (max < 0 || points[i].y! > points[max].y!) max = i;
    }
    if (min >= 0) kept.add(min);
    if (max >= 0) kept.add(max);
  }
  const out: SamplePoint[] = [];
  let pendingGap: SamplePoint | null = null;
  for (let i = 0; i < points.length; i++) {
    if (gap(points[i]) && !pendingGap) pendingGap = { ...points[i], y: null };
    if (!kept.has(i)) continue;
    if (pendingGap) { out.push(pendingGap); pendingGap = null; }
    out.push(points[i]);
  }
  if (pendingGap) out.push(pendingGap);
  if (out.length <= limit) return out;
  // Only possible for tiny budgets. A marker is safer than losing a break.
  return out.filter(gap).slice(0, 1);
}
