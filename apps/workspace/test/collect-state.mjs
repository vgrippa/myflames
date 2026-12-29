// Unit tests for collectState.ts (status sentences, selection rules, option
// defaults and validation, point merging, bucket downsampling). Run: node test/collect-state.mjs
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import { transformWithEsbuild } from "vite";

// Bundle hostTypes + collectState in memory (no browser or build needed).
const hostTypesSrc = await fs.readFile(new URL("../src/hostTypes.ts", import.meta.url), "utf8");
const stateSrc = await fs.readFile(new URL("../src/collectState.ts", import.meta.url), "utf8");
const typesJs = (await transformWithEsbuild(hostTypesSrc, "hostTypes.ts", { loader: "ts", format: "esm", target: "es2020" })).code;
const typesUrl = "data:text/javascript;base64," + Buffer.from(typesJs).toString("base64");
const patchedStateSrc = stateSrc.replace(/from\s+"\.\/hostTypes"/, `from "${typesUrl}"`);
const stateJs = (await transformWithEsbuild(patchedStateSrc, "collectState.ts", { loader: "ts", format: "esm", target: "es2020" })).code;
const mod = await import("data:text/javascript;base64," + Buffer.from(stateJs).toString("base64"));

const {
  defaultDraft,
  osAllState,
  toggleAllOs,
  toggleOsSection,
  recordingsAllState,
  toggleAllRecordings,
  toggleRecording,
  pruneDisabledRecordings,
  collectionSelection,
  collectionDurationSeconds,
  newestFirst,
  whenLabel,
  selectionSummary,
  visibleOptions,
  optionValue,
  buildPlanRequest,
  startBlocker,
  formatMaxDuration,
  formatClockDuration,
  itemDurationSeconds,
  collectionStatus,
  mergeSeriesPoints,
  mergeCollectionView,
  mergeCollectionSummary,
  downsampleSeries,
} = mod;

const catalog = [
  {
    id: "cpu_profile",
    title: "CPU profile",
    question: "Where does mysqld spend CPU?",
    kind: "stacks",
    overhead: "low",
    enabled: true,
    why_not: null,
    options: { seconds: { min: 5, max: 120, default: 30 } },
  },
  {
    id: "off_cpu",
    title: "Off-CPU wait",
    question: "Where do threads block?",
    kind: "stacks",
    overhead: "low",
    enabled: false,
    why_not: "Needs kernel BTF.",
    options: { seconds: { min: 5, max: 120, default: 30 } },
  },
  {
    id: "tcp_sessions",
    title: "TCP sessions",
    question: "Who opens TCP connections?",
    kind: "table",
    overhead: "low",
    enabled: null,
    why_not: null,
    options: { seconds: { min: 5, max: 600, default: 30 }, port: { min: 1, max: 65535, default: 3306 } },
  },
  {
    id: "slow_fs_ops",
    title: "Slow file reads/writes",
    question: "Which file operations were slow?",
    kind: "events",
    overhead: "medium",
    enabled: true,
    why_not: null,
    options: { seconds: { min: 5, max: 120, default: 30 }, min_ms: { min: 1, max: 5000, default: 10 } },
  },
  {
    id: "syscalls",
    title: "Syscall summary",
    question: "Which syscalls run?",
    kind: "table",
    overhead: "high",
    enabled: true,
    why_not: null,
    options: { seconds: { min: 5, max: 30, default: 10 }, acknowledge_overhead: { type: "bool", required: true } },
  },
];

// ---- 1. Defaults and OS selection rules --------------------------------------
const draft = defaultDraft();
assert.deepEqual(draft.os, ["cpu", "memory", "pressure", "disks", "network", "threads"]);
assert.deepEqual(draft.recordings, []);
assert.equal(draft.limit_s, 300);
assert.equal(draft.interval_s, 5);
assert.equal(osAllState(draft.os), "all");
const partialOs = toggleOsSection(draft.os, "network");
assert.equal(osAllState(partialOs), "some");
assert.deepEqual(toggleAllOs(partialOs), ["cpu", "memory", "pressure", "disks", "network", "threads"]);
assert.deepEqual(toggleAllOs(draft.os), []);
assert.equal(osAllState([]), "none");

// ---- 2. Recordings selection rules -------------------------------------------
assert.equal(recordingsAllState([], catalog), "none");
const allRecs = toggleAllRecordings([], catalog);
// Skips disabled (off_cpu) and Syscall summary (must be ticked by hand).
// Includes enabled: null (unchecked host) and enabled: true.
assert.deepEqual(allRecs, ["cpu_profile", "tcp_sessions", "slow_fs_ops"]);
assert.equal(recordingsAllState(allRecs, catalog), "all");
assert.deepEqual(toggleAllRecordings(allRecs, catalog), []);
// Hand-ticking syscalls makes parent indeterminate ("some"), and clicking All keeps syscalls while ticking eligible.
const onlySyscalls = toggleRecording([], "syscalls", catalog);
assert.equal(recordingsAllState(onlySyscalls, catalog), "some");
const allPlusSyscalls = toggleAllRecordings(onlySyscalls, catalog);
assert.deepEqual(allPlusSyscalls, ["cpu_profile", "tcp_sessions", "slow_fs_ops", "syscalls"]);
assert.equal(recordingsAllState(allPlusSyscalls, catalog), "all");
// Pruning drops entries confirmed disabled.
assert.deepEqual(pruneDisabledRecordings(["cpu_profile", "off_cpu", "syscalls"], catalog), ["cpu_profile", "syscalls"]);

// ---- 3. Options, port fill, seconds omitted, validation ----------------------
assert.deepEqual(visibleOptions(catalog[0]), []);
assert.deepEqual(visibleOptions(catalog[2]).map(([k]) => k), ["port"]);
assert.equal(optionValue(catalog[2], "port", {}, 3307), 3307, "port starts filled from connection port");
assert.equal(optionValue(catalog[2], "port", {}, null), 3306, "falls back to catalog default");
assert.equal(optionValue(catalog[2], "port", { tcp_sessions: { port: 4000 } }, 3307), 4000, "explicit user edit wins");
const planReq = buildPlanRequest(
  { ...draft, recordings: ["cpu_profile", "tcp_sessions", "slow_fs_ops"] },
  catalog,
  3308,
);
assert.deepEqual(planReq.recordings, [
  { catalog_id: "cpu_profile", options: {} },
  { catalog_id: "tcp_sessions", options: { port: 3308 } },
  { catalog_id: "slow_fs_ops", options: { min_ms: 10 } },
]);
for (const r of planReq.recordings) assert.equal("seconds" in r.options, false, "seconds never sent");

assert.match(startBlocker({ draft: { ...draft, os: [], recordings: [] }, catalog }), /Tick at least one/);
assert.match(startBlocker({ draft: { ...draft, recordings: ["syscalls"] }, catalog }), /I accept the high overhead/);
assert.equal(startBlocker({
  draft: { ...draft, recordings: ["syscalls"], options: { syscalls: { acknowledge_overhead: true } } },
  catalog,
}), "");
assert.match(startBlocker({
  draft: { ...draft, recordings: ["slow_fs_ops"], options: { slow_fs_ops: { min_ms: 99999 } } },
  catalog,
}), /whole number from 1 to 5000/);
assert.match(startBlocker({ draft, catalog, hasActive: true }), /already running/);
assert.match(startBlocker({ draft, catalog, gateReason: "Not linked." }), /Not linked\./);

// ---- 4. Duration and status sentences ----------------------------------------
assert.equal(formatClockDuration(0), "0:00");
assert.equal(formatClockDuration(42), "0:42");
assert.equal(formatClockDuration(300), "5:00");
assert.equal(formatClockDuration(3600), "60:00");
assert.equal(formatMaxDuration(30), "up to 30 s");
assert.equal(formatMaxDuration(120), "up to 2 min");
assert.equal(formatMaxDuration(600), "up to 10 min");
assert.equal(itemDurationSeconds({ started_at: "2026-12-29T10:00:00Z", ended_at: "2026-12-29T10:00:41Z", seconds: 120 }), 41);

assert.equal(collectionStatus({ collection: null }).before, "Nothing is being collected on this host.");
assert.equal(collectionStatus({ collection: null, planning: true }).before, "Checking the host...");
const baseCol = {
  collection_id: "col-1",
  state: "collecting",
  ended_by: null,
  created_at: "2026-12-29T10:00:00Z",
  started_at: "2026-12-29T10:00:00Z",
  finished_at: null,
  limit_s: 300,
  interval_s: 5,
  stop: { requested_at: null, signal: null, message: null, ends_by: null },
  os: null,
  items: [],
  context: null,
  saved: false,
  audit_id: null,
  host: "lx-gal1",
};
const liveStatus = collectionStatus({ collection: baseCol, nowMs: Date.parse("2026-12-29T10:00:42Z") });
assert.equal(`${liveStatus.before}${liveStatus.clock}${liveStatus.after}`, "Collecting for 0:42. Stops by itself at 5:00.");
assert.equal(liveStatus.clock, "0:42");
assert.equal(liveStatus.announce, "Collecting. Stops by itself at 5:00.");

assert.equal(
  collectionStatus({ collection: { ...baseCol, state: "stopping" } }).before,
  "Stopping. Finishing the results...",
);
const failStop = collectionStatus({
  collection: {
    ...baseCol,
    state: "stopping",
    stop: { requested_at: "2026-12-29T10:00:40Z", signal: "failed", message: "SSH timed out sending kill -0.", ends_by: "2026-12-29T10:02:00Z" },
  },
});
assert.equal(failStop.stopFailed, true);
assert.equal(failStop.before, "SSH timed out sending kill -0.");

assert.equal(
  collectionStatus({
    collection: { ...baseCol, state: "done", ended_by: "user", finished_at: "2026-12-29T10:00:42Z" },
  }).before,
  "Collected 0:42 on lx-gal1, stopped by you.",
);
assert.equal(
  collectionStatus({
    collection: { ...baseCol, state: "done", ended_by: "limit", finished_at: "2026-12-29T10:05:00Z" },
  }).before,
  "Collected 5:00 on lx-gal1, at its limit.",
);
assert.equal(
  collectionStatus({
    collection: { ...baseCol, state: "done", ended_by: "finished", finished_at: "2026-12-29T10:01:00Z" },
  }).before,
  "Collected 1:00 on lx-gal1, every recording ended.",
);

// ---- 5. Incremental point merging and view merging ---------------------------
const p0 = { at: "2026-12-29T10:00:05Z", s: 5, cpu_busy_pct: 20 };
const p1 = { at: "2026-12-29T10:00:10Z", s: 10, cpu_busy_pct: 35 };
const p2 = { at: "2026-12-29T10:00:15Z", s: 15, cpu_busy_pct: 40 };
let merged = mergeSeriesPoints([], [p0, p1], 0, 2);
assert.deepEqual(merged, { points: [p0, p1], next: 2 });
merged = mergeSeriesPoints(merged.points, [p2], 2, 3);
assert.deepEqual(merged, { points: [p0, p1, p2], next: 3 });
// Duplicate / stale poll ignored.
const stale = mergeSeriesPoints(merged.points, [p1], 1, 2);
assert.deepEqual(stale, { points: [p0, p1, p2], next: 3 });

const existingView = {
  ...baseCol,
  os: { state: "sampling", sections: ["cpu"], points: [p0, p1], next: 2, report: null, family: null, message: null, late_samples: 0 },
};
const updatedView = mergeCollectionView(existingView, {
  ...baseCol,
  os: { state: "sampling", sections: ["cpu"], points: [p2], next: 3, report: null, family: null, message: null, late_samples: 0 },
}, 2);
assert.equal(updatedView.os.points.length, 3);
assert.equal(updatedView.os.next, 3);
// List summary without points preserves already fetched points.
const fromSummary = mergeCollectionSummary(updatedView, {
  ...baseCol,
  saved: true,
  os: { state: "sampling", sections: ["cpu"] },
});
assert.equal(fromSummary.saved, true);
assert.equal(fromSummary.os.points.length, 3);

// ---- 6. Bucket downsampling preserves peaks and null gaps --------------------
const shortSeries = [{ x: 0, y: 10, index: 0 }, { x: 5, y: null, index: 1 }, { x: 10, y: 20, index: 2 }];
assert.deepEqual(downsampleSeries(shortSeries, 300), shortSeries);

// 1,000 points with one sharp spike (99) and one deep drop (1) and a null gap in the middle.
const bigSeries = Array.from({ length: 1000 }, (_, i) => {
  if (i >= 500 && i <= 520) return { x: i * 2, y: null, index: i };
  if (i === 234) return { x: i * 2, y: 99, index: i };
  if (i === 777) return { x: i * 2, y: 1, index: i };
  return { x: i * 2, y: 40 + (i % 5), index: i };
});
const down = downsampleSeries(bigSeries, 300);
const drawnNumeric = down.filter((p) => p.y !== null);
assert.ok(drawnNumeric.length <= 300, `drawn numeric points ${drawnNumeric.length} <= 300`);
assert.ok(drawnNumeric.some((p) => p.y === 99), "spike peak preserved");
assert.ok(drawnNumeric.some((p) => p.y === 1), "valley min preserved");
assert.ok(down.some((p) => p.y === null && p.x >= 1000 && p.x <= 1040), "null gap preserved, never zero or bridged");
assert.ok(drawnNumeric.every((p) => p.y !== 0), "null never turned into zero");
// Strictly non-decreasing x order.
for (let i = 1; i < down.length; i++) assert.ok(down[i].x >= down[i - 1].x, "x order preserved");

// ---- 7. The summary line describes the running collection, not the ticks -------
const running = { os: { sections: ["cpu", "disks"] }, items: [{ catalog_id: "cpu_profile" }] };
assert.equal(selectionSummary(collectionSelection(running), [{ id: "cpu_profile", title: "CPU profile" }]), "OS: CPU, Disks; CPU profile");
assert.equal(selectionSummary(collectionSelection({ os: null, items: [{ catalog_id: "cpu_profile" }] }), []), "cpu_profile");

// ---- 8. A recording saved by 3.8.0 or 3.8.1 has no times: never counted up to now
const legacy = { ...baseCol, state: "done", ended_by: "finished", created_at: "2026-12-20T10:00:00+00:00",
  started_at: null, finished_at: null, limit_s: null, interval_s: null, os: null, saved: true, host: "db1" };
assert.equal(collectionDurationSeconds(legacy), null);
assert.equal(collectionStatus({ collection: legacy }).before, "Saved recording from db1.");
assert.deepEqual(newestFirst([{ created_at: "2026-12-01T00:00:00Z" }, { created_at: "2026-12-03T00:00:00Z" }, { created_at: "2026-12-02T00:00:00Z" }])
  .map((c) => c.created_at.slice(8, 10)), ["03", "02", "01"]);
const noon = new Date(2026, 11, 29, 12, 0, 0);
assert.equal(whenLabel(noon.toISOString(), noon.getTime()), noon.toLocaleTimeString(), "today shows the time only");
assert.equal(whenLabel(noon.toISOString(), noon.getTime() + 86400000), `${noon.toLocaleDateString()} ${noon.toLocaleTimeString()}`);

console.log("collect-state: ok");
