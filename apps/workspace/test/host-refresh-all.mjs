// Refresh all and OS and eBPF (Server.tsx hostRefreshes):
// (d) No OS collection or host read on this connection: skipped by Refresh all
//     (even when Health sees an open session or no_session).
// (a) Health records no_session, then an OS collection runs in OS and eBPF:
//     Refresh all includes OS and eBPF (open: false) and updates the section count.
// (b) A Health no_session read that started before an OS collection and arrives
//     after it does not stop Refresh all from refreshing OS and eBPF (open: false).
// (c) When /api/remote/host (open: false) answers with the backend no_session
//     refusal, Refresh all shows a plain non-error status for OS and eBPF,
//     keeps the previous report on screen, and never opens SSH.
// Every endpoint is mocked: no SSH, no host, no database.
import assert from "node:assert/strict";
import { connectionAction } from "./connection-helpers.mjs";
import { openRefreshMenu } from "./chrome-helpers.mjs";
import { load, open, pause } from "./perf-harness.mjs";

const hostReport = await load("host-report.json");
const readiness = await load("trace-readiness.json");
const staticCatalog = await load("trace-collection-catalog.json");
const osSeries = await load("trace-collection-os.json");
const health = await load("health-mysql-8.4.json");

const family = {
  family: "host",
  status: "ok",
  diagnostics: [
    {
      key: "host_swap",
      title: "Swap",
      status: "ok",
      state: null,
      headline: "No swap traffic",
      value: 0,
      unit: "pages/s",
      verdict: "The host is not swapping.",
      why: "Swapping mysqld pages makes queries stall.",
      rule: "Problem when pages move in and out.",
      numbers: [],
      settings: [],
      recommendation: null,
      sources: ["/proc/vmstat"],
      learn: null,
      link: null,
      trend: null,
    },
  ],
  metrics: [],
};

const noSession = {
  state: "no_session",
  reason: "The Remote management SSH session is not open, and Health never opens one.",
  link: null,
};

const profile = {
  id: "p-db1",
  name: "db1-prod",
  host: "db1.example",
  port: 3306,
  user: "reader",
  database: "",
  ssl_mode: "PREFERRED",
  ssl_ca: "",
  read_only: false,
  remember_password: true,
  has_saved_password: true,
  secret_backend: "vault",
  secret_backend_label: "myflames encrypted vault",
  type: "production",
  group: "",
};

const links = {
  links: [{ profile_id: "p-db1", ssh_connection_id: "ssh-abc", unit: "mysql.service", state: "linked" }],
};

let healthBody = { ...health, host: family };
let holdNextHealth = false;
let heldHealthRequest = null;
let heldHealthBody = null;
let healthCalls = 0;
let configCalls = 0;
let colSeq = 1;
let seq = Date.now(); // The server numbers its answers.
const collections = new Map();

const h = await open("/api/remote/host", "host-refresh-all", {
  "/api/profiles/list": () => ({
    status: 200,
    body: { items: [profile], secret_store: { backend: "vault", label: "myflames encrypted vault", available: true } },
  }),
  "/api/connect": () => ({
    status: 200,
    body: { version: "8.4.11", engine: "mysql", flavor: "mysql", product: "MySQL", databases: ["app"], schemas: ["app"] },
  }),
  "/api/remote/access/list": () => ({ status: 200, body: links }),
  "/api/live/health": (_body, request) => {
    healthCalls += 1;
    if (holdNextHealth) {
      holdNextHealth = false;
      heldHealthRequest = request;
      heldHealthBody = healthBody;
      return null;
    }
    return { status: 200, body: healthBody };
  },
  "/api/live/config": () => {
    configCalls += 1;
    return { status: 500, body: { error: "Not mocked" } };
  },
  "/api/remote/trace/list": () => ({
    status: 200,
    body: {
      collections: [...collections.values()].reverse().map(({ context, ...c }) => ({ ...c, seq: ++seq })),
      seq,
      catalog: staticCatalog,
    },
  }),
  "/api/remote/trace/plan": (body) => ({
    status: 200,
    body: {
      token: `tok-${colSeq}`,
      os: body.os,
      limit_s: body.limit_s,
      interval_s: body.interval_s,
      needs_review: false,
      recordings: [],
      stop_command: null,
      memory: null,
      expires_at: new Date(Date.now() + 300000).toISOString(),
    },
  }),
  "/api/remote/trace/run": () => {
    const id = `col-${colSeq++}`;
    const now = new Date().toISOString();
    collections.set(id, {
      collection_id: id,
      state: "collecting",
      ended_by: null,
      created_at: now,
      started_at: now,
      finished_at: null,
      limit_s: 300,
      interval_s: 5,
      stop: { requested_at: null, signal: null, message: null, ends_by: null },
      os: {
        state: "sampling",
        sections: ["cpu", "memory", "pressure", "disks", "network", "threads"],
        points: osSeries.points.slice(0, 2),
        next: 2,
        report: null,
        family: null,
        message: null,
        late_samples: 0,
      },
      items: [],
      context: null,
      saved: false,
      audit_id: null,
      host: "db1",
    });
    return { status: 200, body: { collection_id: id, state: "collecting", seq: ++seq } };
  },
  "/api/remote/trace/stop": (body) => {
    const cur = collections.get(body.collection_id);
    const done = {
      ...cur,
      state: "done",
      ended_by: "user",
      finished_at: new Date().toISOString(),
      stop: { requested_at: new Date().toISOString(), signal: "not_needed", message: null, ends_by: null },
      os: { ...cur.os, state: "done", report: hostReport, family },
    };
    collections.set(body.collection_id, done);
    return { status: 200, body: { ...done, seq: ++seq } };
  },
  "/api/remote/trace/get": (body) => {
    const cur = collections.get(body.collection_id);
    const after = Number(body.after || 0);
    return {
      status: 200,
      body: {
        ...cur,
        seq: ++seq,
        os: cur.os ? { ...cur.os, points: cur.os.points.slice(after), next: cur.os.points.length } : null,
      },
    };
  },
}, { list: "docked" });

const { page, state } = h;
state.fallback = { status: 200, body: { host: hostReport, family, readiness } };
const hostRead = () => state.seen.filter((b) => b.interval !== undefined);
const view = (kind) => `.server-view[data-view="${kind}"]`;
const external = [];
page.on("request", (r) => {
  const host = new URL(r.url()).hostname;
  if (host && host !== "127.0.0.1" && host !== "localhost") external.push(r.url());
});

async function waitFor(check, what, timeout = 15000) {
  const start = Date.now();
  while (!(await check())) {
    if (Date.now() - start > timeout) assert.fail(`timed out waiting for ${what}`);
    await pause(100);
  }
}

async function readRefreshMenuCount() {
  await page.evaluate(() => window.scrollTo(0, 0));
  await openRefreshMenu(page);
  const hint = await page.$eval('.view-refresh-menu [data-action="refresh-all"] .hint', (e) => e.textContent.trim());
  const match = /^(\d+)\s+sections?$/.exec(hint);
  assert.ok(match, `unexpected Refresh all count text: ${hint}`);
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector('.view-refresh-menu [data-action="refresh-all"]'));
  return Number(match[1]);
}

async function runRefreshAll() {
  const beforeConfig = configCalls;
  holdNextHealth = true;
  heldHealthRequest = null;
  heldHealthBody = null;
  await page.evaluate(() => window.scrollTo(0, 0));
  await openRefreshMenu(page);
  const hint = await page.$eval('.view-refresh-menu [data-action="refresh-all"] .hint', (e) => e.textContent.trim());
  const match = /^(\d+)\s+sections?$/.exec(hint);
  assert.ok(match, `unexpected Refresh all count text: ${hint}`);
  const menuCount = Number(match[1]);
  await page.click('.view-refresh-menu [data-action="refresh-all"]');
  await waitFor(() => heldHealthRequest !== null, "Refresh all Health request to start");
  for (const width of [1440, 1040, 720]) {
    await page.setViewport({ width, height: width === 720 ? 560 : 1000 });
    const state = await page.$eval(".server-place .refresh-all-status", (e) => ({
      longText: e.querySelector(".refresh-all-progress-long").textContent.trim(),
      longDisplay: getComputedStyle(e.querySelector(".refresh-all-progress-long")).display,
      shortText: e.querySelector(".refresh-all-progress-short").textContent.trim(),
      shortDisplay: getComputedStyle(e.querySelector(".refresh-all-progress-short")).display,
      width: e.clientWidth,
      scrollWidth: e.scrollWidth,
      title: e.title,
    }));
    const expanded = width >= 1280;
    assert.equal(state.longDisplay, expanded ? "inline" : "none", `${width}px selects the matching long progress form`);
    assert.equal(state.shortDisplay, expanded ? "none" : "inline", `${width}px selects the matching short progress form`);
    const visibleText = expanded ? state.longText : state.shortText;
    const progress = /^Refreshing (\d+) of (\d+)$/.exec(state.longText);
    assert.ok(progress);
    assert.equal(Number(progress[2]), menuCount);
    assert.equal(visibleText, expanded ? state.longText : `${progress[1]}/${menuCount}`, `${width}px running status uses its progress form`);
    assert.ok(state.scrollWidth <= state.width, `${width}px running status fits without clipping`);
    assert.ok(state.title.length > visibleText.length, "trigger title retains current view names");
  }
  await heldHealthRequest.respond({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify(heldHealthBody),
  });
  heldHealthRequest = null;
  await waitFor(
    async () =>
      configCalls > beforeConfig &&
      !(await page.$(".server-place .refresh-all-stop")) &&
      Boolean(await page.$(".server-place .refresh-all-status")),
    "Refresh all to complete",
  );
  const finishedLong = await page.$eval(".server-place .refresh-all-finished-long", (e) => e.textContent);
  const finishedParts = /^(\d+) of (\d+) refreshed(?: · (\d+) failed)?$/.exec(finishedLong);
  assert.ok(finishedParts, `unexpected completed status: ${finishedLong}`);
  const finishedShort = finishedParts[3] ? `${finishedParts[3]} failed` : `${finishedParts[1]}/${finishedParts[2]}`;
  for (const width of [1440, 1040, 720]) {
    await page.setViewport({ width, height: 1000 });
    const result = await page.$eval(".server-place .refresh-all-status", (button) => ({
      text: [...button.querySelectorAll(":is(.refresh-all-finished-long, .refresh-all-finished-short)")]
        .filter((span) => getComputedStyle(span).display !== "none").map((span) => span.textContent),
      width: button.clientWidth, scroll: button.scrollWidth,
    }));
    assert.deepEqual(result.text, [width >= 1280 ? finishedLong : finishedShort]);
    assert.ok(result.scroll <= result.width, `${width}px completed status fits`);
  }
  const statusText = await page.$eval(".server-place .refresh-all-status .refresh-all-finished-long", (e) => e.textContent.trim());
  const statusMatch = /of\s+(\d+)\s+refreshed/.exec(statusText);
  assert.ok(statusMatch, `unexpected Refresh all status text: ${statusText}`);
  const statusTotal = Number(statusMatch[1]);
  assert.equal(statusTotal, menuCount, "Refresh all status total matches menu section count");
  return { menuCount, statusTotal, statusText };
}

async function checkViewports(label) {
  for (const theme of ["light", "dark"]) {
    for (const width of [1440, 720]) {
      await page.evaluate((t) => { document.documentElement.dataset.theme = t; }, theme);
      await page.setViewport({ width, height: width === 720 ? 560 : 1000 });
      await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
      await pause(150);
      const ok = await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth);
      assert.ok(ok, `${label} ${theme} ${width}: no horizontal page overflow`);
    }
  }
  await page.evaluate(() => { delete document.documentElement.dataset.theme; });
  await page.setViewport({ width: 1440, height: 1000 });
  await pause(150);
}

try {
  await page.waitForSelector("#connections-table", { visible: true });
  await connectionAction(page, "db1-prod", "Use");

  // ---- (d) Host never collected: skipped even if Health reports a session or no_session ----
  await h.server();
  await h.view("health");
  await page.waitForSelector(`${view("health")} .health-host [data-diagnostic="host:host_swap"]`, { visible: true });
  assert.equal(hostRead().length, 0, "Health never calls /api/remote/host");

  const { menuCount: baseCount } = await runRefreshAll();
  assert.equal(hostRead().length, 0, "(d) OS and eBPF never collected: Refresh all skips Host even when Health saw a session");

  // Record Health no_session (still without ever starting a collection).
  healthBody = { ...health, host: noSession };
  const healthBeforeNoSession = healthCalls;
  await h.refresh();
  await waitFor(() => healthCalls > healthBeforeNoSession, "Health no_session read");
  await page.waitForSelector(`${view("health")} [data-host-state="no_session"]`, { visible: true });
  assert.equal(await readRefreshMenuCount(), baseCount, "(d) menu count excludes Host after Health no_session");
  await runRefreshAll();
  assert.equal(hostRead().length, 0, "(d) OS and eBPF never collected: Refresh all skips Host after Health no_session");

  // ---- (a) Health no_session, then OS collection runs, then Refresh all includes Host (open: false) ----
  await h.workload();
  await h.view("host");
  await page.waitForSelector(`${view("host")} [data-action="collect-start"]`, { visible: true });
  assert.equal(hostRead().length, 0, "opening OS and eBPF reads nothing over SSH until Start is clicked");

  await page.click(`${view("host")} [data-action="collect-start"]`);
  await page.waitForSelector(`${view("host")} [data-action="collect-stop"]`, { visible: true });
  await page.waitForSelector(`${view("host")} [data-live-charts]`, { visible: true });
  await page.click(`${view("host")} [data-action="collect-stop"]`);
  await page.waitForSelector(`${view("host")} [data-host-report] .tile-grid`, { visible: true });

  healthBody = { ...health, host: family };
  await h.server();
  await h.view("health");
  assert.equal(
    await readRefreshMenuCount(),
    baseCount + 1,
    "(a) menu section count includes OS and eBPF once an OS collection ran after older Health no_session",
  );

  const afterHostRun = await runRefreshAll();
  assert.equal(afterHostRun.menuCount, baseCount + 1, "(a) Refresh all includes OS and eBPF in section count");
  assert.equal(hostRead().length, 1, "(a) Refresh all calls /api/remote/host after OS collection");
  assert.equal(hostRead()[0].open, false, "(a) Refresh all sends open=false and never opens SSH");
  await checkViewports("host-after-refresh-all");

  // ---- (b) Delayed Health no_session that started before OS collection and arrives after it ----
  await h.server();
  await h.view("health");
  await page.waitForSelector(`${view("health")} .health-host [data-diagnostic="host:host_swap"]`, { visible: true });
  healthBody = { ...health, host: noSession };
  holdNextHealth = true;
  heldHealthRequest = null;
  await h.refresh();
  await waitFor(() => heldHealthRequest !== null, "delayed Health request to start");

  // While that older Health request is still in flight, start and stop a new OS collection.
  await h.workload();
  await h.view("host");
  await page.waitForSelector(`${view("host")} [data-action="collect-start"]`, { visible: true });
  await page.click(`${view("host")} [data-action="collect-start"]`);
  await page.waitForSelector(`${view("host")} [data-action="collect-stop"]`, { visible: true });
  await page.click(`${view("host")} [data-action="collect-stop"]`);
  await page.waitForSelector(`${view("host")} [data-action="collect-start"]`, { visible: true });

  // Now let the older Health no_session response arrive AFTER the OS collection succeeded.
  await heldHealthRequest.respond({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify(heldHealthBody),
  });
  heldHealthRequest = null;
  await h.server();
  await h.view("health");
  await page.waitForSelector(`${view("health")} [data-host-state="no_session"]`, { visible: true });

  assert.equal(
    await readRefreshMenuCount(),
    baseCount + 1,
    "(b) delayed Health no_session arriving after OS collection does not drop OS and eBPF from Refresh all",
  );
  const afterDelayedHealth = await runRefreshAll();
  assert.equal(afterDelayedHealth.menuCount, baseCount + 1, "(b) Refresh all still includes OS and eBPF");
  assert.equal(hostRead().length, 2, "(b) Refresh all calls /api/remote/host after late Health no_session");
  assert.equal(hostRead()[1].open, false, "(b) Refresh all still sends open=false");

  // ---- (c) Backend no_session refusal shows plain non-error status and keeps previous report ----
  state.queue.push({
    status: 400,
    body: {
      error: "Start a collection in OS and eBPF to open its SSH session.",
      code: "no_session",
      fix: null,
      sudoers_line: null,
    },
  });
  const afterClosedSession = await runRefreshAll();
  assert.equal(afterClosedSession.menuCount, baseCount + 1, "(c) Refresh all attempts Host with open=false");
  assert.equal(hostRead().length, 3, "(c) Refresh all calls /api/remote/host once and never retries with open=true");
  assert.equal(hostRead()[2].open, false, "(c) Refresh all sends open=false and never opens SSH");
  assert.doesNotMatch(afterClosedSession.statusText, /\bOS and eBPF\b.*failed/, "(c) closed SSH session is not reported as a failure");

  await page.click(".server-place .refresh-all-status");
  await page.waitForSelector('.popover .refresh-all-list li[data-view="host"]', { visible: true });
  const hostEntry = await page.$eval('.popover .refresh-all-list li[data-view="host"]', (el) => {
    const popover = el.closest(".popover");
    return {
      state: el.dataset.state || "",
      pillClass: el.querySelector(".pill, [class*='pill']")?.className || "",
      text: el.textContent?.trim() || "",
      errorBdi: el.querySelector(".hint bdi")?.textContent?.trim() || "",
      popoverOverflowX: popover ? popover.scrollWidth > popover.clientWidth : false,
    };
  });
  assert.notEqual(hostEntry.state, "failed", "(c) Refresh all Host entry is not in failed state");
  assert.equal(hostEntry.state, "skipped", "(c) Refresh all Host entry is in skipped state");
  assert.doesNotMatch(hostEntry.pillClass, /tone-problem|problem/, "(c) Refresh all Host status pill is non-error");
  assert.match(hostEntry.text, /Not refreshed/, "(c) Refresh all Host pill uses existing non-error wording");
  assert.match(hostEntry.text, /SSH session closed\. Start a collection in OS and eBPF to reopen it\./, "(c) Refresh all Host entry explains closed SSH session");
  assert.equal(hostEntry.errorBdi, "SSH session closed. Start a collection in OS and eBPF to reopen it.", "(c) Refresh all error text is isolated in bdi");
  assert.equal(hostEntry.popoverOverflowX, false, "(c) Refresh all popover wraps long text without horizontal overflow");
  assert.ok(await page.$('.popover .popover-title bdi'), "(c) Refresh all popover title isolates connection label in bdi");
  assert.match(hostEntry.text, /The previous report stays\./, "(c) Refresh all Host entry says the previous report stays");
  await page.keyboard.press("Escape");
  await page.waitForSelector(".popover .refresh-all-list", { hidden: true });

  // The previous report stays on screen, with a plain note above it, and no SSH read was triggered.
  await h.workload();
  await h.view("host");
  await page.waitForSelector(`${view("host")} [data-host-report] .tile-grid`, { visible: true });
  assert.equal(await page.$(`${view("host")} .gate`), null, "(c) previous report stays on screen instead of gate");
  const hostNote = await page.$eval('.refresh-note[data-view="host"]', (e) => e.textContent.trim());
  assert.match(hostNote, /SSH session closed\. Start a collection in OS and eBPF to reopen it\./);
  assert.match(hostNote, /This is the previous report\./);
  assert.equal(hostRead().length, 3, "(c) viewing OS and eBPF after no_session opens no SSH");
  await checkViewports("host-after-no-session");
} finally {
  const errors = h.errors.filter((e) => !/Not mocked/.test(e));
  await h.close();
  assert.deepEqual(errors, [], "no page errors");
  assert.deepEqual(external, [], "nothing leaves this machine");
}
console.log("host-refresh-all: ok");
