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
  type SeriesPoint,
  type TracePlanRequest,
} from "./hostTypes";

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

/** Merge incremental OS series points received for request `after`. */
export function mergeSeriesPoints(
  existing: readonly SeriesPoint[],
  incoming: readonly SeriesPoint[] | undefined,
  after: number,
  nextHint?: number,
): { points: SeriesPoint[]; next: number } {
  const safeAfter = Math.max(0, Math.min(after, existing.length));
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

/** Merge a `/api/remote/trace/get` or `/stop` view into an existing local view,
 * preserving previously fetched series points and final report when omitted. */
export function mergeCollectionView(
  existing: CollectionView | undefined,
  incoming: CollectionView,
  after = 0,
): CollectionView {
  if (!existing) {
    if (!incoming.os) return incoming;
    const pts = incoming.os.points ?? [];
    const next = Math.max(pts.length, incoming.os.next ?? 0);
    return { ...incoming, os: { ...incoming.os, points: pts, next } };
  }
  let os = incoming.os;
  if (incoming.os) {
    const prevPoints = existing.os?.points ?? [];
    const hasIncomingPoints = Array.isArray(incoming.os.points);
    const merged = hasIncomingPoints
      ? mergeSeriesPoints(prevPoints, incoming.os.points, after, incoming.os.next)
      : { points: [...prevPoints], next: Math.max(prevPoints.length, incoming.os.next ?? existing.os?.next ?? 0) };
    os = {
      ...existing.os,
      ...incoming.os,
      points: merged.points,
      next: merged.next,
      report: incoming.os.report !== undefined ? incoming.os.report : existing.os?.report ?? null,
      family: incoming.os.family !== undefined ? incoming.os.family : existing.os?.family ?? null,
    };
  } else if (existing.os && incoming.os === undefined) {
    os = existing.os;
  }
  return {
    ...existing,
    ...incoming,
    os,
    context: incoming.context !== undefined ? incoming.context : existing.context,
  };
}

/** Merge a `/api/remote/trace/list` summary into a locally held view without
 * wiping points, reports, or context already fetched by `/get`. */
export function mergeCollectionSummary(
  existing: CollectionView | undefined,
  summary: CollectionView,
): CollectionView {
  if (!existing) return summary;
  const os = summary.os
    ? {
        ...summary.os,
        points: summary.os.points !== undefined ? summary.os.points : existing.os?.points,
        next: summary.os.next !== undefined ? summary.os.next : existing.os?.next,
        report: summary.os.report !== undefined ? summary.os.report : existing.os?.report,
        family: summary.os.family !== undefined ? summary.os.family : existing.os?.family,
      }
    : summary.os;
  return {
    ...existing,
    ...summary,
    os,
    context: summary.context !== undefined && summary.context !== null ? summary.context : existing.context,
  };
}

export type SamplePoint = { x: number; y: number | null; index: number };

/** Min/max bucket downsampling for line charts: keeps at most `maxPoints`
 * drawn points while preserving every bucket's min and max peaks in x-order
 * and never bridging null gaps (nor turning null into 0). */
export function downsampleSeries(points: readonly SamplePoint[], maxPoints = 300): SamplePoint[] {
  const limit = Math.max(4, Math.floor(maxPoints));
  if (points.length <= limit) return [...points];
  // Reserve 2 points per bucket (min and max) so output stays at or below limit.
  const buckets = Math.max(2, Math.floor(limit / 2));
  const out: SamplePoint[] = [];
  for (let b = 0; b < buckets; b++) {
    const start = Math.floor((b * points.length) / buckets);
    const end = Math.floor(((b + 1) * points.length) / buckets);
    if (start >= end) continue;
    let minPt: SamplePoint | null = null;
    let maxPt: SamplePoint | null = null;
    let minPos = -1;
    let maxPos = -1;
    let leadingNull: SamplePoint | null = null;
    let trailingNull: SamplePoint | null = null;
    for (let i = start; i < end; i++) {
      const p = points[i];
      if (p.y === null || !Number.isFinite(p.y)) {
        if (!minPt) leadingNull = p;
        else trailingNull = p;
        continue;
      }
      if (!minPt || p.y < (minPt.y as number)) { minPt = p; minPos = i; }
      if (!maxPt || p.y > (maxPt.y as number)) { maxPt = p; maxPos = i; }
    }
    if (!minPt || !maxPt) {
      // Whole bucket is null: emit one gap marker.
      if (out.length === 0 || out[out.length - 1].y !== null) {
        out.push({ x: points[start].x, y: null, index: points[start].index });
      }
      continue;
    }
    if (leadingNull && out.length > 0 && out[out.length - 1].y !== null) {
      out.push({ x: leadingNull.x, y: null, index: leadingNull.index });
    }
    const ordered: [SamplePoint, number][] = minPos === maxPos
      ? [[minPt, minPos]]
      : minPos < maxPos
        ? [[minPt, minPos], [maxPt, maxPos]]
        : [[maxPt, maxPos], [minPt, minPos]];
    // If there is a null strictly between the two chosen points, preserve the break.
    if (ordered.length === 2) {
      let gapBetween: SamplePoint | null = null;
      for (let i = ordered[0][1] + 1; i < ordered[1][1]; i++) {
        const candidate = points[i];
        if (candidate.y === null || !Number.isFinite(candidate.y)) {
          gapBetween = candidate;
          break;
        }
      }
      out.push(ordered[0][0]);
      if (gapBetween) out.push({ x: gapBetween.x, y: null, index: gapBetween.index });
      out.push(ordered[1][0]);
    } else {
      out.push(ordered[0][0]);
    }
    if (trailingNull && b + 1 < buckets) {
      out.push({ x: trailingNull.x, y: null, index: trailingNull.index });
    }
  }
  return out;
}
