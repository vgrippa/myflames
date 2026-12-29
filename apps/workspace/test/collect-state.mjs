// Unit tests for collectState.ts (status sentences, selection rules, option
// defaults and validation, point merging, bucket downsampling). Run: node test/collect-state.mjs
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

// Bundle collectState with its imports in memory (no browser or workspace build needed).
const { outputFiles } = await build({
  entryPoints: [fileURLToPath(new URL("../src/collectState.ts", import.meta.url))],
  bundle: true, write: false, format: "esm", target: "es2020",
});
const mod = await import("data:text/javascript;base64," + Buffer.from(outputFiles[0].contents).toString("base64"));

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
  mergeCollection,
  downsampleSeries,
  collectionCursor,
  reconcileCollectionList,
  rankDisks,
  contextNote,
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

// `seq` is the server's order of its answers. A detail has a context key, a list entry does not.
const osPart = { state: "sampling", sections: ["cpu"], points: [p0, p1], next: 2, report: null, family: null, message: null, late_samples: 0 };
const listed = (view, seq, change = {}) => {
  const { context, detail_seq, os, ...rest } = view;
  const { points, report, family, ...part } = os ?? {};
  return { ...rest, os: os && part, ...change, seq };
};
const existingView = mergeCollection(undefined, { ...baseCol, seq: 10, context: null, os: osPart });
assert.deepEqual([existingView.os.points, existingView.detail_seq], [[p0, p1], 10]);
const updatedView = mergeCollection(existingView, { ...baseCol, seq: 20, context: null, os: { ...osPart, points: [p2], next: 3 } }, 2);
assert.equal(updatedView.os.points.length, 3);
assert.equal(updatedView.os.next, 3);
// List summary without points preserves already fetched points.
const fromSummary = mergeCollection(updatedView, listed(updatedView, 30, { saved: true }));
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

// ---- 9. Answers apply in the order the server made them, whatever order they arrive in ----
const none = new Set();
const ids = (list) => list.map((c) => c.collection_id);
const old = { ...baseCol, collection_id: "old", state: "done", seq: 5 };
const started = { ...existingView, collection_id: "started", seq: 12 };
assert.deepEqual(ids(reconcileCollectionList([old, started], { seq: 11, collections: [] }, none)), ["started"],
  "a list made before Start drops what expired and keeps the new collection");
assert.deepEqual(reconcileCollectionList([started], { seq: 13, collections: [] }, none), [],
  "a list made later than our last answer is right about what is gone");
assert.deepEqual(reconcileCollectionList([], { seq: 13, collections: [listed(existingView, 13)] }, new Set([existingView.collection_id])), [],
  "a deleted collection never comes back with an older list");

const report = { interval_s: 5 }, family = { diagnostics: [] };
const item = (state) => ({ catalog_id: "cpu_profile", state, has_result: state === "done" });
const stopInfo = (signal) => ({ requested_at: signal && "2026-12-29T10:00:14Z", signal, message: null, ends_by: null });
const stopping = mergeCollection(updatedView, { ...baseCol, seq: 40, state: "stopping", stop: stopInfo("failed"), items: [item("done")],
  context: { queries: [] }, os: { ...osPart, state: "done", points: [], next: 3, report, family } }, 3);
const late = { ...baseCol, seq: 35, state: "collecting", stop: stopInfo(null), items: [item("running")], context: null, os: { ...osPart, points: [p2], next: 3 } };
for (const [name, answer] of [["detail", late], ["list entry", listed(late, 35)]]) {
  const after = mergeCollection(stopping, answer, 2);
  assert.deepEqual(after, stopping, `an older ${name} changes nothing: state, stop, items, report and context stay`);
}
const done = mergeCollection(stopping, { ...stopping, seq: 50, state: "done", os: { ...stopping.os, points: [] } }, 3);
assert.deepEqual([done.state, done.os.points.length, done.os.report], ["done", 3, report]);
const kept = mergeCollection(done, { ...done, seq: 60, saved: true }, 0);
assert.equal(mergeCollection(kept, { ...done, seq: 55 }, 0).saved, true, "a read sent before Keep does not undo it");
// The list can overtake the detail: its newer summary stays, and the detail still brings its half.
const listFirst = mergeCollection(updatedView, listed(done, 70, { saved: true }));
assert.deepEqual([listFirst.state, listFirst.os.report], ["done", null]);
const both = mergeCollection(listFirst, { ...done, seq: 65, os: { ...done.os, points: [] } }, 3);
assert.deepEqual([both.state, both.saved, both.os.points.length, both.os.report, both.context], ["done", true, 3, report, { queries: [] }]);
// Two reads of one running collection, answered in the other order.
const second = mergeCollection(existingView, { ...baseCol, seq: 22, context: null, os: { ...osPart, points: [p2], next: 3 } }, 2);
assert.deepEqual(mergeCollection(second, { ...baseCol, seq: 21, context: null, os: { ...osPart, points: [], next: 2 } }, 2), second);
assert.equal(mergeCollection(undefined, { ...baseCol, seq: 1, context: null, os: null }).os, null);
// Points after some this view does not hold are not moved to the start: the next read begins at 0.
const cut = mergeCollection(undefined, { ...baseCol, seq: 9, context: null, os: { ...osPart, points: [p2], next: 3 } }, 2);
assert.deepEqual([cut.os.points, collectionCursor(cut)], [[], 0]);

// ---- 10. First read failure never advances the local cursor ------------------
const summaryOnly = mergeCollection(undefined, listed({ ...existingView, os: { ...osPart, next: 99 } }, 10));
assert.equal(collectionCursor(summaryOnly), 0);
assert.equal(collectionCursor(undefined), 0);
assert.equal(collectionCursor(baseCol), 0);
let reopened = summaryOnly;
const cursors = [];
for (let attempt = 0; attempt < 2; attempt++) {
  const after = collectionCursor(reopened);
  cursors.push(after);
  try {
    if (attempt === 0) throw new Error("first read failed");
    reopened = mergeCollection(reopened, updatedView, after);
  } catch (error) {
    assert.equal(error.message, "first read failed");
  }
}
assert.deepEqual(cursors, [0, 0]);
assert.deepEqual(reopened.os.points, [p0, p1, p2]);
assert.equal(collectionCursor({ ...reopened, os: { ...reopened.os, next: 999 } }), 3);

// ---- 11. Disk order uses the entire window, throughput ties, then name -------
const disk = (util, read = 0, write = 0) => ({ util_pct: util, read_kib_per_s: read,
  write_kib_per_s: write, read_await_ms: null, write_await_ms: null });
const diskPoints = [
  { ...p0, disks: { first: disk(1), z: disk(90, 4, 6), a: disk(90, 9, 1), busy: disk(99), unknown: disk(null, null, null) } },
  { ...p1, disks: { busy: disk(2), throughput: disk(90, 6, 5), z: disk(1), idle: disk(0) } },
];
assert.deepEqual(rankDisks(diskPoints), ["busy", "throughput", "a", "z", "first", "idle", "unknown"]);
assert.deepEqual(rankDisks([]), []);
assert.deepEqual(rankDisks([{ ...p0, disks: { nan: disk(NaN), idle: disk(0) } }]), ["idle", "nan"]);

// ---- 12. Regression: a null before both extrema must not be emitted after them
const regression = Array.from({ length: 600 }, (_, i) => ({ x: i, index: i, y: 2 }));
[2, null, 1, 3].forEach((y, i) => { regression[i + 4].y = y; });
const regressionDown = downsampleSeries(regression, 300);
for (let i = 1; i < regressionDown.length; i++) assert.ok(regressionDown[i - 1].index < regressionDown[i].index);
assert.ok(regressionDown.some((p) => p.index === 6));
assert.ok(regressionDown.some((p) => p.index === 7));
assert.ok(regressionDown.some((p) => p.index === 5 && p.y === null));

// Deterministic property-style coverage of limits, input order, every bucket's
// extrema and gaps, including leading/trailing nulls and cross-bucket gaps.
let seed = 20261229;
const random = () => { seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0; return seed / 2 ** 32; };
for (let trial = 0; trial < 250; trial++) {
  const size = 20 + Math.floor(random() * 1800);
  const limit = 5 + Math.floor(random() * 320);
  const input = Array.from({ length: size }, (_, index) => ({ index, x: index * 2,
    y: random() < 0.35 ? null : Math.floor(random() * 1000) - 300 }));
  const output = downsampleSeries(input, limit);
  assert.ok(output.length <= limit, `trial ${trial}: total point budget`);
  for (let i = 1; i < output.length; i++) assert.ok(output[i].index > output[i - 1].index, `trial ${trial}: order`);
  for (const point of output) assert.deepEqual(point, input[point.index]);
  const numeric = output.filter((p) => p.y !== null);
  for (let i = 1; i < numeric.length; i++) {
    const left = numeric[i - 1].index, right = numeric[i].index;
    if (input.slice(left + 1, right).some((p) => p.y === null)) {
      assert.ok(output.some((p) => p.y === null && p.index > left && p.index < right), `trial ${trial}: gap`);
    }
  }
  if (numeric.length) {
    if (input.slice(0, numeric[0].index).some((p) => p.y === null)) assert.equal(output[0].y, null);
    if (input.slice(numeric.at(-1).index + 1).some((p) => p.y === null)) assert.equal(output.at(-1).y, null);
  }
  const buckets = size <= limit ? size : Math.max(1, Math.floor((limit - 1) / 4));
  for (let b = 0; b < buckets; b++) {
    const bucket = input.slice(Math.floor(b * size / buckets), Math.floor((b + 1) * size / buckets)).filter((p) => p.y !== null);
    if (!bucket.length) continue;
    const min = bucket.reduce((a, p) => p.y < a.y ? p : a);
    const max = bucket.reduce((a, p) => p.y > a.y ? p : a);
    assert.ok(output.some((p) => p.index === min.index), `trial ${trial}: bucket min`);
    assert.ok(output.some((p) => p.index === max.index), `trial ${trial}: bucket max`);
  }
}
for (const limit of [0, 1, 2, 3, 4]) assert.ok(downsampleSeries(regression, limit).length <= limit);
assert.deepEqual(downsampleSeries(Array.from({ length: 600 }, (_, index) => ({ x: index, index, y: null })), 300),
  [{ x: 0, index: 0, y: null }]);

// ---- 13. SQL context uses only its own optional sampling window -------------
const contexts = JSON.parse(await fs.readFile(new URL("../../../test/fixtures/host/recording-context.json", import.meta.url), "utf8"));
const contextFrom = new Date(contexts.partial.started_at).toLocaleTimeString();
const contextTo = new Date(contexts.partial.ended_at).toLocaleTimeString();
assert.equal(contextNote(contexts.partial).text,
  `SQL context (${contextFrom} to ${contextTo}): 1 top statement changed; 1 wait event changed.`);
for (const missing of [
  { started_at: undefined, ended_at: undefined }, { started_at: undefined }, { ended_at: undefined },
  { started_at: "bad" }, { ended_at: "bad" },
]) assert.equal(contextNote({ ...contexts.partial, ...missing }).text,
  "SQL context: 1 top statement changed; 1 wait event changed.");
assert.equal(contextNote(null).text, "");
assert.match(contextNote(contexts.unavailable).text, /^No SQL context/);

console.log("collect-state: ok");
