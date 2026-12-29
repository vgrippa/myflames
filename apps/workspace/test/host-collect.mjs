// Workload > OS and eBPF (SPEC 5.5 + FRONTEND.md):
// gates (no SSH link, no_session), checklist and keyboard use, readiness and
// install/sudoers/env_keep help, OS-only Start/Stop with zero confirmation and
// live TrendCharts (no layout shift, null gaps, keyboard live-region readout,
// Show as table), limit reached, plan refusals (memory, needs_check, sudoers),
// one ConfirmSheet for 3 recordings (with early_stop: false and plan note),
// poll loss and recovery, Stop failure and Try Stop again, partial item failure,
// flame graph (item started_at/ended_at duration), histogram with capped literal
// notes, page faults + OOM events, SQL context notes, Keep + Delete confirmation,
// connection switch and page reload during a running collection, Health's
// "Open OS and eBPF", and 1440/720 px light/dark layout checks.
// Every endpoint is mocked: no SSH, no host, no database.
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import path from "node:path";
import { openRefreshMenu } from "./chrome-helpers.mjs";
import { connectionAction } from "./connection-helpers.mjs";
import { load, open, pause } from "./perf-harness.mjs";

const hostReport = await load("host-report.json");
const baseReadiness = await load("trace-readiness.json");
const staticCatalog = await load("trace-collection-catalog.json");
const osSeries = await load("trace-collection-os.json");
const stacksRec = await load("trace-recording-stacks.json");
const histRec = await load("trace-recording-histogram.json");
const health = await load("health-mysql-8.4.json");
const contexts = JSON.parse(await fs.readFile(
  new URL("../../../test/fixtures/host/recording-context.json", import.meta.url), "utf8",
));

const eventsResult = {
  kind: "events",
  dropped: 0,
  events: [{ at_s: 12.5, fields: { event: "oom_unclassified" } }],
  fault_summary: [
    { event: "major_fault", thread: "InnoDB page cleaner", comm: "ib_pg_flush_co", tid: 1201, count: 1500 },
    { event: "major_fault", thread: "connection", comm: "connection", tid: 1250, count: 3 },
  ],
};

// Build full readiness catalog from staticCatalog with enabled: true.
const readyCatalog = staticCatalog.map((c) => ({ ...c, enabled: true, why_not: null }));
const readiness = { ...baseReadiness, catalog: structuredClone(readyCatalog) };

const diagnostics = [
  {
    key: "host_io_pressure", title: "Disk pressure", status: "watch", state: null, headline: "11.8% of the window stalled on I/O",
    value: 11.8, unit: "%", verdict: "Tasks waited on the disk for a noticeable share of the window.",
    why: "Time stalled on I/O is time the server did no work.", rule: "Watch above 10 percent of the window (PSI io some).",
    numbers: [{ key: "io_some", label: "io some", value: 11.8, unit: "%", text: "11.8%" }], settings: [],
    recommendation: { text: "Check the disk with the Disks table and the fsync recording.", caveat: "Pressure can also come from other tenants of the same disk." },
    sources: ["/proc/pressure/io"], learn: null, link: null, trend: null,
  },
  {
    key: "host_swap", title: "Swap", status: "ok", state: null, headline: "No swap traffic", value: 0, unit: "pages/s",
    verdict: "The host is not swapping.", why: "Swapping mysqld pages makes queries stall.", rule: "Problem when pages move in and out.",
    numbers: [], settings: [], recommendation: null, sources: ["/proc/vmstat"], learn: null, link: null, trend: null,
  },
];
const family = { family: "host", status: "watch", diagnostics, metrics: [] };

const profile1 = {
  id: "p-db1", name: "db1-prod", host: "db1.example", port: 3307, user: "reader", database: "", ssl_mode: "PREFERRED", ssl_ca: "",
  read_only: false, remember_password: true, has_saved_password: true, secret_backend: "vault",
  secret_backend_label: "myflames encrypted vault", type: "production", group: "",
};
const profile2 = {
  id: "p-db2", name: "db2-prod", host: "db2.example", port: 3306, user: "reader", database: "", ssl_mode: "PREFERRED", ssl_ca: "",
  read_only: false, remember_password: true, has_saved_password: true, secret_backend: "vault",
  secret_backend_label: "myflames encrypted vault", type: "production", group: "",
};

// ---- mock state ---------------------------------------------------------------
let links = { links: [] };
const calls = { readiness: [], plan: [], run: [], stop: [], get: [], result: [], list: [], save: [], del: [] };
const colsByProfile = { "p-db1": new Map(), "p-db2": new Map() };
const allCols = new Map(); // collection_id -> { profileId, view, results }
let nextCol = 1;
let healthBody = health;
let currentReadiness = structuredClone(readiness);
let planHandler = null;
let runHandler = null;
let stopHandler = null;
let failNextPoll = false;
let holdNextList = false;
let heldList = null;
const detailFailures = new Set();
let detailDelay = 0;
let planDelay = 0;
const pendingPlans = new Map();

const profileOf = (conn) => conn?.profile_id || "p-db1";
const keys = (obj) => Object.keys(obj).sort();

// The server numbers every answer about a collection when it makes it.
let seq = Date.now();
const h = await open("/api/remote/host", "host-collect", {
  "/api/profiles/list": () => ({
    status: 200,
    body: { items: [profile1, profile2], secret_store: { backend: "vault", label: "myflames encrypted vault", available: true } },
  }),
  "/api/connect": () => ({
    status: 200,
    body: { version: "8.4.11", engine: "mysql", flavor: "mysql", product: "MySQL", databases: ["app"], schemas: ["app"] },
  }),
  "/api/remote/access/list": () => ({ status: 200, body: links }),
  "/api/live/health": () => ({ status: 200, body: healthBody }),
  "/api/remote/trace/readiness": (body) => {
    calls.readiness.push(body);
    assert.deepEqual(keys(body), ["connection", "open"]);
    assert.equal(body.open, true, "every readiness request follows an explicit click");
    return { status: 200, body: currentReadiness };
  },
  "/api/remote/trace/list": (body, request) => {
    calls.list.push(body);
    assert.deepEqual(keys(body), ["connection"]);
    const pid = profileOf(body.connection);
    const listSeq = ++seq;
    const list = [...(colsByProfile[pid]?.values() || [])]
      .reverse()
      .map((entry) => ({
        ...entry.view,
        seq: ++seq,
        os: entry.view.os ? { state: entry.view.os.state, sections: entry.view.os.sections, next: entry.view.os.points.length } : null,
        context: undefined,
      }));
    const answer = { collections: list, seq: listSeq, catalog: staticCatalog };
    if (holdNextList) {
      holdNextList = false;
      heldList = { request, body: structuredClone(answer) };
      return null;
    }
    return { status: 200, body: answer };
  },
  "/api/remote/trace/plan": (body) => {
    calls.plan.push(body);
    assert.deepEqual(keys(body), ["connection", "interval_s", "limit_s", "os", "recordings"]);
    for (const r of body.recordings) assert.equal("seconds" in r.options, false, "seconds never sent in plan options");
    if (planHandler) return planHandler(body);
    const token = `tok-${nextCol}`;
    const recs = body.recordings.map((r) => {
      const cat = currentReadiness.catalog.find((c) => c.id === r.catalog_id) || staticCatalog.find((c) => c.id === r.catalog_id);
      const maxS = cat?.options?.seconds?.max ?? 120;
      const secs = Math.min(body.limit_s, maxS);
      return {
        catalog_id: r.catalog_id,
        title: cat?.title || r.catalog_id,
        program: `/* ${r.catalog_id} */\ninterval:s:${secs} { exit(); }`,
        command: ["sudo", "-n", "--", "/usr/bin/bpftrace", "-f", "json", "-"],
        seconds: secs,
        kill_budget_s: secs + 20,
        overhead: cat?.overhead || "low",
        early_stop: r.catalog_id !== "page_faults_oom",
        note: r.catalog_id === "fsync_by_file" ? "sudoers does not confirm env_keep, so map keys are capped at 4096." : null,
      };
    });
    const plan = {
      token,
      os: body.os,
      limit_s: body.limit_s,
      interval_s: body.interval_s,
      needs_review: recs.length > 0,
      recordings: recs,
      stop_command: recs.some((r) => r.early_stop) ? ["kill", "-0", "1987654321"] : null,
      memory: recs.length > 0 ? { needed_bytes: recs.length * 64 * 1024 * 1024, available_bytes: 2147483648 } : null,
      expires_at: new Date(Date.now() + 300000).toISOString(),
    };
    pendingPlans.set(token, { plan, profileId: profileOf(body.connection) });
    return { status: 200, body: plan, delay: planDelay };
  },
  "/api/remote/trace/run": (body) => {
    calls.run.push(body);
    assert.deepEqual(keys(body), ["token"]);
    if (runHandler) return runHandler(body);
    const saved = pendingPlans.get(body.token);
    assert.ok(saved, `unknown plan token ${body.token}`);
    const { plan, profileId } = saved;
    const id = `col-${nextCol++}`;
    const now = new Date().toISOString();
    const view = {
      collection_id: id,
      state: "collecting",
      ended_by: null,
      created_at: now,
      started_at: now,
      finished_at: null,
      limit_s: plan.limit_s,
      interval_s: plan.interval_s,
      stop: { requested_at: null, signal: null, message: null, ends_by: null },
      os: plan.os.length > 0
        ? {
            state: "sampling",
            sections: plan.os,
            points: osSeries.points.slice(0, 2),
            next: 2,
            report: null,
            family: null,
            message: null,
            late_samples: 0,
          }
        : null,
      items: plan.recordings.map((r) => ({
        catalog_id: r.catalog_id,
        options: {},
        seconds: r.seconds,
        state: "running",
        started_at: now,
        ended_at: null,
        message: null,
        has_result: false,
      })),
      context: null,
      saved: false,
      audit_id: plan.needs_review ? 100 + nextCol : null,
      host: profileId === "p-db2" ? "db2" : "db1",
    };
    const rec = { profileId, view, results: {} };
    allCols.set(id, rec);
    colsByProfile[profileId].set(id, rec);
    return { status: 200, body: { collection_id: id, state: "collecting", seq: ++seq } };
  },
  "/api/remote/trace/stop": (body) => {
    calls.stop.push(body);
    assert.deepEqual(keys(body), ["collection_id"]);
    if (stopHandler) return stopHandler(body);
    const rec = allCols.get(body.collection_id);
    const finished = new Date(Date.parse(rec.view.started_at) + 20000).toISOString();
    const report = { ...hostReport, sections: rec.view.os?.sections };
    rec.view = {
      ...rec.view,
      state: "done",
      ended_by: "user",
      finished_at: finished,
      stop: { requested_at: finished, signal: rec.view.items.length ? "sent" : "not_needed", message: null, ends_by: null },
      os: rec.view.os ? { ...rec.view.os, state: "done", report, family } : null,
      items: rec.view.items.map((i) => ({ ...i, state: "done", ended_at: finished, has_result: true })),
    };
    return { status: 200, body: { ...rec.view, seq: ++seq } };
  },
  "/api/remote/trace/get": (body) => {
    calls.get.push(body);
    assert.deepEqual(keys(body), ["after", "collection_id"]);
    if (detailFailures.has(body.collection_id)) return { status: 500, body: { error: "Saved file is temporarily unreadable." } };
    if (failNextPoll) {
      return { status: 500, body: { error: "Temporary connection drop" } };
    }
    const rec = allCols.get(body.collection_id);
    if (!rec) return { status: 400, body: { error: "No such collection.", code: "not_found" } };
    const after = Number(body.after || 0);
    return {
      status: 200,
      delay: detailDelay,
      body: {
        ...rec.view,
        seq: ++seq,
        os: rec.view.os
          ? { ...rec.view.os, points: rec.view.os.points.slice(after), next: rec.view.os.points.length }
          : null,
      },
    };
  },
  "/api/remote/trace/result": (body) => {
    calls.result.push(body);
    assert.deepEqual(keys(body), ["catalog_id", "collection_id"]);
    const rec = allCols.get(body.collection_id);
    const result = rec?.results?.[body.catalog_id] ?? null;
    return { status: 200, body: { catalog_id: body.catalog_id, result, message: result ? null : "No result." } };
  },
  "/api/remote/trace/save": (body) => {
    calls.save.push(body);
    assert.deepEqual(keys(body), ["collection_id"]);
    const rec = allCols.get(body.collection_id);
    rec.view = { ...rec.view, saved: true };
    return { status: 200, body: { ...rec.view, seq: ++seq } };
  },
  "/api/remote/trace/delete": (body) => {
    calls.del.push(body);
    assert.deepEqual(keys(body), ["collection_id"]);
    const rec = allCols.get(body.collection_id);
    if (rec) {
      allCols.delete(body.collection_id);
      colsByProfile[rec.profileId].delete(body.collection_id);
    }
    return { status: 200, body: { collection_id: body.collection_id, deleted: true } };
  },
}, { list: "docked" });

const { page, state } = h;
state.fallback = { status: 200, body: { host: hostReport, family, readiness } };
const shots = path.resolve(process.env.PERF_SHOTS || h.shots);
await fs.mkdir(shots, { recursive: true });
const view = (kind) => `.server-view[data-view="${kind}"]`;
const text = (selector) => page.$eval(selector, (e) => e.textContent);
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
const noOverflow = (what) =>
  page.evaluate(() => document.documentElement.scrollWidth <= innerWidth).then((ok) => assert.ok(ok, `${what}: no horizontal page overflow`));

async function firstScreen(what) {
  const layout = await page.evaluate(() => {
    const root = document.querySelector('.server-view[data-view="host"]');
    const rect = (selector) => {
      const r = root.querySelector(selector)?.getBoundingClientRect();
      return r ? { top: r.top, bottom: r.bottom } : null;
    };
    return {
      height: innerHeight,
      statusOnTop: (() => {
        const el = root.querySelector("[data-collect-status]");
        const r = el.getBoundingClientRect();
        const hit = document.elementFromPoint(r.left + 4, r.top + r.height / 2);
        return !!hit && (el === hit || el.contains(hit));
      })(),
      status: rect("[data-collect-status]"),
      summary: rect("[data-setup-summary]"),
      live: rect("#collect-live-h"),
      chartTitle: rect(".trend-card h4"),
    };
  });
  assert.ok(layout.statusOnTop, `${what}: no sticky bar covers the status line`);
  for (const key of ["status", "summary", "live", "chartTitle"]) {
    assert.ok(layout[key] && layout[key].top >= 0 && layout[key].bottom <= layout.height,
      `${what}: ${key} visible on first screen: ${JSON.stringify(layout)}`);
  }
  assert.ok(layout.status.bottom <= layout.summary.top && layout.summary.bottom <= layout.live.top && layout.live.bottom <= layout.chartTitle.top,
    `${what}: status, summary, Live, first chart appear in order`);
}

async function wholeChecklist(what) {
  const layout = await page.evaluate(() => {
    const root = document.querySelector('.server-view[data-view="host"]');
    const visible = (el) => {
      const r = el.getBoundingClientRect();
      return r.top >= 0 && r.bottom <= innerHeight && r.left >= 0 && r.right <= innerWidth;
    };
    return {
      os: visible(root.querySelector('[data-group="os"]')),
      recordings: visible(root.querySelector('[data-group="recordings"]')),
      rows: [...root.querySelectorAll("[data-catalog]")].map((el) => ({ id: el.dataset.catalog, visible: visible(el) })),
      aligned: [...root.querySelectorAll(".collect-rec-main")].every((el) => {
        const title = el.querySelector(".collect-rec-title").getBoundingClientRect();
        const meta = el.querySelector(".collect-rec-meta").getBoundingClientRect();
        return Math.abs(title.top - meta.top) < 8 && title.right <= meta.left;
      }),
      oneLine: [...root.querySelectorAll(".collect-rec-main")].every((el) => el.getBoundingClientRect().height < 40),
    };
  });
  assert.equal(layout.rows.length, 10, `${what}: all ten recordings`);
  assert.ok(layout.os && layout.recordings && layout.rows.every((row) => row.visible),
    `${what}: entire checklist visible without scrolling: ${JSON.stringify(layout)}`);
  assert.ok(layout.aligned, `${what}: title, overhead and limit share one line`);
  assert.ok(layout.oneLine, `${what}: every recording takes one line`);
}

async function shoot(name, { live = false, checklist = false } = {}) {
  for (const theme of ["light", "dark"]) {
    for (const width of [1440, 720]) {
      await page.evaluate((t) => { document.documentElement.dataset.theme = t; }, theme);
      await page.setViewport({ width, height: width === 720 ? 560 : 900 });
      if (live || checklist) await page.$eval(`${view("host")} .view-main`, (el) => { el.scrollTo({ top: 0, behavior: "instant" }); window.scrollTo({ top: 0, behavior: "instant" }); });
      await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
      await pause(250);
      await noOverflow(`${name} ${theme} ${width}`);
      if (live) await firstScreen(`${name} ${theme} ${width}`);
      if (checklist && width === 1440) await wholeChecklist(`${name} ${theme} ${width}`);
      await page.screenshot({ path: path.join(shots, `collect-${name}-${theme}-${width}.png`) });
    }
  }
  await page.evaluate(() => { delete document.documentElement.dataset.theme; });
  await page.setViewport({ width: 1440, height: 900 });
  await pause(200);
}

const clickAt = async (selector) => {
  await page.waitForSelector(selector, { visible: true });
  await page.$eval(selector, (el) => el.scrollIntoView({ block: "center", inline: "nearest", behavior: "instant" }));
  await page.click(selector);
};

const clickText = async (scope, label) => {
  const buttons = await page.$$(`${scope} button`);
  for (const b of buttons) {
    if ((await b.evaluate((e) => e.textContent.trim())) === label && (await b.evaluate((e) => e.offsetParent !== null))) {
      await b.click();
      return;
    }
  }
  assert.fail(`no visible button "${label}" in ${scope}`);
};

try {
  await page.waitForSelector("#connections-table", { visible: true });
  await connectionAction(page, "db1-prod", "Use");

  // ---- 1. Gate: no SSH link, single "OS and eBPF" view -------------------------
  await h.workload();
  const labels = await page.$$eval(".source-list .source-group", (groups) =>
    groups.map((g) => [g.querySelector("h3")?.textContent, [...g.querySelectorAll(".source-label")].map((e) => e.textContent)]),
  );
  assert.deepEqual(labels.at(-1), ["Host", ["OS and eBPF"]], "Workload has one OS and eBPF view in Host group");
  await h.view("host");
  await page.waitForSelector(`${view("host")} .gate`, { visible: true });
  assert.match(await text(`${view("host")} .gate`), /database host is not linked over SSH/);
  assert.ok(await page.$(`${view("host")} .gate button[data-action="link-ssh-host"]`), "Link SSH host offered");
  assert.equal(calls.readiness.length, 0, "opening OS and eBPF never opens SSH");
  assert.equal(calls.list.length, 0, "no link: list is not requested");
  assert.equal(await page.$eval(`${view("host")} [data-action="collect-start"]`, (b) => b.disabled), true);
  await shoot("gate");

  // ---- 2. Linked: checklist, defaults, keyboard, port fill, no seconds ---------
  links = {
    links: [
      { profile_id: "p-db1", ssh_connection_id: "ssh-abc", unit: "mysql.service", state: "linked" },
      { profile_id: "p-db2", ssh_connection_id: "ssh-def", unit: "mysql.service", state: "linked" },
    ],
  };
  await h.view("top");
  await h.view("host");
  await page.waitForSelector(`${view("host")} [data-collect-setup]`, { visible: true });
  await waitFor(() => calls.list.length >= 1, "traceList loaded static catalog");
  assert.equal(calls.readiness.length, 0, "opening linked view never opens SSH");
  assert.equal(await text(`${view("host")} [data-collect-status]`), "Nothing is being collected on this host.");
  assert.match(await text(`${view("host")} [data-readiness-pending]`), /bpftrace and sudo are checked when you press Start/);
  assert.equal(await page.$(`${view("host")} [data-action="refresh"]`), null, "generic ViewLayout Refresh button is not shown");
  await shoot("checklist", { checklist: true });

  // The question is part of the checkbox's native label, not a separate hint.
  await page.click(`${view("host")} [data-catalog="cpu_profile"] .collect-rec-question`);
  assert.equal(await page.$eval(`${view("host")} [data-catalog="cpu_profile"] input`, (e) => e.checked), true);
  await page.click(`${view("host")} [data-catalog="cpu_profile"] .collect-rec-question`);
  assert.equal(await page.$eval(`${view("host")} [data-catalog="cpu_profile"] input`, (e) => e.checked), false);
  assert.equal(await page.$(`${view("host")} [data-catalog="tcp_sessions"] .collect-rec-options`), null, "unticked options stay hidden");

  // Keyboard toggle on OS statistics: untick CPU -> parent "All" becomes indeterminate.
  const cpuBox = `${view("host")} [data-os-section="cpu"] input[type="checkbox"]`;
  await page.focus(cpuBox);
  await page.keyboard.press("Space");
  assert.equal(await page.$eval(`${view("host")} [data-group="os"] input[aria-label="All OS statistics"]`, (e) => e.indeterminate), true);
  // Click parent "All" once -> checks all 6; click again -> unchecks all 6.
  await page.click(`${view("host")} [data-group="os"] input[aria-label="All OS statistics"]`);
  assert.equal(await page.$eval(cpuBox, (e) => e.checked), true);
  await page.click(`${view("host")} [data-group="os"] input[aria-label="All OS statistics"]`);
  assert.equal(await page.$eval(`${view("host")} select[aria-label="Sample every"]`, (s) => s.disabled), true, "Sample every disabled with no OS stat ticked");
  assert.match(await text(`${view("host")} [data-interval-reason]`), /No OS statistic ticked/);
  assert.equal(await page.$eval(`${view("host")} [data-action="collect-start"]`, (b) => b.disabled), true);
  assert.match(await text(`${view("host")} [data-start-blocker]`), /Tick at least one/);

  // Tick tcp_sessions -> port option appears pre-filled with profile1.port (3307), never seconds.
  const tcpBox = `${view("host")} [data-catalog="tcp_sessions"] input[type="checkbox"]`;
  await page.focus(tcpBox);
  await page.keyboard.press("Space");
  const portVal = await page.$eval(`${view("host")} [data-catalog="tcp_sessions"] input[type="number"]`, (e) => e.value);
  assert.equal(portVal, "3307", "port starts filled with connection port");
  assert.equal(await page.$(`${view("host")} [data-catalog="tcp_sessions"] input[aria-label*="Seconds"]`), null, "seconds never shown as option");
  await page.keyboard.press("Space"); // untick tcp_sessions

  // eBPF "All" skips Syscall summary.
  await page.click(`${view("host")} [data-group="recordings"] input[aria-label="All eBPF recordings"]`);
  assert.equal(await page.$eval(`${view("host")} [data-catalog="cpu_profile"] input[type="checkbox"]`, (e) => e.checked), true);
  assert.equal(await page.$eval(`${view("host")} [data-catalog="syscalls"] input[type="checkbox"]`, (e) => e.checked), false, "All skips Syscall summary");
  await page.click(`${view("host")} [data-group="recordings"] input[aria-label="All eBPF recordings"]`); // untick all

  // Re-tick all OS statistics for OS-only run.
  await page.click(`${view("host")} [data-group="os"] input[aria-label="All OS statistics"]`);

  // ---- 3. Check this host: install, sudoers, and env_keep Defaults help --------
  const defaultsLine = 'Defaults!/usr/bin/bpftrace env_keep += "BPFTRACE_MAP_KEYS_MAX BPFTRACE_CACHE_USER_SYMBOLS"';
  currentReadiness = structuredClone(readiness);
  currentReadiness.ebpf.bpftrace = { path: null, version: null };
  currentReadiness.ebpf.sudo = {
    status: "denied",
    detail: "sudo -n is not allowed for bpftrace.",
    sudoers_line: "ops ALL=(root) NOPASSWD: /usr/bin/bpftrace -f json -",
  };
  await page.click(`${view("host")} [data-action="check-host"]`);
  await page.waitForSelector(`${view("host")} [data-recordings-install]`, { visible: true });
  assert.ok((await text(`${view("host")} [data-recordings-install]`)).includes("sudo apt install bpftrace"));
  assert.ok((await text(`${view("host")} [data-recordings-sudo]`)).includes("NOPASSWD: /usr/bin/bpftrace"));

  // Now bpftrace 0.17.0 with missing env_keep Defaults line and disabled cpu_profile.
  currentReadiness = structuredClone(readiness);
  currentReadiness.ebpf.bpftrace.version = "0.17.0";
  currentReadiness.ebpf.sudo = {
    status: "allowed",
    sudoers_line: null,
    env_keep: "missing",
    defaults_line: defaultsLine,
    detail: "sudo -n allows bpftrace, but the sudoers Defaults line is missing.",
  };
  const cpuCat = currentReadiness.catalog.find((c) => c.id === "cpu_profile");
  cpuCat.enabled = false;
  cpuCat.why_not = "CPU profile on bpftrace 0.17.0 needs the sudoers Defaults line shown above.";
  await page.click(`${view("host")} [data-action="check-host"]`);
  await page.waitForSelector(`${view("host")} [data-recordings-env-keep]`, { visible: true });
  assert.ok((await text(`${view("host")} [data-recordings-env-keep]`)).includes(defaultsLine));
  assert.equal(await page.$eval(`${view("host")} [data-catalog="cpu_profile"] input[type="checkbox"]`, (e) => e.disabled), true);
  assert.match(await text(`${view("host")} [data-catalog="cpu_profile"] [data-why]`), /needs the sudoers Defaults line/);

  // Restore fully ready host.
  currentReadiness = structuredClone(readiness);
  await page.click(`${view("host")} [data-action="check-host"]`);
  await page.waitForSelector(`${view("host")} [data-recordings-env-keep]`, { hidden: true });
  await shoot("setup", { checklist: true });

  // F1: hold the empty list from before Start, then deliver it after Start.
  holdNextList = true;
  await h.view("top");
  await h.view("host");
  await waitFor(() => heldList !== null, "old empty list held before Start");

  // ---- 4. OS-only Start (no sheet), live points, zero layout shift, chart keys, Stop ----
  const startRect = await page.$eval(`${view("host")} [data-action="collect-start"]`, (b) => {
    const r = b.getBoundingClientRect();
    return { x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width) };
  });
  planDelay = 500;
  await page.click(`${view("host")} [data-action="collect-start"]`);
  await waitFor(async () => (await text(`${view("host")} [data-action="collect-start"]`)) === "Checking the host...", "Start shows that it checks the host");
  assert.ok(await page.$(`${view("host")} [data-collect-setup]`), "the checklist stays while the host is checked");
  assert.equal(await page.$eval(`${view("host")} [data-group="os"]`, (el) => el.disabled), true, "and cannot change under the plan");
  await page.waitForSelector(`${view("host")} [data-action="collect-stop"]`, { visible: true });
  await page.waitForSelector(`${view("host")} [data-setup-summary]`, { visible: true });
  assert.equal(await page.$(`${view("host")} [data-collect-setup]`), null, "a running collection collapses the checklist");
  assert.match(await text(`${view("host")} [data-setup-summary]`), /^Collecting: All OS statistics/);
  planDelay = 0;
  const lateListResponse = page.waitForResponse((response) => response.url().endsWith("/api/remote/trace/list"));
  await heldList.request.respond({ status: 200, contentType: "application/json", body: JSON.stringify(heldList.body) });
  await lateListResponse;
  heldList = null;
  await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.ok(await page.$(`${view("host")} [data-action="collect-stop"]`), "late empty list cannot hide the running collection");
  assert.equal(await page.$$eval(`${view("host")} [data-collection-row]`, (rows) => rows.length), 1,
    "the collection created after list began remains in history");
  assert.equal(await page.$("dialog.collect-confirm"), null, "OS-only collection runs with no ConfirmSheet");
  const stopRect = await page.$eval(`${view("host")} [data-action="collect-stop"]`, (b) => {
    const r = b.getBoundingClientRect();
    return { x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width) };
  });
  assert.ok(Math.abs(startRect.x - stopRect.x) <= 2 && Math.abs(startRect.w - stopRect.w) <= 2,
    `Stop stays in Start's place and width (${JSON.stringify(startRect)} vs ${JSON.stringify(stopRect)})`);
  assert.match(await text(`${view("host")} [data-collect-status]`), /Collecting for \d+:\d\d\. Stops by itself at 5:00\./);
  assert.ok(await page.$(`${view("host")} [data-collect-status] span[aria-hidden="true"]`), "ticking clock is aria-hidden");

  await page.waitForSelector(`${view("host")} [data-trend-card="cpu"] [data-series-line="busy"] path`, { visible: true });
  await firstScreen("Start at 1440 x 900");
  // Measure card geometry BEFORE new points arrive (including null gap point 3 and point 4).
  const beforeBoxes = await page.$$eval(`${view("host")} .trend-card`, (cards) =>
    cards.map((c) => {
      const r = c.getBoundingClientRect();
      return { id: c.dataset.trendCard, top: Math.round(r.top), height: Math.round(r.height) };
    }),
  );
  assert.equal(beforeBoxes.length, 8, "all 8 trend cards shown when all 6 OS sections are ticked");
  // Check 2-column grid at 1440 px: first two cards share the same top.
  assert.equal(beforeBoxes[0].top, beforeBoxes[1].top, "2 columns at 1440 px");

  // Append points 3 (null CPU gap) and 4 so next poll picks them up.
  const col1Id = [...allCols.keys()][0];
  const col1 = allCols.get(col1Id);
  col1.view.os.points = [...osSeries.points];
  col1.view.os.next = osSeries.points.length;
  await waitFor(
    async () => (await text(`${view("host")} [data-trend-card="cpu"] [data-trend-latest]`)) === "52%",
    "live OS points 3 and 4 to arrive",
  );
  const afterBoxes = await page.$$eval(`${view("host")} .trend-card`, (cards) =>
    cards.map((c) => {
      const r = c.getBoundingClientRect();
      return { id: c.dataset.trendCard, top: Math.round(r.top), height: Math.round(r.height) };
    }),
  );
  assert.deepEqual(afterBoxes, beforeBoxes, "zero layout shift when new points arrive");
  const cpuCard = `${view("host")} [data-trend-card="cpu"]`;
  assert.equal(await page.$(`${cpuCard} .trend-card-head [data-trend-latest]`), null, "multi-series chart has no ambiguous headline value");
  assert.deepEqual(await page.$$eval(`${cpuCard} .time-chart-legend-item`, (els) => els.map((el) => [el.querySelector("span").textContent, el.querySelector("[data-trend-latest]").textContent.trim()])),
    [["Busy", "52%"], ["Waiting for disk", "8.4%"], ["Steal", "0.4%"]], "every CPU series names its latest value");
  assert.ok(await page.$$eval(`${view("host")} .trend-card`, (cards) => cards.every((card) => {
    const labels = card.querySelectorAll(".time-chart-legend-item");
    return labels.length <= 1 || [...labels].every((label) => label.querySelector("[data-trend-latest]"));
  })), "all multi-series legends pair each label with a latest value");
  assert.ok(await page.$(`${view("host")} [data-trend-card="memory"] .trend-card-latest`), "single-series chart keeps the large latest value");
  assert.deepEqual(await page.$$eval(`${view("host")} [data-trend-card="memory"] .time-chart-tick[text-anchor="end"]:not([data-time-tick])`,
    (els) => els.map((e) => e.textContent)), ["0 B", "1.5 GiB", "3 GiB"], "a byte axis has round binary ticks");
  assert.ok(await page.$$eval(`${view("host")} .time-chart-svg`, (charts) => charts.every((svg) => {
    const left = svg.getBoundingClientRect().left;
    return [...svg.querySelectorAll(".time-chart-tick")].every((tick) => tick.getBoundingClientRect().left >= left - 0.5);
  })), "no axis label is cut off at the left edge");
  assert.doesNotMatch(await text(`${cpuCard} [data-trend-stats]`), /Lowest|Highest/, "multi-series extrema go in the table under series names");
  assert.deepEqual(await page.$$eval(`${cpuCard} [data-time-tick]`, (els) => els.map((el) => el.textContent)),
    ["0:00", "0:05", "0:10", "0:15", "0:20"], "round ticks begin at zero instead of the first sample");
  assert.doesNotMatch(await text(`${cpuCard} [data-chart-readout]`), /Hover|arrow keys/);
  assert.match(await h.popover("How to read it: CPU"), /Hover or use arrow keys to inspect samples/);
  // Point 3 has null CPU: point 4 must be an isolated dot (circle), NOT bridged across the gap!
  assert.equal(await page.$$eval(`${view("host")} [data-trend-card="cpu"] [data-series-line="busy"] circle`, (els) => els.length), 1, "null gap breaks line leaving isolated dot");

  // Chart keyboard navigation updates live region; hover does not.
  await page.focus(`${view("host")} [data-trend-card="cpu"] .time-chart-frame`);
  await page.keyboard.press("ArrowRight");
  const liveAfterKey = await text(`${view("host")} [data-trend-card="cpu"] [data-chart-live]`);
  assert.match(liveAfterKey, /0:05: Busy 38%/);
  await page.keyboard.press("ArrowRight");
  await page.keyboard.press("ArrowRight");
  const liveAtNull = await text(`${view("host")} [data-trend-card="cpu"] [data-chart-live]`);
  assert.match(liveAtNull, /0:15: Busy no value/, "null reads as no value, never 0");
  // Open "Show as table" disclosure.
  await page.click(`${view("host")} [data-trend-card="cpu"] .time-chart-table-disclosure summary`);
  await page.waitForSelector(`${view("host")} [data-trend-card="cpu"] .time-chart-table tbody tr`, { visible: true });
  const cpuRows = await page.$$eval(`${view("host")} [data-trend-card="cpu"] .time-chart-table tbody tr`, (rows) => rows.map((r) => r.textContent));
  assert.equal(cpuRows.length, 4);
  assert.match(cpuRows[2], /0:15———/, "null row shows em-dash placeholder, never 0");
  assert.deepEqual(await page.$$eval(`${cpuCard} tfoot tr`, (rows) => rows.map((row) => row.textContent)),
    ["Lowest38%4.2%0.2%", "Highest52%8.4%0.4%"], "extrema are aligned with named series columns");
  await page.click(`${view("host")} [data-trend-card="cpu"] .time-chart-table-disclosure summary`);

  await shoot("live-os", { live: true });

  // F5/F6: a missing last sample stays missing, and late busy devices win.
  const sevenDisks = Object.fromEntries(["sda2", "sdb", "sdc", "sdd", "sde", "sdf", "sdg"].map((name, i) => [name, {
    util_pct: i < 4 ? i + 1 : 70 + i, read_kib_per_s: i, write_kib_per_s: i * 2,
    read_await_ms: 1 + i, write_await_ms: 2 + i,
  }]));
  col1.view.os.points.push({ ...osSeries.points.at(-1), s: 21, disks: sevenDisks,
    cpu_busy_pct: null, mem_available_bytes: null });
  const diskBusy = `${view("host")} [data-trend-card="disks-busy"]`;
  const diskWait = `${view("host")} [data-trend-card="disks-wait"]`;
  await waitFor(async () => !!(await page.$(`${diskBusy} [data-series-line="sdg"]`)), "busiest disks selected");
  assert.deepEqual(await page.$$eval(`${diskBusy} [data-series-line]`, (els) => els.map((el) => el.dataset.seriesLine)), ["sdg", "sdf", "sde"]);
  assert.deepEqual(await page.$$eval(`${diskWait} [data-series-line]`, (els) => els.map((el) => el.dataset.seriesLine)),
    ["sdg-write", "sdg-read", "sdf-write", "sdf-read", "sde-write", "sde-read"]);
  for (const chart of [diskBusy, diskWait]) assert.equal(await text(`${chart} [data-chart-note]`),
    "Shows the 3 busiest of 7 disks. The report after Stop lists every disk.");
  assert.equal(await text(`${view("host")} [data-trend-card="memory"] .trend-card-latest`), "not available");
  assert.equal(await text(`${cpuCard} [data-series-latest="busy"]`), "not available");
  const diskColors = () => page.$$eval(`${diskBusy} .time-chart-legend-item`, (els) => Object.fromEntries(els.map((el) =>
    [el.querySelector("span").textContent, el.querySelector("line").getAttribute("stroke")])));
  const colorsBefore = await diskColors();
  col1.view.os.points.push({ ...osSeries.points.at(-1), s: 22,
    disks: { ...sevenDisks, sde: { ...sevenDisks.sde, util_pct: 99 } } });
  await waitFor(async () => (await page.$$eval(`${diskBusy} [data-series-line]`, (els) => els[0]?.dataset.seriesLine)) === "sde", "disk rank changes");
  assert.deepEqual(await diskColors(), colorsBefore, "a disk keeps its color when its rank changes");

  // Irregular sample times and longer windows still get a bounded, evenly
  // spaced time scale. Appending points exercises the real incremental merge.
  for (const [seconds, expected] of [
    [[27, 41, 59], ["0:00", "0:15", "0:30", "0:45", "1:00"]],
    [[61, 119, 181, 239], ["0:00", "1:00", "2:00", "3:00", "4:00"]],
  ]) {
    col1.view.os.points.push(...seconds.map((s) => ({ ...osSeries.points.at(-1), s })));
    col1.view.os.next = col1.view.os.points.length;
    await waitFor(async () => (await page.$$eval(`${cpuCard} [data-time-tick]`, (els) => els.at(-1)?.textContent)) === expected.at(-1), "round tick scale after irregular samples");
    const ticks = await page.$$eval(`${cpuCard} [data-time-tick]`, (els) => els.map((el) => ({ text: el.textContent, x: Number(el.getAttribute("x")) })));
    assert.deepEqual(ticks.map((tick) => tick.text), expected);
    const step = ticks[1].x - ticks[0].x;
    assert.ok(ticks.slice(1).every((tick, i) => Math.abs(tick.x - ticks[i].x - step) < 0.01), "ticks have equal spatial spacing independent of sample times");
  }

  // F1 also covers an active list answer arriving after terminal detail.
  holdNextList = true;
  await h.view("top");
  await h.view("host");
  await waitFor(() => heldList !== null, "active summary held before Stop");

  // Stop the OS-only collection.
  await page.click(`${view("host")} [data-action="collect-stop"]`);
  await page.waitForSelector(`${view("host")} [data-action="collect-start"]`, { visible: true });
  const terminalListResponse = page.waitForResponse((response) => response.url().endsWith("/api/remote/trace/list"));
  await heldList.request.respond({ status: 200, contentType: "application/json", body: JSON.stringify(heldList.body) });
  await terminalListResponse;
  heldList = null;
  await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.equal(await page.$(`${view("host")} [data-action="collect-stop"]`), null, "late active summary never revives a completed detail");
  assert.match(await text(`${view("host")} [data-collect-status]`), /Collected 0:20 on db1, stopped by you\./);
  assert.ok(await page.$(`${view("host")} [data-setup-summary]`), "checklist collapses behind summary once results arrive");
  assert.equal(await text(`${view("host")} #collect-live-h`), "Over time", "a finished collection is not live");
  assert.match(await text(`${view("host")} [data-setup-summary]`), /^What to collect:/, "after the end the line names what the next Start collects");
  await page.waitForSelector(`${view("host")} [data-host-report] .tile-grid`, { visible: true });
  assert.deepEqual(
    await page.$$eval(`${view("host")} .host-checks [data-diagnostic]`, (els) => els.map((e) => e.dataset.diagnostic)),
    ["host_io_pressure", "host_swap"],
  );
  assert.equal((await text(view("host"))).includes("— "), false, "no em dash joins phrases");
  await shoot("results-os");

  // F9: Refresh every view remains reachable after a collection is selected.
  await h.view("top");
  await openRefreshMenu(page);
  await page.click('.view-refresh-menu [data-action="refresh-all"]');
  await waitFor(() => state.seen.length > 0, "Refresh every view read the host");
  await h.view("host");
  await page.waitForSelector(`${view("host")} [data-last-reading-row]`, { visible: true });
  await waitFor(async () => !(await page.$(".server-place .refresh-all-stop")), "Refresh every view finished");
  assert.equal(await page.$eval(`${view("host")} .collect-history-list li:first-child button`, (el) => el.hasAttribute("data-last-reading-row")), true);
  assert.match(await text(`${view("host")} [data-last-reading-row]`), /Last reading \(Refresh every view\)/);
  const readingWhen = await page.evaluate((iso) => {
    const at = new Date(iso), now = new Date();
    return at.toDateString() === now.toDateString() ? at.toLocaleTimeString() : `${at.toLocaleDateString()} ${at.toLocaleTimeString()}`;
  }, hostReport.read_at);
  assert.equal(await text(`${view("host")} [data-last-reading-row] .collect-history-when`), readingWhen);
  await clickAt(`${view("host")} [data-last-reading-row]`);
  await page.waitForSelector(`${view("host")} [data-last-reading]`, { visible: true });
  assert.equal(await page.$eval(`${view("host")} [data-last-reading-row]`, (el) => el.getAttribute("aria-current")), "true");
  assert.equal(await page.$(`${view("host")} [data-collect-live]`), null);
  await clickAt(`${view("host")} [data-collection-row="${col1Id}"]`);
  await page.waitForSelector(`${view("host")} [data-collect-live="${col1Id}"]`, { visible: true });
  assert.equal(await page.$(`${view("host")} [data-last-reading]`), null);
  assert.equal(await page.$eval(`${view("host")} [data-collection-row="${col1Id}"]`, (el) => el.getAttribute("aria-current")), "true");
  // A new Start still opens its live collection from Last reading.
  await clickAt(`${view("host")} [data-last-reading-row]`);

  // Start again directly from the finished summary at minimum window size.
  // No Change click or checklist reopening is needed to reuse this choice.
  const lastChoice = structuredClone(calls.plan.at(-1));
  await page.setViewport({ width: 720, height: 560 });
  await page.click(`${view("host")} [data-action="collect-start"]`);
  await page.waitForSelector(`${view("host")} [data-action="collect-stop"]`, { visible: true });
  await page.waitForSelector(`${view("host")} [data-trend-card="cpu"] [data-series-line="busy"] path`, { visible: true });
  await firstScreen("Start again at 720 x 560");
  assert.deepEqual(calls.plan.at(-1), lastChoice, "Start reuses the choice shown in the summary");
  assert.equal(await page.$(`${view("host")} [data-collect-setup]`), null, "starting again keeps the checklist collapsed");
  await shoot("live-reused-choice", { live: true });
  await page.click(`${view("host")} [data-action="collect-stop"]`);
  await page.waitForSelector(`${view("host")} [data-action="collect-start"]`, { visible: true });
  await page.waitForSelector(`${view("host")} [data-host-report] .tile-grid`, { visible: true });

  // Diagnostic inspector opens on click.
  await h.select(`${view("host")} [data-diagnostic="host_io_pressure"]`);
  assert.match(await h.inspector(), /Tasks waited on the disk/);
  await page.click(".detail-back");
  await page.waitForFunction(() => !document.querySelector(".view-inspector"));

  // ---- 5. Limit reached + partial OS sections ----------------------------------
  await clickAt(`${view("host")} [data-action="change-setup"]`);
  await clickAt(`${view("host")} [data-os-section="pressure"] input[type="checkbox"]`);
  await clickAt(`${view("host")} [data-os-section="network"] input[type="checkbox"]`);
  await clickAt(`${view("host")} [data-action="collect-start"]`);
  await page.waitForSelector(`${view("host")} [data-action="collect-stop"]`, { visible: true });
  const col2Id = [...allCols.keys()].at(-1);
  const col2 = allCols.get(col2Id);
  const end2 = new Date(Date.parse(col2.view.started_at) + 300000).toISOString();
  col2.view = {
    ...col2.view,
    state: "done",
    ended_by: "limit",
    finished_at: end2,
    os: { ...col2.view.os, state: "done", report: { ...hostReport, sections: col2.view.os.sections }, family },
  };
  await page.waitForSelector(`${view("host")} [data-action="collect-start"]`, { visible: true, timeout: 8000 });
  assert.match(await text(`${view("host")} [data-collect-status]`), /Collected 5:00 on db1, at its limit\./);
  assert.equal(await page.$(`${view("host")} [aria-labelledby="collect-os-pressure-h"]`), null, "unselected Pressure omitted from report");
  assert.equal(await page.$(`${view("host")} [aria-labelledby="collect-os-network-h"]`), null, "unselected Network omitted from report");

  // ---- 6. Plan refusals: memory, needs_check + sudoers_line --------------------
  await clickAt(`${view("host")} [data-action="change-setup"]`);
  await clickAt(`${view("host")} [data-catalog="cpu_profile"] input[type="checkbox"]`);
  planHandler = () => ({
    status: 400,
    body: { error: "Needs 192 MiB but only 180 MiB is free. Untick some recordings.", code: "memory" },
  });
  await clickAt(`${view("host")} [data-action="collect-start"]`);
  await page.waitForSelector(`${view("host")} [data-plan-error]`, { visible: true });
  assert.match(await text(`${view("host")} [data-plan-error]`), /Needs 192 MiB.*Untick some recordings/);
  assert.equal(await page.$("dialog.collect-confirm"), null);

  const beforeRecheck = calls.readiness.length;
  planHandler = () => ({
    status: 400,
    body: {
      error: "Host state changed. Check the host again.",
      code: "needs_check",
      sudoers_line: "ops ALL=(root) NOPASSWD: /usr/bin/bpftrace -f json -",
    },
  });
  await clickAt(`${view("host")} [data-action="collect-start"]`);
  await page.waitForSelector(`${view("host")} [data-plan-error] [data-action="check-host-again"]`, { visible: true });
  assert.ok((await text(`${view("host")} [data-plan-error]`)).includes("NOPASSWD: /usr/bin/bpftrace"));
  await clickAt(`${view("host")} [data-plan-error] [data-action="check-host-again"]`);
  await page.waitForSelector(`${view("host")} [data-plan-error]`, { hidden: true });
  assert.equal(calls.readiness.length, beforeRecheck + 1);
  planHandler = null;
  assert.ok(await page.$(`${view("host")} [data-collect-setup]`), "a refused Start leaves the checklist open to change");

  // ---- 7. One ConfirmSheet for 3 recordings + Escape cancels cleanly -----------
  // Untick OS so recordings open first cleanly.
  await clickAt(`${view("host")} [data-group="os"] input[aria-label="All OS statistics"]`);
  await clickAt(`${view("host")} [data-group="os"] input[aria-label="All OS statistics"]`);
  // Tick fsync_by_file and page_faults_oom (cpu_profile is already ticked).
  await clickAt(`${view("host")} [data-catalog="fsync_by_file"] input[type="checkbox"]`);
  await clickAt(`${view("host")} [data-catalog="page_faults_oom"] input[type="checkbox"]`);

  const runsBeforeConfirm = calls.run.length;
  await clickAt(`${view("host")} [data-action="collect-start"]`);
  await page.waitForSelector("dialog.collect-confirm[open]", { visible: true });
  const sheetText = await text("dialog.collect-confirm");
  assert.match(sheetText, /Start collecting/);
  assert.match(sheetText, /CPU profile.*fsync by file kind.*Page faults and OOM/s);
  assert.match(sheetText, /sudo -n -- \/usr\/bin\/bpftrace -f json -/);
  assert.match(sheetText, /kill -0 1987654321/);
  assert.match(sheetText, /harmless signal to a process number that cannot exist/);
  assert.match(sheetText, /Ends only at its own limit/);
  assert.match(sheetText, /sudoers does not confirm env_keep/);
  assert.equal(await page.$$eval("dialog.collect-confirm .collect-confirm-programs details", (els) => els.length), 3, "one disclosure per program");
  assert.equal(calls.run.length, runsBeforeConfirm, "nothing runs before confirmation");
  await shoot("confirm");
  await page.keyboard.press("Escape");
  await page.waitForSelector("dialog.collect-confirm", { hidden: true });
  assert.equal(calls.run.length, runsBeforeConfirm, "Escape starts nothing");

  // ---- 8. Run 3 recordings: poll loss + recovery, stop fail + Try Stop again,
  //         partial failure, flame graph (41 s item duration), histogram + notes cap + context ----
  await clickAt(`${view("host")} [data-action="collect-start"]`);
  await page.waitForSelector("dialog.collect-confirm[open]", { visible: true });
  await clickText("dialog.collect-confirm", "Start collecting");
  await page.waitForSelector(`${view("host")} [data-item="cpu_profile"][data-item-state="running"]`, { visible: true });
  const col3Id = [...allCols.keys()].at(-1);
  const col3 = allCols.get(col3Id);

  // Simulate poll loss, then recovery.
  failNextPoll = true;
  await waitFor(
    async () => (await text(`${view("host")} [data-poll-warning]`)) === "Could not read the collection. Trying again.",
    "poll loss warning",
  );
  assert.ok(await page.$(`${view("host")} [data-item="cpu_profile"]`), "poll loss keeps everything on screen");
  failNextPoll = false;
  await waitFor(async () => (await text(`${view("host")} [data-poll-warning]`)) === "", "poll recovery clears warning");

  // Stop fails first time -> shows backend stop.message + Try Stop again, toolbar Stop re-enabled.
  let stopAttempts = 0;
  stopHandler = (body) => {
    stopAttempts += 1;
    const rec = allCols.get(body.collection_id);
    if (stopAttempts === 1) {
      rec.view = {
        ...rec.view,
        state: "stopping",
        stop: { requested_at: new Date().toISOString(), signal: "failed", message: "SSH timed out sending kill -0.", ends_by: new Date(Date.now() + 60000).toISOString() },
      };
      return { status: 200, body: { ...rec.view, seq: ++seq } };
    }
    const itemStart = "2026-12-29T18:01:00+00:00";
    const itemEnd = "2026-12-29T18:01:41+00:00";
    rec.view = {
      ...rec.view,
      state: "stopping",
      stop: { requested_at: itemEnd, signal: "sent", message: null, ends_by: null },
      items: [
        { ...rec.view.items[0], state: "resolving", started_at: itemStart, ended_at: null, has_result: false },
        { ...rec.view.items[1], state: "done", started_at: itemStart, ended_at: itemEnd, has_result: true },
        { ...rec.view.items[2], state: "failed", started_at: itemStart, ended_at: itemEnd, message: "bpftrace exited with status 1.", has_result: false },
      ],
    };
    rec.results.fsync_by_file = histRec.result;
    rec.results.cpu_profile = stacksRec.result;
    return { status: 200, body: { ...rec.view, seq: ++seq } };
  };

  await clickAt(`${view("host")} [data-action="collect-stop"]`);
  await page.waitForSelector(`${view("host")} [data-action="retry-stop"]`, { visible: true });
  assert.match(await text(`${view("host")} [data-collect-status]`), /SSH timed out sending kill -0\./);
  assert.equal(await page.$eval(`${view("host")} [data-action="collect-stop"]`, (b) => b.disabled), false, "Stop re-enabled when stop signal fails");

  // Click Try Stop again -> cpu resolving, fsync done, page_faults_oom failed!
  await clickAt(`${view("host")} [data-action="retry-stop"]`);
  await page.waitForSelector(`${view("host")} [data-item="cpu_profile"][data-item-state="resolving"]`, { visible: true });
  assert.match(await text(`${view("host")} [data-item="cpu_profile"]`), /Resolving names/);
  assert.match(await text(`${view("host")} [data-item="page_faults_oom"] [data-item-error]`), /bpftrace exited with status 1/);
  // fsync_by_file is already done (first result -> opens automatically, histogram renders while cpu_profile still resolves!).
  await page.waitForSelector(`${view("host")} .rec-hist[data-series="redo log"] .rec-hist-row`, { visible: true });
  const resultSizes = await page.$$eval(`${view("host")} .rec-hist-label, ${view("host")} .rec-hist-count, ${view("host")} .rec-notes li`, (els) => els.map((el) => ({
    size: getComputedStyle(el).fontSize,
    base: getComputedStyle(el).getPropertyValue("--text-base").trim(),
  })));
  assert.ok(resultSizes.length > 0 && resultSizes.every(({ size, base }) => size === base), "histogram labels, counts and notes use workspace text size");
  assert.equal(await page.$$eval(`${view("host")} .rec-hist-row[data-empty]`, (els) => els.length), 0, "neighboring buckets have no empty row between them");
  assert.deepEqual(
    await page.$$eval(`${view("host")} .rec-notes li`, (els) => els.map((e) => e.textContent)),
    histRec.result.notes,
  );
  assert.equal(await page.$(`${view("host")} .rec-notes img, ${view("host")} .rec-notes b`), null, "HTML-looking notes stay literal text");

  // Finish cpu_profile -> collection done with SQL context.
  const doneStart = "2026-12-29T18:01:00+00:00";
  const doneEnd = "2026-12-29T18:01:41+00:00";
  col3.view = {
    ...col3.view,
    state: "done",
    ended_by: "user",
    started_at: doneStart,
    finished_at: doneEnd,
    items: [
      { ...col3.view.items[0], state: "done", started_at: doneStart, ended_at: doneEnd, has_result: true },
      col3.view.items[1],
      col3.view.items[2],
    ],
    context: contexts.partial,
  };
  await page.waitForSelector(`${view("host")} [data-action="show-result"][data-catalog="cpu_profile"]`, { visible: true, timeout: 8000 });
  await clickAt(`${view("host")} [data-action="show-result"][data-catalog="cpu_profile"]`);
  await page.waitForSelector(`${view("host")} .rec-chart svg.mfc-flame g[data-node-id]`, { visible: true, timeout: 10000 });
  assert.match(await text(`${view("host")} [data-result-item="cpu_profile"]`), /380 samples over 41 s/, "duration uses item started_at and ended_at");
  assert.match(await text(`${view("host")} [data-recording-context]`), /1 top statement changed; 1 wait event changed\. Open Top statements$/);
  const contextSpan = await page.evaluate((context) => `(${new Date(context.started_at).toLocaleTimeString()} to ${new Date(context.ended_at).toLocaleTimeString()})`, contexts.partial);
  assert.ok((await text(`${view("host")} [data-recording-context]`)).includes(contextSpan), "SQL context names its own window");
  const collectionSpan = await page.evaluate(([from, to]) => `(${new Date(from).toLocaleTimeString()} to ${new Date(to).toLocaleTimeString()})`, [doneStart, doneEnd]);
  assert.equal((await text(`${view("host")} [data-recording-context]`)).includes(collectionSpan), false, "SQL context never borrows collection times");
  await shoot("results-ebpf");
  stopHandler = null;

  // ---- 9. Events result (page_faults_oom) + Keep + Delete confirmation ---------
  await clickAt(`${view("host")} [data-action="change-setup"]`);
  await clickAt(`${view("host")} [data-catalog="cpu_profile"] input[type="checkbox"]`);
  await clickAt(`${view("host")} [data-catalog="fsync_by_file"] input[type="checkbox"]`);
  await clickAt(`${view("host")} [data-action="collect-start"]`);
  await page.waitForSelector("dialog.collect-confirm[open]", { visible: true });
  await clickText("dialog.collect-confirm", "Start collecting");
  await page.waitForSelector(`${view("host")} [data-action="collect-stop"]`, { visible: true });
  const col4Id = [...allCols.keys()].at(-1);
  const col4 = allCols.get(col4Id);
  const end4 = new Date(Date.parse(col4.view.started_at) + 30000).toISOString();
  col4.results.page_faults_oom = eventsResult;
  col4.view = {
    ...col4.view,
    state: "done",
    ended_by: "finished",
    finished_at: end4,
    items: [{ ...col4.view.items[0], state: "done", ended_at: end4, has_result: true }],
    context: contexts.unavailable,
  };
  await page.waitForSelector(`${view("host")} .rec-fault-summary`, { visible: true, timeout: 8000 });
  assert.match(await text(`${view("host")} [data-collect-status]`), /every recording ended\./);
  assert.match(await text(`${view("host")} .rec-fault-summary`), /1,500/);
  assert.match(await text(`${view("host")} [data-result-item="page_faults_oom"]`), /OOM kill of another process/);
  assert.match(await text(`${view("host")} [data-recording-context]`), /^No SQL context for this collection\./);

  // Keep, then Delete asks once via ConfirmSheet.
  await clickAt(`${view("host")} [data-action="keep-collection"]`);
  await page.waitForSelector(`${view("host")} [data-collection-saved]`, { visible: true });
  assert.equal(calls.save.length, 1);
  await clickAt(`${view("host")} [data-action="delete-collection"]`);
  await page.waitForSelector("dialog.collect-delete-confirm[open]", { visible: true });
  await clickText("dialog.collect-delete-confirm", "Delete");
  await page.waitForSelector("dialog.collect-delete-confirm", { hidden: true });
  assert.equal(calls.del.length, 1);

  // ---- 10. Connection switch & Reload during a running collection --------------
  if (await page.$(`${view("host")} [data-action="change-setup"]`)) {
    await clickAt(`${view("host")} [data-action="change-setup"]`);
  }
  await clickAt(`${view("host")} [data-catalog="page_faults_oom"] input[type="checkbox"]`); // untick
  await clickAt(`${view("host")} [data-group="os"] input[aria-label="All OS statistics"]`); // tick all OS
  await clickAt(`${view("host")} [data-os-section="network"] input[type="checkbox"]`); // differs from the default choice after a reload
  await clickAt(`${view("host")} [data-action="collect-start"]`);
  await page.waitForSelector(`${view("host")} [data-action="collect-stop"]`, { visible: true });
  const runningId = [...allCols.keys()].at(-1);

  // Switch to db2-prod -> sees idle state for db2-prod, db1-prod keeps running.
  await page.click('.main-nav button[data-place="home"]');
  await page.waitForSelector("#connections-table", { visible: true });
  await connectionAction(page, "db2-prod", "Use");
  await h.workload();
  await h.view("host");
  await waitFor(
    async () => (await text(`${view("host")} [data-collect-status]`)) === "Nothing is being collected on this host.",
    "db2-prod shows its own idle state",
  );
  assert.equal(await page.$(`${view("host")} [data-action="collect-stop"]`), null);

  // Switch back to db1-prod -> finds running collection again!
  await page.click('.main-nav button[data-place="home"]');
  await page.waitForSelector("#connections-table", { visible: true });
  await connectionAction(page, "db1-prod", "Use");
  await h.workload();
  await h.view("host");
  await page.waitForSelector(`${view("host")} [data-action="collect-stop"]`, { visible: true });
  assert.ok(await page.$(`${view("host")} [data-collect-live="${runningId}"]`));

  // Reload while collecting -> traceList finds running collection and continues with its points!
  await page.reload({ waitUntil: "networkidle0" });
  await page.click('.main-nav button[data-place="home"]');
  await page.waitForSelector("#connections-table", { visible: true });
  await connectionAction(page, "db1-prod", "Use");
  await h.workload();
  await h.view("host");
  await page.waitForSelector(`${view("host")} [data-action="collect-stop"]`, { visible: true });
  await page.waitForSelector(`${view("host")} [data-trend-card="cpu"] [data-series-line="busy"] path`, { visible: true });
  assert.equal(await text(`${view("host")} [data-setup-summary] > span`), "Collecting: OS: CPU, Memory and swap, Pressure, Disks, mysqld threads",
    "after a reload the line names what is running, not the default choice");
  // The last reading can be opened meanwhile; the locked checklist stays closed.
  await h.view("top");
  await openRefreshMenu(page);
  await page.click('.view-refresh-menu [data-action="refresh-all"]');
  await h.view("host");
  await page.waitForSelector(`${view("host")} [data-last-reading-row]`, { visible: true });
  await waitFor(async () => !(await page.$(".server-place .refresh-all-stop")), "Refresh every view finished");
  await clickAt(`${view("host")} [data-last-reading-row]`);
  await page.waitForSelector(`${view("host")} [data-collect-live]`, { hidden: true });
  assert.equal(await page.$(`${view("host")} [data-collect-setup]`), null, "the checklist stays closed while a collection runs");
  assert.match(await text(`${view("host")} [data-setup-summary]`), /^Collecting: /);
  await clickAt(`${view("host")} [data-collection-row="${runningId}"]`);
  await page.waitForSelector(`${view("host")} [data-collect-live="${runningId}"]`, { visible: true });
  // The backend no longer knows the collection (deleted elsewhere, app restarted): stop asking, offer Start.
  allCols.delete(runningId);
  await page.waitForSelector(`${view("host")} [data-action="collect-start"]`, { visible: true, timeout: 8000 });
  assert.equal(await text(`${view("host")} [data-poll-warning]`), "", "a missing collection is not a lost connection");

  // F3: a failed past detail read is visible and retries only on click.
  colsByProfile["p-db1"].delete(runningId);
  const pastId = "past-retry";
  const past = { profileId: "p-db1", results: {}, view: { ...structuredClone(col1.view), collection_id: pastId,
    context: { ...contexts.partial, started_at: undefined, ended_at: undefined } } };
  allCols.set(pastId, past);
  colsByProfile["p-db1"].set(pastId, past);
  detailFailures.add(pastId);
  await h.view("top");
  await h.view("host");
  await clickAt(`${view("host")} [data-collection-row="${pastId}"]`);
  await page.waitForSelector(`${view("host")} [data-detail-error]`, { visible: true });
  assert.match(await text(`${view("host")} [data-detail-error]`), /Could not read this collection\..*Saved file is temporarily unreadable\./s);
  assert.equal(await text(`${view("host")} [data-action="retry-detail"]`), "Try again");
  const pastReads = () => calls.get.filter((call) => call.collection_id === pastId);
  const readsAfterFailure = pastReads().length;
  await h.view("top");
  await h.view("host");
  await pause(2200);
  assert.equal(pastReads().length, readsAfterFailure, "no automatic retry loop for a past collection");
  detailFailures.delete(pastId);
  detailDelay = 500;
  await clickAt(`${view("host")} [data-action="retry-detail"]`);
  await page.waitForSelector(`${view("host")} [data-detail-loading]`, { visible: true });
  await page.waitForSelector(`${view("host")} [data-detail-loading]`, { hidden: true });
  detailDelay = 0;
  assert.equal(await page.$(`${view("host")} [data-detail-error]`), null);
  assert.deepEqual(pastReads().map((call) => call.after), [0, 0], "retry starts at zero despite the summary's server cursor");
  assert.ok(await page.$(`${view("host")} [data-trend-card="cpu"] [data-series-line="busy"] path`), "retry loaded the earlier points");
  assert.equal(await text(`${view("host")} [data-recording-context]`),
    "SQL context: 1 top statement changed; 1 wait event changed. Open Top statements", "missing context times name no window");

  // Deleting a collection while it is still being read: the late answer does not bring it back.
  const goneId = "deleted-while-read";
  allCols.set(goneId, { profileId: "p-db1", results: {}, view: { ...structuredClone(col1.view), collection_id: goneId, saved: false } });
  colsByProfile["p-db1"].set(goneId, allCols.get(goneId));
  await h.view("top");
  await h.view("host");
  await page.waitForSelector(`${view("host")} [data-collection-row="${goneId}"]`, { visible: true });
  detailDelay = 900;
  const goneRead = page.waitForResponse((response) => response.url().endsWith("/api/remote/trace/get"));
  await clickAt(`${view("host")} [data-collection-row="${goneId}"]`);
  await page.waitForSelector(`${view("host")} [data-detail-loading]`, { visible: true });
  await clickAt(`${view("host")} [data-action="delete-collection"]`);
  await page.waitForSelector(`${view("host")} [data-collection-row="${goneId}"]`, { hidden: true });
  await goneRead;
  detailDelay = 0;
  await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.equal(calls.get.at(-1).collection_id, goneId);
  assert.equal(await page.$(`${view("host")} [data-collection-row="${goneId}"]`), null, "a deleted collection stays deleted");

  // Two lists in flight: the older one arrives last and does not bring back what the newer one no longer has.
  const elsewhereId = "deleted-elsewhere";
  allCols.set(elsewhereId, { ...past, view: { ...past.view, collection_id: elsewhereId } });
  colsByProfile["p-db1"].set(elsewhereId, allCols.get(elsewhereId));
  holdNextList = true;
  await h.view("top");
  await h.view("host");
  await waitFor(() => heldList !== null, "older list held");
  await h.view("top");
  await h.view("host");
  await page.waitForSelector(`${view("host")} [data-collection-row="${elsewhereId}"]`, { visible: true });
  allCols.delete(elsewhereId);
  colsByProfile["p-db1"].delete(elsewhereId);
  await h.view("top");
  await h.view("host");
  await page.waitForSelector(`${view("host")} [data-collection-row="${elsewhereId}"]`, { hidden: true });
  const olderList = page.waitForResponse((response) => response.url().endsWith("/api/remote/trace/list"));
  await heldList.request.respond({ status: 200, contentType: "application/json", body: JSON.stringify(heldList.body) });
  await olderList;
  heldList = null;
  await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.equal(await page.$(`${view("host")} [data-collection-row="${elsewhereId}"]`), null, "an older list never brings a collection back");

  // A kept file changed by hand: the view says so, and the rest of the workspace stays.
  const brokenId = "broken-file";
  allCols.set(brokenId, { ...past, view: { ...structuredClone(past.view), collection_id: brokenId, os: { ...past.view.os, report: {} } } });
  colsByProfile["p-db1"].set(brokenId, allCols.get(brokenId));
  await h.view("top");
  await h.view("host");
  await clickAt(`${view("host")} [data-collection-row="${brokenId}"]`);
  await page.waitForSelector("[data-collection-broken]", { visible: true });
  assert.match(await text("[data-collection-broken]"), /^This collection cannot be shown\. Its file on this computer may be damaged\./);
  await shoot("broken-file");
  await clickAt('[data-action="leave-broken-collection"]');
  await page.waitForSelector(`${view("host")} [data-collection-row="${pastId}"]`, { visible: true });
  assert.ok(await page.$(`${view("host")} [data-action="collect-start"]`), "the view works again");
  allCols.delete(brokenId);
  colsByProfile["p-db1"].delete(brokenId);

  // F7: legacy stack results expose samples in text, tooltips and aria labels.
  const legacyId = "legacy-samples";
  const legacyResult = { ...stacksRec.result, total: 33, early_stop_ratio: 0, early_stop_note: "",
    stacks: [{ thread: "connection", count: 33, frames: ["handle_connection"] }] };
  const legacy = { profileId: "p-db1", results: { cpu_profile: legacyResult }, view: {
    ...structuredClone(col3.view), collection_id: legacyId, saved: true, started_at: null,
    finished_at: null, limit_s: null, interval_s: null, context: null, os: null,
    items: [{ ...col3.view.items[0], seconds: null, started_at: null, ended_at: null }],
  } };
  allCols.set(legacyId, legacy);
  colsByProfile["p-db1"].set(legacyId, legacy);
  await h.view("top");
  await h.view("host");
  await clickAt(`${view("host")} [data-collection-row="${legacyId}"]`);
  await page.waitForSelector(`${view("host")} .rec-chart svg.mfc-flame g[data-node-id]`, { visible: true });
  assert.match(await text(`${view("host")} [data-result-item="cpu_profile"] > p`), /^33 samples\./);
  const legacyText = await text(`${view("host")} [data-result-item="cpu_profile"]`);
  assert.doesNotMatch(legacyText, /samples over|\bms\b|\bµs\b|recording, so they are estimates/);
  const legacyLabels = await page.$$eval(`${view("host")} .rec-chart g[data-node-id]`, (els) => els.map((el) => el.getAttribute("aria-label")));
  assert.ok(legacyLabels.length > 0 && legacyLabels.every((label) => /33 samples, 100.00%/.test(label)));
  await clickAt(`${view("host")} .rec-chart g[data-node-id]:last-child`);
  assert.doesNotMatch(await text(`${view("host")} .rec-chart`), /\bms\b|\bµs\b/);

  // ---- 11. Health's "Open OS and eBPF" button navigates without opening SSH ----
  healthBody = { ...health, host: { state: "no_session", reason: "The Remote management SSH session is not open.", link: null } };
  await h.server();
  await h.view("health");
  await page.waitForSelector(`${view("health")} [data-action="open-host"]`, { visible: true });
  assert.equal(await text(`${view("health")} [data-action="open-host"]`), "Open OS and eBPF");
  const readyBefore = calls.readiness.length;
  await page.click(`${view("health")} [data-action="open-host"]`);
  await page.waitForSelector(view("host"), { visible: true });
  assert.equal(calls.readiness.length, readyBefore, "Open OS and eBPF only navigates");
} finally {
  const errors = h.errors.filter((e) => !/Not mocked/.test(e));
  await h.close();
  assert.deepEqual(errors, [], "no page errors");
  assert.deepEqual(external, [], "nothing leaves this machine");
}
console.log("host-collect: ok");
console.log(`screenshots: ${shots}`);
