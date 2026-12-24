import { chooseConnection, connectionOption } from "./chrome-helpers.mjs";
// Maintenance view of the Server place (Setup): mocked lifecycle
// endpoints answered with reports the real backend computed (ops-fixtures.py:
// tool detection and plans from test_lifecycle's fake tools and replayed
// connections, the dump job running and cancelled, the upgrade checks from
// the live recordings in test/fixtures/lifecycle/), and the real Python server
// for the session, saved connections and the audit trail. Covers: automatic local
// tool detection, tools, the upgrade check with its partial check label, the
// dump preflight refused for a folder with files and the confirmation with the
// exact commands (Cancel and Escape recorded as declined), start, progress
// and Cancel, a lost Start reply recovered from the job list without a second
// Start, restore with the typed target, clone preflight failures explained,
// jobs greyed after a connection switch, session restore of the section and
// rediscovery of a running job after a reload, and 390 px.
import assert from "node:assert/strict";
import path from "node:path";
import { assertPrivilege as assertPrivilegeState, privilegeAnswer, load, open, pause, portalScreenshots } from "./perf-harness.mjs";


// Retain the shared semantic/focus checks, then check the touch-visible feedback.
async function assertPrivilege(page, selector, state, need) {
  await assertPrivilegeState(page, selector, state, need);
  const feedback = await page.$eval(selector, (button, state) => {
    const wrapper = button.closest('.visible-privilege');
    const note = wrapper
      ? wrapper.querySelector(state === 'unknown' ? '.privilege-status-note' : '.account-sr')
      : button.closest('.sheet-actions')?.querySelector('.privilege-confirm-note');
    const visible = (element) => {
      if (!element) return false;
      const rect = element.getBoundingClientRect();
      const style = getComputedStyle(element);
      return rect.width > 1 && rect.height > 1 && style.clipPath === 'none' && style.visibility !== 'hidden';
    };
    return { visible: visible(note), outside: !!note && !button.contains(note), text: note?.textContent || '',
      inlineUnknown: [...button.querySelectorAll('.privilege-unverified')].some(visible) };
  }, state);
  assert.equal(feedback.inlineUnknown, false, 'status never appears inside the action button');
  if (state === 'unknown' || state === 'denied') {
    assert.equal(feedback.visible, state !== 'unknown' || !selector.includes('.ops-actions'), 'read-only preflight hides the unknown note; confirmation retains it');
    assert.equal(feedback.outside, true, 'feedback sits beside or below the button');
    if (state === 'unknown') assert.equal(feedback.text, 'Unverified');
    else if (need) assert.ok(feedback.text.includes(need), feedback.text);
  }
}

const tools = await load("lifecycle-tools-mysql.json");
tools.default_dump_parent = "/Users/dba/Documents/myflames dumps";
const native = await load("upgrade-native-8.0.46-to-8.4.0.json");
const shell = await load("upgrade-shell-8.0.46-to-8.4.0.json");
const dumpPlan = await load("lifecycle-plan-dump.json");
dumpPlan.review_token = "review-dump";
const refused = await load("lifecycle-refused-dump.json");
const restorePlan = await load("lifecycle-plan-restore.json");
const clonePlan = await load("lifecycle-plan-clone.json");
const cloneFailed = await load("lifecycle-plan-clone-failed.json");
const running = await load("lifecycle-job-dump-running.json");
const cancelled = await load("lifecycle-job-dump-cancelled.json");
const done = await load("lifecycle-job-dump-done.json");
const schemas = await load("schemas-mysql-8.4.json");
// The update check covered the used copy of a tool name (mysqldump 8.4.3 in
// /usr/local); the bundled copy beside it was never checked and must not
// inherit the result.
tools.tools.mysqldump.update = { status: "current", latest_version: "8.4.13", checked_at: "2026-11-01T10:00:00Z", source_url: "https://dev.mysql.com/downloads/mysql/", message: "Checked mysqldump Ver 8.4.3 against the 8.4 series." };
// A second mysql copy used for queries only (another role): the update check
// covered tools.mysql (/usr/local), so this used copy must stay Not checked.
tools.copies.push({ ...tools.copies.find((c) => c.path === "/usr/local/bin/mysql"), path: "/opt/homebrew/bin/mysql", realpath: "/opt/homebrew/Cellar/mysql@8.4/8.4.13/bin/mysql", used: true });
tools.tools.mysql.update = { status: "available", latest_version: "8.4.13", checked_at: "2026-11-01T10:00:00Z", source_url: "https://dev.mysql.com/downloads/mysql/", message: "Checked mysql Ver 8.4.3 against the 8.4 series." };

const UPGRADE = "/api/lifecycle/upgrade-check";
const TARGETS = "/api/lifecycle/upgrade-targets";
const targets = await load("lifecycle-upgrade-targets-mysql-8.4.json");
const PREPARE = "/api/lifecycle/prepare";
const START = "/api/lifecycle/start";
const STATUS = "/api/lifecycle/status";
const CANCEL = "/api/lifecycle/cancel";
const JOBS = "/api/lifecycle/jobs";
const DECLINED = "/api/audit/declined";
const REVEAL = "/api/files/local/reveal";
const DUMPINFO = "/api/lifecycle/dump-info";
/** Per-folder dump-info answers (lifecycle-dump-info-1.0); unlisted folders
 * answer remap-allowed, so the read never changes Restore's choices. */
const dumpInfos = new Map();
const dumpInfoDefault = { status: 200, body: {
  schema_version: "lifecycle-dump-info-1.0", tool: { name: "mysqldump", version: "8.4.3" }, engine: "mysql",
  scope: { schemas: ["mftab"], tables: ["orders", "users"] }, structure_only: false, remap_allowed: true,
  remap_reason: "The dump.sql scan found no CREATE DATABASE, CREATE SCHEMA, USE or qualified reference outside the target database.",
} };
/** What the mocked server answers next, per path. */
const next = { upgrade: native, prepare: [], start: [], reveal: [] };
/** Registry-only replies include the immutable start address and how this
 * request matched the owner. Database endpoints remain intercepted below. */
const held = new Map();
const cancelFailures = new Map();
const owners = new Map();
const savedEndpoints = new Map();
const endpoint = (c) => JSON.stringify([c?.profile_id || "", c?.host, c?.port, c?.user, c?.ssl_mode || "", c?.ssl_ca || ""]);
const ownerMatch = (id, c) => {
  const owner = owners.get(id);
  if (!owner) return null;
  if (owner === endpoint(c)) return "endpoint";
  return c?.profile_id && JSON.parse(owner)[0] === c.profile_id && savedEndpoints.get(c.profile_id) === endpoint(c) ? "saved_connection" : null;
};
const snapshot = (j, c) => {
  const owner = JSON.parse(owners.get(j.id));
  return { ...j, started_on: j.started_on || { host: owner[1], port: owner[2] }, owner_match: ownerMatch(j.id, c) };
};
const listed = (c) => [...held.values()].filter((j) => ownerMatch(j.id, c)).map((j) => snapshot(j, c));
const job = (base, id, extra = {}) => ({ ...structuredClone(base), id, ...extra });
// The list of views docked, as a person who docked it: this suite asserts
// the list's markers and keys (server-nav covers the floating default).
const h = await open("/api/lifecycle/tools", "maintenance", {
  "/api/files/local/list": body => ({ status: 200, body: { path: body.path || "/Users/dba", home: "/Users/dba", entries: [], transfers: false } }),
  [REVEAL]: body => next.reveal.shift() || { status: 200, body: { revealed: body.path }, delay: 100 },
  [UPGRADE]: (body) => (typeof body.target_version === "string" && body.target_version.startsWith("9.7")
    ? { status: 400, body: { error: "MySQL Shell 9.6.0 cannot check this pair: the server must be older than the Shell and the target at most 9.6. Install a newer MySQL Shell." } }
    : { status: 200, body: next.upgrade, delay: 50 }),
  [TARGETS]: () => ({ status: 200, body: targets, delay: 50 }),
  "/api/live/catalog": (body) => ({ status: 200, body: { schema_version: "catalog-1.0", level: "tables", schema: body.schema,
    tables: ["orders", "users", "notes"].map((name) => ({ name, type: "table", engine: "InnoDB", rows: 10, bytes: 16384 })),
    truncated: false, limit: 200, prefix: null, after: null, next_after: null, stats: true } }),
  [PREPARE]: () => next.prepare.shift() || { status: 200, body: dumpPlan },
  [START]: (body) => {
    const reply = next.start.shift();
    if (reply?.job) {
      held.set(reply.job.id, { ...reply.job, started_on: { host: body.connection.host, port: body.connection.port } });
      owners.set(reply.job.id, endpoint(body.connection));
    }
    return reply?.status ? reply : { status: 200, body: held.get(reply.job.id) };
  },
  [STATUS]: (body) => (held.has(body.id) && ownerMatch(body.id, body.connection) ? { status: 200, body: snapshot(held.get(body.id), body.connection) } : { status: 400, body: { error: "No such job." } }),
  [CANCEL]: (body) => {
    if (cancelFailures.has(body.id)) return cancelFailures.get(body.id);
    if (!held.has(body.id) || !ownerMatch(body.id, body.connection)) return { status: 400, body: { error: "No such job." } };
    const after = job(cancelled, body.id, { operation: held.get(body.id)?.operation || "dump" });
    held.set(body.id, after);
    return { status: 200, body: snapshot(after, body.connection) };
  },
  [JOBS]: (body) => ({ status: 200, body: { schema_version: "lifecycle-jobs-1.0", jobs: listed(body.connection) } }),
  "/api/live/schemas": { status: 200, body: schemas },
  [DUMPINFO]: (body) => dumpInfos.get(body.directory) || dumpInfoDefault,
  // The Client tools dialog reads this; a static answer keeps detection local.
  "/api/client/tools": { status: 200, body: { schema_version: "client-tools-1.0", installations: [], shells: [], skipped: [],
    choice: { mysql: { path: null, installation: null, error: null }, mariadb: { path: null, installation: null, error: null } } } },
  [DECLINED]: (body, request) => {
    void request.continue();
    return null;
  },
}, { list: "docked" });
const { page, state, text, texts } = h;
const view = '.server-view[data-view="maintenance"]';
const sheet = "dialog.ops-confirm[open]";
const confirmButton = `${sheet} .sheet-actions button:last-of-type`;
const cancelButton = `${sheet} .sheet-actions button:first-child`;
const calls = (p) => state.other.filter((o) => o.path === p);
async function settle(p, n, message) {
  for (let i = 0; i < 100 && calls(p).length < n; i++) await pause(50);
  assert.equal(calls(p).length, n, message || `${p} called ${n} times`);
}
const api = (route, body) =>
  page.evaluate(async (r, b) => {
    const token = (await (await fetch("/api/auth/session", { method: "POST", headers: { "Content-Type": "application/json", "X-Myflames-Bootstrap": "1", "X-Myflames-Token": localStorage.getItem("myflames.session-proof") || "" }, body: "{}" })).json()).token;
    const response = await fetch(r, { method: "POST", headers: { "Content-Type": "application/json", "X-Myflames-Token": token }, body: JSON.stringify(b) });
    return response.json();
  }, route, body);
const audit = () => api("/api/audit/list", {}).then((r) => r.records);
/** The audit records once at least *n* exist (a declined sheet is recorded in the background). */
async function recorded(n) {
  let records = [];
  for (let i = 0; i < 100 && records.length < n; i++) {
    records = await audit();
    if (records.length < n) await pause(50);
  }
  assert.ok(records.length >= n, `${n} audit records`);
  return records;
}
const section = async (label) => {
  if (await page.$(".detail-back")) await page.click(".detail-back");
  // A job card focused by Start scrolls the window (showJob's smooth
  // scrollIntoView, kept below the top bar by .ops-job's scroll margin), so
  // the view toolbar can sit under the sticky top bar, where a mouse click at
  // its center lands on the top bar. Scroll back to the top as a user would
  // until the button itself is what a click at its center reaches (a smooth
  // scroll still in flight can carry the page back down after one scroll),
  // then click with the mouse so hit-testing stays real. The pressed-state
  // check stays strict.
  await page.waitForFunction((v, wanted) => {
    const button = [...document.querySelectorAll(`${v} .segmented button`)].find(b => b.textContent.trim() === wanted);
    if (!button) return false;
    const box = button.getBoundingClientRect();
    if (button.contains(document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2))) return true;
    window.scrollTo({ top: 0, left: 0, behavior: "instant" });
    return false;
  }, {}, view, label);
  await page.locator(`${view} .segmented button ::-p-text(${label})`).click();
  await page.waitForFunction((v, l) => document.querySelector(`${v} .segmented [aria-pressed=true]`)?.textContent === l, {}, view, label);
};
const connect = async (name) => {
  const option = await connectionOption(page, name);
  await chooseConnection(page, option);
  await page.waitForFunction((n) => document.querySelector('.window-toolbar .connection-pill-name')?.textContent === n, {}, name);
};
async function field(label, value) {
  const handle = await page.waitForSelector(`${view} .ops-field label ::-p-text(${label}), ${view} label.ops-field ::-p-text(${label}), ${view} .form-row > label ::-p-text(${label})`);
  const input = await handle.evaluateHandle((span) => span.closest("label").control || span.closest("label").querySelector("input"));
  await input.click({ count: 3 });
  await page.keyboard.press("Backspace");
  if (value) await input.type(value);
}
const preflight = async () => {
  const back = await page.$(`${view} .detail-back`);
  if (back) await back.click();
  // The window footer is fixed over the bottom of the page: a button in the last pixels of the
  // viewport is in view for Puppeteer but covered, so bring it to the middle first.
  await page.$eval(`${view} .ops-actions button`, (e) => e.scrollIntoView({ block: "center" }));
  await page.locator(`${view} .ops-actions button ::-p-text(Start)`).click();
};
const closedSheet = () => page.waitForFunction(() => !document.querySelector("dialog.ops-confirm"));
async function captureSheet(prefix) {
  for (const theme of ['light', 'dark']) {
    await page.evaluate(t => document.documentElement.dataset.theme = t, theme);
    for (const width of [1440, 720]) {
      await page.setViewport({ width, height: width === 720 ? 520 : 900 });
      await page.evaluate(() => document.fonts.ready);
      await page.waitForFunction(() => document.documentElement.scrollWidth <= innerWidth + 1);
      await page.screenshot({ path: path.join(h.shots, `${prefix}-${theme}-${width}.png`) });
    }
  }
  await page.setViewport({ width: 1440, height: 1000 });
  await page.evaluate(() => document.documentElement.dataset.theme = 'light');
}

try {
  // Two saved connections: Primary (the one in use) and Archive (to switch to).
  for (const [name, host, port] of [["Primary", "primary.test", 3306], ["Archive", "archive.test", 3307]])
    await api("/api/profiles/save", { value: { name, host, port, user: "dba", database: "", ssl_mode: "PREFERRED", ssl_ca: "" } });
  await page.reload({ waitUntil: "networkidle0" });
  await h.server();
  await connect("Primary");
  // Maintenance and Service are the last two views in Setup (Extensions appears only on VillageSQL).
  assert.deepEqual(await page.$$eval(".source-list .source-group", (groups) =>
    [...groups.find((g) => g.querySelector("h3").textContent === "Setup").querySelectorAll(".source-item")]
      .slice(-2).map((item) => item.dataset.view)), ["maintenance", "service"]);
  state.fallback = { status: 200, body: tools };
  await h.view("maintenance");
  await page.waitForSelector(`${view} [data-row-key="tool:/usr/local/bin/mysqlsh"]`);
  assert.match(await h.popover("About Maintenance"), /only read.*Audit log/s);
  assert.equal(state.seen.length, 1, "one local tool detection on open");
  assert.equal(state.seen[0].check_updates, false);
  assert.equal(calls(PREPARE).length + calls(START).length, 0, "opening never checks or starts a task");
  await settle(JOBS, 1, "the job list (no database read) is asked once for the connection in use");
  // Health is the Server place's first view: it read once on open for each connection
  // it was shown with (the default one, then Primary). Maintenance itself read nothing else.
  const healthReads = calls("/api/live/health");
  assert.deepEqual(healthReads.map((o) => o.body.connection.host), ["127.0.0.1", "primary.test"], "one on-open Health read per connection");
  // Choosing Primary in the picker checked its readiness (connection readiness contract).
  assert.deepEqual(state.other.filter((o) => o.path !== JOBS && o.path !== "/api/live/health" && o.path !== "/api/live/readiness"), []);

  // Tools on this computer and what they offer for the server.
  state.fallback = { status: 200, body: tools };
  await page.waitForSelector(`${view} [data-row-key="tool:/usr/local/bin/mysqlsh"]`);
  assert.equal(await text(`${view} .summary-text`), "MySQL 8.4.3 · Tools");
  assert.equal(await page.$(`${view} .summary-line .status-pill`), null, "no verdict on a tool list");
  // The Used block at the top: one line per job, with the origin and the why.
  const usedBlock = `${view} [data-client-tools-used]`;
  assert.match(await text(usedBlock), /Queriesmysql 8\.4\.3 · Homebrew mysql@8\.4 · matches this server \(MySQL 8\.4\)/);
  assert.match(await text(usedBlock), /Dumpsmysqldump 8\.4\.3 · Homebrew mysql@8\.4 · matches this server \(MySQL 8\.4\)/);
  assert.match(await text(usedBlock), /Restores/);
  assert.match(await text(usedBlock), /MySQL Shellmysqlsh 9\.6\.0 · Homebrew mysql-shell · newest MySQL Shell found/);
  assert.equal(await page.$(`${usedBlock} [data-role=backup]`), null, "no physical backup line without one");
  assert.match(await text(usedBlock), /Change…/);
  // Change… opens Client tools. Opening it signs in to nothing: the request never carries read_server.
  const toolsReads = () => state.other.filter((o) => o.path === "/api/client/tools");
  const toolsBefore = toolsReads().length;
  await page.locator(`${usedBlock} button ::-p-text(Change…)`).click();
  await page.waitForSelector("dialog.client-tools-dialog[open]");
  for (let i = 0; i < 100 && toolsReads().length === toolsBefore; i++) await new Promise((r) => setTimeout(r, 25));
  assert.equal(toolsReads().length, toolsBefore + 1, "opening Client tools from Change… reads the tools once");
  assert.equal(toolsReads().at(-1).body.read_server, undefined, "Change… never sends read_server");
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector("dialog.client-tools-dialog"));
  // One row per copy: From and Path columns, and the Used marker on the copy
  // chosen for this server (never on the bundled mysqldump beside it).
  const shellRow = `${view} [data-row-key="tool:/usr/local/bin/mysqlsh"]`;
  assert.match(await text(shellRow), /Homebrew mysql-shell/);
  assert.match(await text(shellRow), /\/usr\/local\/bin\/mysqlsh/);
  assert.match(await text(`${view} [data-row-key="tool:/usr/local/bin/mysqldump"]`), /Used/);
  const bundledDumpRow = `${view} [data-row-key="tool:/Applications/myflames.app/Contents/Resources/client-tools/8.4/bin/mysqldump"]`;
  assert.match(await text(bundledDumpRow), /Bundled with myflames/);
  assert.doesNotMatch(await text(bundledDumpRow), /Used/);
  // Only the copy the update check covered carries its result.
  assert.match(await text(`${view} [data-row-key="tool:/usr/local/bin/mysqldump"]`), /Current in checked series/, "the used copy carries the update result");
  assert.match(await text(bundledDumpRow), /Not checked/, "another copy of the same tool was never checked");
  const queryOnlyRow = `${view} [data-row-key="tool:/opt/homebrew/bin/mysql"]`;
  assert.match(await text(queryOnlyRow), /Used/);
  assert.match(await text(queryOnlyRow), /Not checked/, "a used copy the update check did not cover reads Not checked");
  assert.match(await text(`${view} [data-row-key="tool:/usr/local/bin/mysql"]`), /Update available: 8\.4\.13/, "the checked copy keeps its result");
  await h.select(bundledDumpRow);
  assert.doesNotMatch(await h.inspector(), /Latest checked/, "an unchecked copy has no update detail");
  assert.match(await text(`${view} [data-row-key="tool:/usr/local/bin/mysqlpump"]`), /Deprecated/);
  assert.match(await text(`${view} .ops-offered`), /Dumpmysqlsh, mysqldump.*Upgrade checkMySQL Shell \(full check\)/s);
  await h.select(shellRow);
  assert.match(await h.inspector(), /Path\/usr\/local\/bin\/mysqlsh/);
  assert.match(await h.inspector(), /FromHomebrew mysql-shell/);
  assert.match(await h.inspector(), /Why this copynewest MySQL Shell found/);

  // Upgrade check: the partial check without MySQL Shell, labelled as such.
  await section("Upgrade check");
  // Targets come from the release notes and the upgrade paths: 8.4 patches and
  // the next LTS (9.7), newest first. 9.7 needs a newer MySQL Shell than the
  // installed 9.6.0: marked in its option, never the suggested default.
  await page.waitForSelector(`${view} .ops-targets .fact-strip`);
  assert.equal(calls(TARGETS).length, 1, "the target list reads once when Upgrade check opens");
  assert.deepEqual(await page.$$eval(`${view} select[aria-label="Target version"] option`, (els) => els.map((e) => e.value)),
    ["", "9.7.4", "9.7.3", "9.7.2", "9.7.1", "9.7.0", "8.4.13", "8.4.12", "8.4.11", "8.4.10", "8.4.9", "8.4.8", "8.4.7", "8.4.6", "8.4.5", "8.4.4", "custom"]);
  assert.equal(await page.$eval(`${view} select[aria-label="Target version"]`, (e) => e.value), "8.4.13");
  assert.match(await text(`${view} select[aria-label="Target version"] option[value="9.7.4"]`), /^9\.7\.4 · next LTS · needs MySQL Shell 9\.7 or newer$/);
  assert.match(await text(`${view} select[aria-label="Target version"] option[value="8.4.13"]`), /^8\.4\.13 · same series · suggested$/);
  const notes = await text(`${view} .ops-targets`);
  assert.match(notes, /Installed fromRPM packagesSourceMySQL release notes · read 21:20 UTC · 15 releases/);
  assert.doesNotMatch(await text(`${view} .ops-targets .fact-strip`), /MySQL Yum repository/);
  assert.match(await text(`${view} .ops-targets details.ops-details`), /MySQL Yum repository/);
  assert.match(notes, /Target8\.4\.13 \(2026-10-20\) · same series · Release notes/);
  assert.equal(await page.$eval(`${view} .ops-targets a[href*="news-8-4-13"]`, (a) => a.getAttribute("href")), "https://dev.mysql.com/doc/relnotes/mysql/8.4/en/news-8-4-13.html");
  assert.doesNotMatch(notes, /needs MySQL Shell/);
  await page.select(`${view} select[aria-label="Target version"]`, "9.7.4");
  assert.match(await text(`${view} .ops-targets`), /Target9\.7\.4 \(2026-10-20\) · next LTS · needs MySQL Shell 9\.7 or newer · Release notes/);
  assert.equal(await page.$eval(`${view} .ops-targets a[href*="news-9-7-4"]`, (a) => a.getAttribute("href")), "https://dev.mysql.com/doc/relnotes/mysql/9.7/en/news-9-7-4.html");
  await captureSheet("upgrade-targets");
  await page.select(`${view} select[aria-label="Target version"]`, "custom");
  await field("Exact version", "8.4.0");
  await assertPrivilege(page, `${view} .ops-actions button`, "unknown");
  await page.locator(`${view} label.checkbox ::-p-text(Partial check without MySQL Shell)`).click();
  await page.locator(`${view} .ops-actions button ::-p-text(Check upgrade)`).click();
  await settle(UPGRADE, 1);
  assert.equal("config_path" in calls(UPGRADE)[0].body, false, "HTTP upgrade checks never send a local config file path");
  assert.equal(await page.$eval(view, e => [...e.querySelectorAll("label")].some(l => l.textContent.includes("Server configuration file"))), false);
  assert.deepEqual([calls(UPGRADE)[0].body.target_version, calls(UPGRADE)[0].body.prefer_shell], ["8.4.0", false]);
  await page.waitForSelector(`${view} [data-row-key^="finding:"]`);
  assert.equal(await text(`${view} .summary-text`), "MySQL 8.0.46 to 8.4.0 · Partial check (native subset) · 1 error, 4 warnings, 2 notices");
  assert.match(await h.notes(), /Subset; install MySQL Shell for the full check\. This does not establish that an upgrade is safe\./);
  const results = await page.$$eval(`${view} [data-row-key^="finding:"]`, (rows) => rows.map((r) => r.querySelector("td").textContent));
  assert.deepEqual(results, ["Error", "Warning", "Warning", "Notice", "Notice", "Passed", "Not checked"]);
  await h.select(`${view} [data-row-key="finding:0"]`);
  assert.match(await h.inspector(), /Removed variables set in an option file or on the command lineError/);
  assert.match(await h.inspector(), /default_authentication_plugin \(COMMAND_LINE\)/);
  // MySQL Shell: the full check.
  next.upgrade = shell;
  await page.click(`${view} .detail-back`);
  await page.locator(`${view} label.checkbox ::-p-text(Partial check without MySQL Shell)`).click();
  await page.locator(`${view} .ops-actions button ::-p-text(Check upgrade)`).click();
  await settle(UPGRADE, 2);
  assert.equal(calls(UPGRADE)[1].body.prefer_shell, true);
  await page.waitForFunction((v) => /MySQL Shell ·/.test(document.querySelector(`${v} .summary-text`)?.textContent || ""), {}, view);
  assert.equal(await text(`${view} .summary-text`), "MySQL 8.0.46 to 8.4.0 · MySQL Shell · 2 errors, 27 warnings, 2 notices");

  // A target the installed Shell cannot check fails with its own error, which
  // belongs to the Upgrade check tab only: it never shows on Dump or Restore,
  // and leaving the tab clears it.
  await page.select(`${view} select[aria-label="Target version"]`, "9.7.4");
  await page.locator(`${view} .ops-actions button ::-p-text(Check upgrade)`).click();
  await settle(UPGRADE, 3);
  assert.equal(calls(UPGRADE)[2].body.target_version, "9.7.4");
  await page.waitForSelector(`${view} .view-status [role=alert]`);
  assert.match(await text(`${view} .view-status [role=alert]`), /MySQL Shell 9\.6\.0 cannot check this pair/);
  await section("Dump");
  await page.waitForFunction(parent => document.querySelector('.ops-folder-input input')?.value.startsWith(parent + '/'), {}, tools.default_dump_parent);
  assert.equal(calls(PREPARE).length, 0, "suggesting the backend default never prepares a dump");
  assert.equal(await page.$(`${view} .view-status [role=alert]`), null, "the upgrade error never shows on Dump");
  await section("Restore");
  assert.equal(await page.$(`${view} .view-status [role=alert]`), null, "the upgrade error never shows on Restore");
  await section("Upgrade check");
  await page.waitForSelector(`${view} select[aria-label="Target version"]`);
  await pause(150);
  assert.equal(await page.$(`${view} .view-status [role=alert]`), null, "leaving the tab cleared the error");

  // Dump: a folder with files in it is refused at the preflight.
  await section("Dump");
  // The Dump tool select names the resolved programs, as the resolver reports them.
  assert.deepEqual(await page.$$eval(`${view} select[aria-label="Tool"] option`, (os) => os.map((o) => o.textContent)),
    ["Automatic (MySQL Shell 9.6.0 first)", "SQL dump (mysqldump 8.4.3 · Homebrew mysql@8.4)"]);
  await page.select(`${view} select[aria-label="Scope"]`, "schemas");
  // Nothing picked says so, with the hint; every user database picked reads as
  // "All user databases" (and the hint is gone).
  assert.equal(await text(`${view} #ops-dump-schemas`), "No database chosen");
  assert.match(await text(`${view} .ops-dump .form-row-control > .hint`), /Choose at least one database\./);
  await captureSheet("dump-form");
  await page.click(`${view} #ops-dump-schemas`);
  await page.waitForSelector(`#ops-dump-schemas-panel`);
  assert.deepEqual(await page.$eval('#ops-dump-schemas-panel', panel => {
    const style = getComputedStyle(panel);
    const input = getComputedStyle(panel.querySelector('input[type=search]'));
    return [style.gridColumnStart, style.gridColumnEnd, input.maxWidth, input.fontSize];
  }), ['1', '-1', '220px', '12px'], 'database picker keeps its form and toolbar-field styles in the portal');
  await portalScreenshots(page, 'server-databases', `${view} #ops-dump-schemas`, '.schema-picker-panel');
  await page.locator(`#ops-dump-schemas-panel .perf-picker-option ::-p-text(mftab)`).click();
  await page.locator(`#ops-dump-schemas-panel .perf-picker-option ::-p-text(mfother)`).click();
  assert.equal(await text(`${view} #ops-dump-schemas`), "All user databases", "every user database chosen reads as all");
  assert.doesNotMatch(await text(`${view} .ops-dump .form-row-control > .hint`), /Choose at least one database/);
  // A system database on top of every user database is a plain selection, not
  // "All user databases" (the label means exactly the user set).
  await page.locator(`#ops-dump-schemas-panel .perf-picker-foot label ::-p-text(Show system databases)`).click();
  await page.locator(`#ops-dump-schemas-panel .perf-picker-option ::-p-text(mysql)`).click();
  assert.equal(await text(`${view} #ops-dump-schemas`), "3 databases", "a system database on top of every user database reads as a count");
  await page.locator(`#ops-dump-schemas-panel .perf-picker-option ::-p-text(mysql)`).click();
  assert.equal(await text(`${view} #ops-dump-schemas`), "All user databases", "back to exactly the user set");
  await page.locator(`#ops-dump-schemas-panel .perf-picker-option ::-p-text(mfother)`).click();
  await page.keyboard.press("Escape");
  assert.equal(await text(`${view} #ops-dump-schemas`), "mftab");
  await field("Output folder", "/Users/dba/maintenance/busy");
  next.prepare.push({ status: 400, body: { error: `Could not complete the request: ${refused.error}` } });
  await preflight();
  await settle(PREPARE, 1);
  const asked = calls(PREPARE)[0].body;
  assert.deepEqual([asked.operation, asked.directory, asked.schemas, asked.tables, asked.threads, asked.prefer_shell],
    ["dump", "/Users/dba/maintenance/busy", ["mftab"], [], 4, true]);
  await page.waitForSelector(`${view} .ops-preflight-result.has-result`);
  assert.match(await text(`${view} .ops-preflight-result.has-result`), /must not exist or must be empty; refusing to overwrite/);
  assert.equal(await page.$(sheet), null, "no confirmation after a refused preflight");
  // An absent folder: the confirmation with the exact commands, no typed target for a dump.
  await field("Output folder", dumpPlan.target);
  const warningPlan = structuredClone(dumpPlan);
  warningPlan.tool.name = 'mysqlsh';
  warningPlan.warnings = [
    'A consistent snapshot protects InnoDB data only. Concurrent DDL must be avoided.',
    'The reviewed tool options determine whether routines, events and triggers are included.',
    'Shell briefly takes a global read lock; writers wait behind long statements.',
    'MySQL Shell 8.4 is older than the server (8.5) and may fail on it; update MySQL Shell.',
  ];
  next.prepare.push({ status: 200, body: warningPlan });
  await preflight();
  await page.waitForSelector(sheet);
  assert.equal(await text(`${sheet} .eyebrow`), "DUMP");
  assert.equal(await text(`${sheet} h2`), "Dump into the folder backup?");
  assert.equal(await text(`${sheet} .ops-target strong`), dumpPlan.target);
  assert.equal(await text(`${sheet} .ops-commands code`), dumpPlan.commands.join("\n"));
  assert.equal(await page.$(`${sheet} .ops-plan-note`), null, "mysqlsh dump expression is not labeled as a POSIX shell command");
  assert.equal(await page.$eval(`${sheet} .ops-commands pre`, e => e.getAttribute("aria-label")), "Exact commands");
  assert.equal(await page.$(`${sheet} input[type=text]`), null);
  assert.equal(await page.$eval(confirmButton, e => e.classList.contains('primary') && !e.classList.contains('danger-solid')), true);
  assert.match(await text(`${sheet} .inspector-fields`), /Contentsapp \(all tables\)/);
  // The review sheet's Tool field: the resolver's line, with the path below it.
  assert.match(await text(`${sheet} .inspector-fields`), /Toolmysqlsh 8\.4\.3 · Chosen folder · matches this server \(MySQL 8\.4\)\/Users\/dba\/maintenance\/bin\/mysqldump/);
  assert.match(await text(`${sheet} .ops-warning`), /^MySQL Shell .*older than the server/);
  assert.equal(await page.$eval(`${sheet} .ops-warning`, e => !!(e.compareDocumentPosition(e.parentElement.querySelector('.inspector-fields')) & Node.DOCUMENT_POSITION_FOLLOWING)), true);
  assert.equal(await page.$$eval(`${sheet} .ops-warning`, es => es.length), 2, 'routine caveats remain plain notes');
  await captureSheet('dump-confirm');
  assert.equal(await page.evaluate(() => document.activeElement?.textContent), "Cancel");
  await page.keyboard.press("Escape");
  await closedSheet();
  await settle(DECLINED, 1);
  assert.deepEqual([calls(DECLINED)[0].body.operation, calls(DECLINED)[0].body.statements], ["dump", dumpPlan.commands]);
  assert.equal((await recorded(1))[0].status, "declined");
  await preflight();
  await page.waitForSelector(sheet);
  await page.click(cancelButton);
  await closedSheet();
  await settle(DECLINED, 2);
  assert.equal(calls(START).length, 0, "nothing was started");
  await field('Output folder', '/tmp/settings-changed');
  assert.equal(await page.$(`${view} .ops-details`), null, 'form edits hide commands from the previous plan');
  next.prepare.push({ status: 400, body: { error: 'Shell dry run failed for the new settings.' } });
  await preflight();
  await page.waitForFunction(v => document.querySelector(`${v} .ops-preflight-result`)?.textContent.includes('Shell dry run failed'), {}, view);
  assert.equal(await page.$(`${view} .ops-details`), null, 'failed preflight clears old commands');
  await field('Output folder', dumpPlan.target);

  // F3: tables picked for one dump never leak into the next one.
  await page.click(`${view} [data-dump-tables] .perf-picker-button`);
  await page.waitForSelector(".dump-table-panel [data-table=orders]");
  await page.click(".dump-table-panel [data-table=orders] input");
  await page.click(".dump-table-panel [data-table=users] input");
  assert.equal(await page.$eval(".dump-table-panel .perf-picker-all input", (e) => e.checked), false, "picked tables uncheck All tables");
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector(".dump-table-panel"));
  assert.equal(await text(`${view} #ops-dump-tables`), "orders, users");

  // Start, progress, Cancel.
  next.start.push({ job: job(running, "job-1") });
  await preflight();
  await page.waitForSelector(sheet);
  assert.match(await text(`${sheet} .ops-plan-note`), /POSIX shell command/);
  assert.equal(await page.$eval(`${sheet} .ops-commands pre`, e => e.getAttribute("aria-label")), "Exact commands (POSIX shell)");
  assert.match(await text(`${view} .ops-details`), /POSIX shell command/);
  await page.click(confirmButton);
  await settle(START, 1);
  const started = calls(START)[0].body;
  assert.equal('typed_acknowledgement' in started, false, 'ordinary dumps send no acknowledgement');
  assert.equal(started.plan.review_token, "review-dump");
  assert.deepEqual(started.plan, dumpPlan, "Start round-trips the whole prepared plan");
  assert.deepEqual([started.operation, started.typed_target, started.confirmed, started.plan.binding], ["dump", dumpPlan.target, true, dumpPlan.binding]);
  await closedSheet();
  await page.waitForSelector(`${view} .ops-job[data-job=job-1][data-state=running]`);
  assert.equal(await text(`${view} #ops-dump-tables`), "All tables (3)", "a started dump resets the next one to All tables");
  assert.match(await text(`${view} .ops-job`), /Dump · .*Running.*Cancel/);
  assert.match(await text(`${view} .ops-job .ops-progress`), /25%/);
  await page.waitForFunction(() => document.activeElement?.dataset.job === 'job-1');
  assert.equal(await page.$eval(`${view} .ops-job[data-job=job-1]`, e => e.tabIndex), -1, 'Start focuses its job card after closing the sheet');
  // mysqldump is silent: table sizes supply an explicitly approximate percent.
  const mib = 2 ** 20;
  const phase = 'Dumping with mysqldump into dump.sql.';
  held.set('job-1', job(running, 'job-1', { progress: null, phase, elapsed_s: 83,
    output: { written_bytes: 120 * mib, estimated_bytes: 262 * mib },
    events: [{ at: 'now', stream: 'stderr', text: phase }] }));
  const firstCard = `${view} .ops-job[data-job=job-1]`;
  await page.waitForFunction(s => document.querySelector(`${s} .ops-progress`)?.textContent.includes('≈46%'), {}, firstCard);
  assert.match(await text(`${firstCard} .ops-job-facts`), /Dumping with mysqldump.*120.0 MiB written of about 262.0 MiB.*Elapsed 1:23/);
  assert.equal(await page.$(`${firstCard} .ops-log-line`), null, 'phase is not repeated as tool output');
  assert.equal(await page.$eval(`${firstCard} progress`, e => e.hasAttribute('value')), true);
  assert.match(await page.$eval(`${firstCard} .ops-progress`, e => e.title), /Estimated from the server's table sizes/);
  assert.match(await text(`${view} .ops-actions .ops-job-summary`), /Dump running · ≈46% · 120.0 MiB.*Show progress/);
  // Show progress has the same focus behavior, including reduced motion.
  await page.emulateMediaFeatures([{ name: 'prefers-reduced-motion', value: 'reduce' }]);
  await page.locator(`${view} .ops-job-summary button ::-p-text(Show progress)`).click();
  await page.waitForFunction(() => document.activeElement?.dataset.job === 'job-1');
  await page.emulateMediaFeatures([]);
  held.set('job-1', job(running, 'job-1', { progress: null, phase, elapsed_s: 85,
    output: { written_bytes: 314 * mib, estimated_bytes: 262 * mib } }));
  await page.waitForFunction(s => { const text = document.querySelector(`${s} .ops-job-facts`)?.textContent || ''; return text.includes('more than') && /MiB\/s/.test(text); }, {}, firstCard);
  assert.match(await text(`${firstCard} .ops-job-facts`), /314.0 MiB written, more than the 262.0 MiB estimate/);
  assert.match(await text(`${firstCard} .ops-job-facts`), /MiB\/s/, 'rate appears after two output snapshots');
  assert.equal(await page.$eval(`${firstCard} progress`, e => e.hasAttribute('value')), false, 'exceeding the estimate is indeterminate');
  assert.doesNotMatch(await text(`${firstCard} .ops-progress`), /Running|%/, 'no duplicate Running label or invented completion');
  await captureSheet('dump-progress');
  assert.ok(calls(STATUS).length >= 2, "a running job is polled through successive snapshots");
  assert.equal(await page.$eval(`${view} .ops-actions button`, (e) => e.disabled), true, "no second operation while one runs");
  await page.locator(`${view} .ops-job button ::-p-text(Cancel)`).click();
  await settle(CANCEL, 1);
  assert.equal(calls(CANCEL)[0].body.id, "job-1");
  assert.deepEqual(calls(CANCEL)[0].body.connection, calls(START)[0].body.connection, "cancel keeps the starting connection");
  for (const call of calls(STATUS)) assert.deepEqual(call.body.connection, calls(START)[0].body.connection, "status keeps the starting connection");
  await page.waitForSelector(`${view} .ops-job[data-state=cancelled]`);
  assert.match(await text(`${view} .ops-job`), /Cancelled/);
  assert.match(await text(`${view} .ops-job .ops-warning`), /An incomplete dump may remain/);
  assert.equal(calls(REVEAL).length, 0, "cancelled dumps never open a folder");
  const chosenParent = dumpPlan.target.slice(0, dumpPlan.target.lastIndexOf('/'));
  assert.notEqual(chosenParent, tools.default_dump_parent);
  await field("Output folder", "");
  await page.waitForFunction(parent => document.querySelector('.ops-folder-input input')?.value.startsWith(parent + '/'), {}, chosenParent);
  assert.equal(await page.$eval('.ops-folder-input input', e => e.value.slice(0, e.value.lastIndexOf('/'))), chosenParent,
    "the earlier dump's chosen parent wins over the backend default in this window");
  const polls = calls(STATUS).length;
  await pause(2000);
  assert.equal(calls(STATUS).length, polls, "a finished job is not polled");

  // JB2: an older job returned only by saved-id ownership is not evidence
  // that this Start succeeded. It precedes the actual endpoint-matched job.
  const originalOwner = calls(START)[0].body.connection;
  savedEndpoints.set(originalOwner.profile_id, endpoint(originalOwner));
  held.set("job-prior-endpoint", job(running, "job-prior-endpoint"));
  owners.set("job-prior-endpoint", endpoint({ ...originalOwner, host: "prior-primary.test", port: 3308 }));
  // A lost Start reply: the endpoint-matched job is found, never started twice.
  held.set("job-2", job(running, "job-2"));
  owners.set("job-2", endpoint(originalOwner));
  next.start.push({ status: 502, body: { error: "The reply was lost." } });
  await preflight();
  await page.waitForSelector(sheet);
  await page.click(confirmButton);
  await settle(START, 2);
  await page.waitForSelector(`${view} .ops-job[data-job=job-2]`);
  assert.equal(await page.$(`${view} .ops-job[data-job=job-prior-endpoint]`), null,
    "JB2 recovery skips a saved-connection-only match from an earlier endpoint");
  assert.match(await text(`${view} .ops-note`), /The Start reply was lost, but the dump is in myflames' job list.*It was not started again\./);
  await pause(500);
  assert.equal(calls(START).length, 2, "Start is sent once");
  held.delete("job-prior-endpoint");
  owners.delete("job-prior-endpoint");
  // Completion is followed even after leaving Dump for another section.
  await section("Restore");
  held.set("job-2", job(done, "job-2", { elapsed_s: 91 }));
  await settle(REVEAL, 1, "completion opens the folder while another section is visible");
  await section("Dump");
  await page.waitForSelector(`${view} .ops-job[data-job=job-2][data-state=done]`);
  assert.match(await text(`${view} .ops-job[data-job=job-2]`), /Completed/);
  assert.equal(await text(`${view} #ops-dump-tables`), "All tables (3)", "reopening Dump after a completed dump starts from All tables");
  await settle(REVEAL, 1, 'a dump recovered after a lost Start reply auto-opens once');
  assert.deepEqual(calls(REVEAL)[0].body, { path: `${done.result.directory}/myflames-manifest.json` });
  const completedCard = `${view} .ops-job[data-job=job-2]`;
  assert.match(await text(`${completedCard} .ops-job-facts`), /Completed in 1:31/);
  await page.waitForFunction(s => document.querySelector(s)?.textContent.includes('Opened the dump folder'), {}, completedCard);
  const openLabel = await page.evaluate(() => /Mac|iPhone|iPad|iPod/.test(navigator.platform || navigator.userAgent)
    ? 'Open in Finder' : /Win/.test(navigator.platform || navigator.userAgent) ? 'Open in File Explorer' : 'Open folder');
  assert.equal(await text(`${completedCard} .ops-job-folder button .action-button-label > span`), openLabel);
  await section('Tools'); await section('Dump');
  await pause(1700);
  assert.equal(calls(REVEAL).length, 1, 'rerenders and section changes never auto-open twice');
  await page.click(`${completedCard} .ops-job-folder button`);
  await settle(REVEAL, 2, 'the Open folder button can reveal again');
  assert.deepEqual(calls(REVEAL)[1].body, calls(REVEAL)[0].body);
  await page.waitForFunction(s => document.querySelector(s)?.textContent.includes('Opened the dump folder') && !document.querySelector(`${s} .ops-job-folder button[aria-busy=true]`), {}, completedCard);
  assert.deepEqual(await texts(`${view} .ops-job[data-job=job-2] .ops-verification strong`), ["files", "source_sample_stability", "dump_rows"]);
  assert.ok(await page.$(`${view} .ops-job[data-job=job-2] details summary ::-p-text(Manifest)`));
  await page.waitForFunction((v, old) => {
    const path = document.querySelector(`${v} .ops-folder-input input`)?.value;
    return path?.startsWith('/Users/dba/maintenance/') && path !== old;
  }, {}, view, dumpPlan.target);

  // F2: opening Dump or Restore re-reads the database list, once per opening,
  // so a database created or dropped elsewhere shows up without Reload databases.
  const schemaReads = () => calls("/api/live/schemas").length;
  const schemaReadsBecome = async (n, message) => {
    for (let i = 0; i < 100 && schemaReads() < n; i++) await pause(25);
    assert.equal(schemaReads(), n, message);
  };
  const beforeTabs = schemaReads();
  await section("Tools");
  await section("Dump");
  await schemaReadsBecome(beforeTabs + 1, "opening Dump re-reads the database list once");
  await section("Restore");
  await schemaReadsBecome(beforeTabs + 2, "opening Restore re-reads the database list once");
  await pause(300);
  assert.equal(schemaReads(), beforeTabs + 2, "an open section reads once");

  // Restore: the typed target gates Start.
  await section("Restore");
  await field("Dump folder", dumpPlan.target);
  // Default database: the server's user databases, or a new name typed.
  await page.$eval(`${view} .ops-form details > summary`, (e) => { e.closest("details").open = true; });
  const databaseChoice = `${view} select[aria-label="Default database"]`;
  await page.waitForFunction((s) => document.querySelectorAll(`${s} option`).length > 2, {}, databaseChoice);
  assert.deepEqual(await page.$$eval(`${databaseChoice} option`, (os) => os.map((o) => o.textContent)),
    ["As in the dump", ...schemas.schemas.filter((s) => !s.system).map((s) => s.name), "New database…"]);
  await page.select(databaseChoice, await page.$eval(`${databaseChoice} option:last-child`, (o) => o.value));
  await field("New database name", "restored_copy");
  next.prepare.push({ status: 200, body: restorePlan });
  await preflight();
  await page.waitForSelector(sheet);
  assert.equal(await text(`${sheet} h2`), "Restore into 127.0.0.1:3306?");
  assert.equal(await page.$eval(confirmButton, (e) => e.disabled), true);
  await page.type(`${sheet} input[type=text]`, "127.0.0.1:330");
  assert.equal(await page.$eval(confirmButton, (e) => e.disabled), true, "the target must be typed exactly");
  await page.type(`${sheet} input[type=text]`, "6");
  assert.equal(await page.$eval(confirmButton, (e) => e.disabled), false);
  assert.equal(calls(PREPARE).at(-1).body.schema, "restored_copy", "a database the server does not have yet can be typed");
  next.start.push({ status: 200, body: { schema_version: "lifecycle-job-1.0", id: null, operation: "restore", state: "refused", progress: null, detail: null, events: [], error: "Read-only: myflames refuses every change on Archive.", result: { status: "refused", verification: [], audit_id: "a1" } } });
  await page.click(confirmButton);
  await settle(START, 3);
  assert.equal(calls(START)[2].body.typed_target, "127.0.0.1:3306");
  assert.equal('typed_acknowledgement' in calls(START)[2].body, false, 'ordinary restores send no acknowledgement');
  await closedSheet();
  await page.waitForSelector(`${view} .view-status [role=alert]`);
  assert.match(await text(`${view} .view-status [role=alert]`), /Read-only: myflames refuses every change/);

  // System-table restores need a separate explicit acknowledgement. Checking
  // it never replaces typing the target, and each new review starts unchecked.
  const systemPlan = { ...structuredClone(restorePlan), review_token: 'review-system-tables',
    required_acknowledgement: `REPLACE mysql SYSTEM TABLES ON ${restorePlan.target}` };
  const ack = `${sheet} .ops-system-ack input[type=checkbox]`;
  next.prepare.push({ status: 200, body: systemPlan });
  await preflight(); await page.waitForSelector(ack);
  assert.equal(await page.$eval(ack, e => e.checked), false);
  assert.equal(await page.$eval(confirmButton, e => e.disabled), true);
  await page.click(ack);
  assert.equal(await page.$eval(confirmButton, e => e.disabled), true, 'acknowledgement alone does not confirm the target');
  await page.type(`${sheet} input[type=text]`, 'wrong target');
  assert.equal(await page.$eval(confirmButton, e => e.disabled), true);
  await page.$eval(`${sheet} input[type=text]`, e => e.select());
  await page.type(`${sheet} input[type=text]`, systemPlan.target);
  assert.equal(await page.$eval(confirmButton, e => e.disabled), false);
  await page.keyboard.press('Escape'); await closedSheet();
  next.prepare.push({ status: 200, body: systemPlan });
  await preflight(); await page.waitForSelector(ack);
  assert.equal(await page.$eval(ack, e => e.checked), false, 'cancelled acknowledgement never carries into a new review');
  await page.type(`${sheet} input[type=text]`, systemPlan.target);
  assert.equal(await page.$eval(confirmButton, e => e.disabled), true, 'typed target alone cannot acknowledge mysql replacement');
  await page.click(ack);
  await captureSheet('restore-system-ack');
  const beforeAckStart = calls(START).length;
  next.start.push({ status: 200, body: { schema_version: 'lifecycle-job-1.0', id: null, operation: 'restore', state: 'refused', progress: null, detail: null, events: [], result: null, error: 'Synthetic acknowledgement fixture refusal.' } });
  await page.click(confirmButton); await closedSheet();
  await settle(START, beforeAckStart + 1);
  assert.equal(calls(START).at(-1).body.typed_acknowledgement, systemPlan.required_acknowledgement);
  assert.deepEqual(calls(START).at(-1).body.plan, systemPlan, 'the reviewed plan and token are unchanged');

  // F5: the Dump folder read (lifecycle-dump-info-1.0) shapes Default database
  // up front. The preflight stays the authority: Start is never blocked on it.
  const infoCalls = (directory) => calls(DUMPINFO).filter((c) => c.body.directory === directory);
  const databaseOptions = () => page.$$eval(`${databaseChoice} option`, (os) => os.map((o) => o.textContent));
  const databaseHint = () => page.$eval(databaseChoice, (e) => e.closest("label")?.querySelector(".hint")?.textContent || "");
  const folderHint = () => page.$eval(`${view} .ops-folder-input input`, (e) => e.closest(".ops-field")?.querySelector(".hint")?.textContent || "");
  await page.$eval(`${view} .ops-form details > summary`, (e) => { e.closest("details").open = true; });
  await page.waitForFunction((s) => document.querySelectorAll(`${s} option`).length > 2, {}, databaseChoice);
  assert.ok(infoCalls(dumpPlan.target).length >= 1, "the folder in the field was read");
  assert.ok((await databaseOptions()).includes("New database…"), "a remap-allowed dump keeps today's choices");
  // remap_allowed false: only As in the dump, the reason as the field's hint,
  // and a previous choice resets.
  dumpInfos.set("/dumps/own-databases", { status: 200, body: {
    schema_version: "lifecycle-dump-info-1.0", tool: { name: "mysqldump", version: "8.4.3" }, engine: "mysql",
    scope: { schemas: [], tables: [] }, structure_only: false, remap_allowed: false,
    remap_reason: "This dump creates its own databases (CREATE DATABASE and USE), so it restores into them; choose As in the dump.",
  } });
  await page.select(databaseChoice, "mftab");
  await field("Dump folder", "/dumps/own-databases");
  await page.waitForFunction((s) => { const os = document.querySelectorAll(`${s} option`); return os.length === 1 && os[0].textContent === "As in the dump"; }, {}, databaseChoice);
  assert.equal(await page.$eval(databaseChoice, (e) => e.value), "", "a previous choice resets to As in the dump");
  assert.equal(await databaseHint(), "This dump creates its own databases (CREATE DATABASE and USE), so it restores into them; choose As in the dump.");
  assert.equal(await text(`${view} .ops-note[role=status]`),
    "Default database is back to As in the dump: This dump creates its own databases (CREATE DATABASE and USE), so it restores into them; choose As in the dump.",
    "the reset of a chosen database is announced");
  assert.equal(infoCalls("/dumps/own-databases").length, 1, "one read once typing settled");
  assert.equal(await page.$eval(`${view} .ops-actions button.primary`, (e) => e.disabled), false, "Start is never blocked on the dump folder read");
  // A failed read keeps today's choices and its sentence is the folder's hint.
  dumpInfos.set("/dumps/broken", { status: 400, body: { error: "No completed myflames dump in /dumps/broken: myflames-manifest.json is missing." } });
  await field("Dump folder", "/dumps/broken");
  await page.waitForFunction((s) => {
    const input = document.querySelector(`${s} .ops-folder-input input`);
    return input?.closest(".ops-field")?.querySelector(".hint")?.textContent.includes("No completed myflames dump");
  }, {}, view);
  assert.ok((await databaseOptions()).includes("New database…"), "a failed read keeps today's choices");
  assert.equal(await folderHint(), "No completed myflames dump in /dumps/broken: myflames-manifest.json is missing.", "a failed read is the folder field's hint");
  // A folder change while a read is in flight: the latest request wins and the
  // late answer never applies.
  dumpInfos.set("/dumps/slow", { status: 200, delay: 700, body: {
    schema_version: "lifecycle-dump-info-1.0", tool: { name: "mysqlsh", version: "9.6.0" }, engine: "mysql",
    scope: { schemas: [], tables: [] }, structure_only: false, remap_allowed: false,
    remap_reason: "Shell schema remapping is offered only for single-schema table dumps.",
  } });
  dumpInfos.set("/dumps/final", dumpInfoDefault);
  await field("Dump folder", "/dumps/slow");
  for (let i = 0; i < 100 && !infoCalls("/dumps/slow").length; i++) await pause(25);
  assert.equal(infoCalls("/dumps/slow").length, 1, "the read for the typed folder started");
  await field("Dump folder", "/dumps/final");
  await page.waitForFunction((s) => { const os = [...document.querySelectorAll(`${s} option`)]; return os.length > 2 && os.at(-1).textContent === "New database…"; }, {}, databaseChoice);
  await pause(900);
  assert.ok((await databaseOptions()).includes("New database…"), "a late answer for a replaced folder never applies");
  assert.equal(infoCalls("/dumps/slow").length, 1, "a replaced folder is not read again");
  assert.equal(infoCalls("/dumps/final").length, 1, "the latest folder was read once");
  // The remap-denied layout, both themes and widths.
  await field("Dump folder", "/dumps/own-databases");
  await page.waitForFunction((s) => document.querySelectorAll(`${s} option`).length === 1, {}, databaseChoice);
  await captureSheet("restore-remap-denied");

  // Clone: the donor fields fill from a saved connection (never the one in
  // use, never a password), and stay editable.
  await section("Clone");
  const fillChoice = `${view} select[aria-label="Fill from saved connection"]`;
  assert.deepEqual(await page.$$eval(`${fillChoice} option`, (os) => os.map((o) => o.textContent)),
    ["Choose a connection", "Archive · archive.test:3307"]);
  await field("Donor password", "typed-before");
  await page.select(fillChoice, await page.$eval(`${fillChoice} option:last-child`, (o) => o.value));
  const donorValue = (label) => page.$eval(`${view} label.ops-field ::-p-text(${label})`, (span) => span.closest("label").querySelector("input, select").value);
  assert.deepEqual([await donorValue("Donor host"), await donorValue("Donor port"), await donorValue("Donor user"), await donorValue("Donor password"),
    await page.$eval(`${view} select[aria-label="TLS mode"]`, (e) => e.value)], ["archive.test", "3307", "dba", "", "REQUIRED"]);
  assert.match(await page.$eval(fillChoice, (e) => e.closest("label").textContent), /Filled from Archive \(TLS set to Required\); enter password\./);
  await field("Donor port", "3306");
  assert.equal(await page.$eval(fillChoice, (e) => e.value), "", "edited fields no longer claim the saved connection");
  // Clone: a preflight with failures explains each one and offers no Start.
  await field("Donor host", "donor.test");
  await field("Donor user", "clone");
  await field("Donor password", "donor-secret-1");
  next.prepare.push({ status: 200, body: cloneFailed });
  await preflight();
  await page.waitForSelector(`${view} [data-row-key^="check:"]`);
  assert.equal(await page.$(sheet), null, "no confirmation after failed checks");
  assert.match(await text(`${view} .ops-preflight-result`), /Start clone is blocked by 2 failed checks/);
  const asked2 = calls(PREPARE).at(-1).body;
  assert.deepEqual([asked2.operation, asked2.donor.host, asked2.donor.user, asked2.require_ssl, asked2.data_directory], ["clone", "donor.test", "clone", true, ""]);
  const first = await page.$$eval(`${view} [data-row-key^="check:"]`, (rows) => rows.slice(0, 2).map((r) => [...r.querySelectorAll("td")].slice(0, 2).map((td) => td.textContent)));
  assert.deepEqual(first, [["Failed", "Donor plugin"], ["Failed", "Valid donor"]]);
  const failedRow = await page.$$eval(`${view} [data-row-key^="check:"]`, (rows) => rows.find((r) => /Valid donor/.test(r.textContent)).dataset.rowKey);
  await h.select(`${view} [data-row-key="${failedRow}"]`);
  assert.match(await h.inspector(), /valid_donorFailed/);
  assert.match(await h.inspector(), /clone_valid_donor_list/);
  const savedClone = await h.savedSlow((s) => s.maintenance_section === "clone");
  assert.equal(JSON.stringify(savedClone).includes("donor-secret-1"), false, "the donor password is never saved");
  assert.equal(JSON.stringify(savedClone).includes("donor.test"), false, "no donor field is saved");

  // Clone confirmation displays the bound pair, not the form's current
  // labels, and Start must preserve every opaque plan field.
  const reviewedClone = { ...clonePlan, expect: {
    donor: { endpoint: "donor.test:3306", connection_key: "donor-key", type: "development", read_only: true },
    recipient: { endpoint: "primary.test:3306", connection_key: "recipient-key", type: "production", read_only: false },
    donor_address: "donor.internal:3306", require_ssl: true,
  } };
  next.prepare.push({ status: 200, body: reviewedClone });
  await preflight();
  await page.waitForSelector(sheet);
  assert.match(await text(sheet), /Donordonor.test:3306.*Donor typeDevelopment, read-only.*Recipientprimary.test:3306.*Recipient typeProduction/s);
  assert.match(await text(sheet), /Donor address used by recipientdonor.internal:3306/);
  assert.equal(await page.$eval(confirmButton, e => e.disabled), true);
  await page.type(`${sheet} input[type=text]`, reviewedClone.target);
  next.start.push({ job: job(done, "clone-done", { operation: "clone" }) });
  const cloneStarts = calls(START).length;
  await page.click(confirmButton);
  await settle(START, cloneStarts + 1);
  assert.deepEqual(calls(START).at(-1).body.plan, reviewedClone);
  assert.equal(calls(START).at(-1).body.donor.password, "donor-secret-1");
  await closedSheet();
  assert.equal(calls(REVEAL).length, 2, "a completed clone never opens the dump folder");

  // A running job and the tools report greyed after a connection switch; polling waits.
  await section("Dump");
  next.start.push({ job: job(running, "job-3") });
  await preflight();
  await page.waitForSelector(sheet);
  await page.click(confirmButton);
  await page.waitForSelector(`${view} .ops-job[data-job=job-3][data-state=running]`);
  await closedSheet();
  // Round 2: a banner Cancel reply can fail after the user has opened
  // Maintenance. Its failure must stay visible even on a different task.
  await h.view("health");
  const cancelBanner = '.server-content > .ops-loop[data-maintenance-job="job-3"]';
  await page.waitForSelector(cancelBanner, { visible: true });
  cancelFailures.set("job-3", { status: 502, body: { error: "Cancellation reply was lost after navigation." }, delay: 1800 });
  const bannerCancels = calls(CANCEL).length;
  await page.$eval(`${cancelBanner} button.action-button`, button => button.click());
  await settle(CANCEL, bannerCancels + 1, "the banner sent Cancel before opening Maintenance");
  await page.$$eval(`${cancelBanner} button`, buttons => buttons.find(b => b.textContent.trim() === "Open Maintenance").click());
  await page.waitForSelector(view, { visible: true });
  // The Start reply focused/scrolled its job card. Use the control directly
  // so a moving sticky header cannot intercept this navigation probe.
  const cancelTask = async label => {
    await page.$$eval(`${view} [aria-label="Maintenance task"] button`, (buttons, wanted) => {
      const button = buttons.find(b => b.textContent.trim() === wanted);
      if (!button || button.disabled) throw new Error(`Maintenance task ${wanted} is unavailable`);
      button.click();
    }, label);
    await page.waitForFunction((v, wanted) => document.querySelector(`${v} .segmented [aria-pressed=true]`)?.textContent === wanted, {}, view, label);
  };
  await cancelTask("Tools");
  await page.waitForFunction(v => [...document.querySelectorAll(`${v} [role=alert]`)]
    .some(e => e.getClientRects().length && /Outcome unknown.*Cancellation reply was lost after navigation/s.test(e.textContent)), {}, view);
  await cancelTask("Dump");
  assert.match(await text(`${view} .ops-job[data-job=job-3] [role=alert]`), /Outcome unknown.*Cancellation reply was lost after navigation/s,
    "the banner Cancel failure follows its job into Maintenance");
  await pause(1700);
  assert.match(await text(`${view} .ops-job[data-job=job-3] [role=alert]`), /Outcome unknown/,
    "successful status polling does not erase a banner Cancel failure");
  cancelFailures.delete("job-3");
  // R3b: retrying from Maintenance clears the shared banner failure for
  // this job, including the card kept mounted under another task.
  const retryCancels = calls(CANCEL).length;
  await page.locator(`${view} .ops-job[data-job=job-3] button ::-p-text(Cancel)`).click();
  await page.waitForSelector(`${view} .ops-job[data-job=job-3][data-state=cancelled]`);
  assert.equal(calls(CANCEL).length, retryCancels + 1, "Maintenance retries Cancel once");
  assert.equal(await page.$(`${view} .ops-job[data-job=job-3] [role=alert]`), null,
    "a successful Maintenance retry clears the job's shared Cancel error");
  await cancelTask("Tools");
  assert.equal(await page.$$eval(`${view} [role=alert]`, alerts => alerts.some(e =>
    e.getClientRects().length && /Cancellation reply was lost after navigation/.test(e.textContent))), false,
    "the cleared Cancel error stays cleared on other tasks");
  await h.view("health");
  assert.equal(await page.$(`${cancelBanner} .ops-loop-error`), null,
    "the banner has no stale Cancel failure after the retry succeeds");
  await h.view("maintenance");
  await cancelTask("Dump");

  // Keep the connection-switch and reload probes on their own running job.
  next.start.push({ job: job(running, "job-switch") });
  await preflight();
  await page.waitForSelector(sheet);
  await page.click(confirmButton);
  await page.waitForSelector(`${view} .ops-job[data-job=job-switch][data-state=running]`);
  await closedSheet();
  await connect("Archive");
  await page.waitForSelector(`${view} .ops-job[data-job=job-switch][data-other-connection]`);
  assert.match(await text(`${view} .ops-job[data-job=job-switch]`), /Switch back to that connection to manage this job\./);
  assert.equal(await page.$eval(`${view} .ops-job[data-job=job-switch] .ops-job-head button`, (e) => e.disabled), true);
  await page.waitForFunction(v => !document.querySelector(`${v}[data-other-connection]`), {}, view);
  assert.equal(state.seen.filter(r => r.connection.host === "archive.test").length, 1, "tool discovery follows the new connection automatically");
  const quiet = calls(STATUS).length;
  await pause(2000);
  assert.ok(calls(STATUS).length <= quiet + 1, "no polling for another connection's job");

  // Session restore: the section comes back, the running job is found again, nothing starts.
  const starts = calls(START).length;
  await h.savedSlow((s) => s.maintenance_section === "dump");
  await page.waitForFunction(() => document.querySelector(".session-status")?.dataset.state === "saved");
  await page.reload({ waitUntil: "networkidle0" });
  await h.server();
  await page.waitForSelector(view);
  assert.equal(await page.$eval(`${view} .segmented [aria-pressed=true]`, (e) => e.textContent), "Dump");
  // The page is on Archive now: its job list is empty.
  assert.equal(await page.$(`${view} .ops-job`), null);
  const revealsBeforeAdoption = calls(REVEAL).length;
  // Back on Primary the running job is found again and followed.
  const before = calls(STATUS).length;
  await connect("Primary");
  await page.waitForSelector(`${view} .ops-job[data-job=job-switch][data-state=running]`);
  await settle(STATUS, before + 1, "the found job is polled");
  await page.waitForSelector(`${view} .ops-job[data-job=job-2][data-state=done] .ops-job-folder button`);
  await pause(1700);
  assert.equal(calls(REVEAL).length, revealsBeforeAdoption, 'a completed dump adopted on mount never auto-reveals');
  await page.locator(`${view} .ops-job[data-job=job-switch] button ::-p-text(Cancel)`).click();
  await page.waitForSelector(`${view} .ops-job[data-job=job-switch][data-state=cancelled]`);
  assert.equal(calls(START).length, starts, "a restored workspace never starts a job");

  for (const call of [...calls(STATUS), ...calls(CANCEL)])
    assert.equal(endpoint(call.body.connection), owners.get(call.body.id), "status/cancel always use the owner endpoint");
  for (const call of [...calls(UPGRADE), ...calls(PREPARE)]) assert.equal("config_path" in call.body, false);

  // A completed Start reply opens its folder even when reveal fails. The
  // error stays in the card; only an explicit click retries the reveal.
  next.start.push({ job: job(done, 'immediate-dump', { elapsed_s: 2 }) });
  next.reveal.push({ status: 400, body: { error: 'Could not reveal the dump folder.' }, delay: 300 });
  await preflight(); await page.waitForSelector(sheet);
  await page.click(confirmButton); await closedSheet();
  const immediate = `${view} .ops-job[data-job=immediate-dump]`;
  await page.waitForFunction(() => document.activeElement?.dataset.job === 'immediate-dump');
  await settle(REVEAL, revealsBeforeAdoption + 1);
  await page.waitForFunction(s => document.querySelector(s)?.textContent.includes('Could not reveal the dump folder.'), {}, immediate);
  await section('Restore'); await section('Dump');
  assert.match(await text(immediate), /Could not reveal the dump folder\./, 'reveal feedback survives a section switch');
  assert.equal(calls(REVEAL).length, revealsBeforeAdoption + 1, 'failed automatic reveal is not retried by rendering');
  await page.click(`${immediate} .ops-job-folder button`);
  await settle(REVEAL, revealsBeforeAdoption + 2);
  await page.waitForFunction(s => document.querySelector(s)?.textContent.includes('Opened the dump folder'), {}, immediate);
  assert.deepEqual(calls(REVEAL).at(-1).body, { path: `${done.result.directory}/myflames-manifest.json` });

  next.start.push({ job: job(done, 'failed-dump', { state: 'failed', result: { ...done.result, status: 'verification_failed' } }) });
  await preflight(); await page.waitForSelector(sheet);
  await page.click(confirmButton); await closedSheet();
  await page.waitForFunction(() => document.activeElement?.dataset.job === 'failed-dump');
  assert.equal(await page.$(`${view} .ops-job[data-job=failed-dump] .ops-job-folder button`), null);
  assert.equal(calls(REVEAL).length, revealsBeforeAdoption + 2, 'failed dumps do not reveal, even when a directory is present');

  // The tool is chosen by preflight, not guessed from the user's preference.
  await section("Tools");
  await h.refresh(); await h.idle(view);
  await section("Dump");
  const prepareButton = `${view} .ops-actions button`;
  for (const [tool, key] of [["mysqlsh", "dump_shell"], ["mysqldump", "dump_mysqldump"], ["mariadb-dump", "dump_mariadb"]]) {
    const detected = structuredClone(tools);
    detected.offered.dump = [tool];
    state.queue.push({ status: 200, body: detected });
    await section("Tools");
    const detection = page.waitForResponse(r => new URL(r.url()).pathname === '/api/lifecycle/tools');
    await h.refresh(); await detection;
    await page.waitForFunction(() => !document.querySelector('.ops-view .spinner'));
    await section("Dump");
    await field("Output folder", `/tmp/gating-${tool}`);
    await h.setPrivileges({ [key]: privilegeAnswer("denied", "RELOAD") });
    await assertPrivilege(page, prepareButton, "denied", "RELOAD");
    const beforePrepare = calls(PREPARE).length;
    await preflight();
    assert.equal(calls(PREPARE).length, beforePrepare, 'detected tool grants are used before a plan exists');
    await h.setPrivileges({ [key]: privilegeAnswer("allowed") });
    await assertPrivilege(page, prepareButton, "allowed");
    const chosenTool = structuredClone(dumpPlan);
    chosenTool.tool.name = tool;
    next.prepare.push({ status: 200, body: chosenTool });
    await preflight(); await page.waitForSelector(sheet);
    await h.setPrivileges({ [key]: privilegeAnswer("denied", "RELOAD") });
    await assertPrivilege(page, confirmButton, "denied", "RELOAD");
    const before = calls(START).length;
    await page.click(confirmButton); await page.keyboard.press("Enter");
    assert.equal(calls(START).length, before);
    await page.keyboard.press("Escape"); await closedSheet();
    await assertPrivilege(page, prepareButton, "denied", "RELOAD");
    await h.setPrivileges({ [key]: privilegeAnswer("allowed") });
    await assertPrivilege(page, prepareButton, "allowed");
    next.prepare.push({ status: 200, body: chosenTool });
    await preflight(); await page.waitForSelector(sheet);
    await assertPrivilege(page, confirmButton, "allowed");
    await h.setPrivileges({});
    await assertPrivilege(page, confirmButton, "unknown");
    await page.keyboard.press("Escape"); await closedSheet();
  }
  await section("Restore"); await field("Dump folder", "/tmp/gating-restore");
  // A database chosen from the list is sent by name, as a typed one was.
  await page.$eval(`${view} .ops-form details > summary`, (e) => { e.closest("details").open = true; });
  await page.select(`${view} select[aria-label="Default database"]`, "mftab");
  await h.setPrivileges({ restore: privilegeAnswer("denied", "READ_ONLY ADMIN") });
  await assertPrivilege(page, prepareButton, "denied", "READ_ONLY ADMIN");
  await h.setPrivileges({ restore: privilegeAnswer("allowed") });
  await assertPrivilege(page, prepareButton, "allowed");
  next.prepare.push({ status: 200, body: restorePlan });
  await preflight(); await page.waitForSelector(sheet);
  assert.equal(calls(PREPARE).at(-1).body.schema, "mftab");
  await page.type(`${sheet} input[type=text]`, restorePlan.target);
  await assertPrivilege(page, confirmButton, "allowed");
  await h.setPrivileges({ restore: privilegeAnswer("denied", "READ_ONLY ADMIN") });
  await assertPrivilege(page, confirmButton, "denied", "READ_ONLY ADMIN");
  const beforeRestore = calls(START).length;
  await page.click(confirmButton);
  assert.equal(calls(START).length, beforeRestore);
  await h.setPrivileges({});
  await assertPrivilege(page, confirmButton, "unknown");
  await page.keyboard.press("Escape"); await closedSheet();

  await section("Clone");
  await field("Donor host", "donor.test"); await field("Donor user", "backup");
  await h.setPrivileges({ clone_recipient: privilegeAnswer("denied", "CLONE_ADMIN"), clone_donor: privilegeAnswer("allowed") });
  await assertPrivilege(page, prepareButton, "denied", "CLONE_ADMIN");
  await page.select(`${view} select[aria-label=Mode]`, "directory");
  await field("Data directory", "/tmp/clone-target");
  await assertPrivilege(page, prepareButton, "unknown");
  const donorDenied = structuredClone(cloneFailed);
  donorDenied.request.data_directory = "/tmp/clone-target";
  donorDenied.checks = [
    { check: "recipient_privilege", status: "passed", reason: "BACKUP_ADMIN required on the recipient account." },
    { check: "donor_privilege", status: "failed", reason: "BACKUP_ADMIN required on the donor account." },
  ];
  next.prepare.push({ status: 200, body: donorDenied });
  await preflight(); await page.waitForSelector(`${view} [data-row-key^="check:"]`);
  await assertPrivilege(page, prepareButton, "denied", "donor account");
  // Editing donor credentials invalidates its earlier answer. The active
  // provider's clone_donor entry must never decide for the remote account.
  await field("Donor password", "changed-secret");
  await h.setPrivileges({ clone_recipient: privilegeAnswer("denied", "CLONE_ADMIN"), clone_donor: privilegeAnswer("denied", "BACKUP_ADMIN") });
  await assertPrivilege(page, prepareButton, "unknown");
  const permittedClone = structuredClone(donorDenied);
  permittedClone.ready = true;
  permittedClone.checks.forEach(c => { c.status = "passed"; });
  next.prepare.push({ status: 200, body: permittedClone });
  await preflight(); await page.waitForSelector(sheet);
  await page.type(`${sheet} input[type=text]`, permittedClone.target);
  await assertPrivilege(page, confirmButton, "allowed");
  await page.keyboard.press("Escape"); await closedSheet();
  assert.equal(await page.$(`${view} [data-action=refresh]`), null, "Clone has no unrelated tool refresh");
  const unsupported = structuredClone(tools);
  unsupported.server.engine = "mariadb"; unsupported.offered.clone = false;
  state.queue.push({ status: 200, body: unsupported });
  await section("Tools");
  await h.refresh(); await h.idle(view);
  assert.equal(await page.$(`${view} .segmented [data-value=clone]`), null);
  assert.equal(await page.$(`${view} .ops-actions button.primary`), null, "unsupported clone has no write action");
  await section("Tools");
  await h.setPrivileges({});

  // M3: a MariaDB server with no MariaDB client tools. Dump and Restore name
  // the missing program and the engine note instead of offering dead choices,
  // and the gate opens the Client tools dialog.
  const noMariaTools = structuredClone(tools);
  noMariaTools.server = { ...noMariaTools.server, engine: "mariadb", version: "11.4.5", product: "MariaDB" };
  noMariaTools.offered = { ...noMariaTools.offered, dump: [], clone: false };
  noMariaTools.used = {
    client: { ...noMariaTools.used.client, reason: "other_engine" },
    dump: null, load: null, backup: null, shell: noMariaTools.used.shell,
    missing: [
      { role: "dump", program: "mariadb-dump", text: "No usable mariadb-dump was found." },
      { role: "load", program: "mariadb", text: "No usable mariadb was found." },
    ],
    notes: ["No MariaDB client tools were found; the MySQL client reads this server. Dumps and restores need MariaDB client tools."],
  };
  state.queue.push({ status: 200, body: noMariaTools });
  await section("Tools");
  await h.refresh(); await h.idle(view);
  assert.match(await text(usedBlock), /No usable mariadb-dump was found\./);
  await section("Dump");
  await page.waitForSelector(`${view} .gate`);
  const dumpGate = await text(`${view} .gate`);
  assert.match(dumpGate, /No usable mariadb-dump was found\./);
  assert.match(dumpGate, /Dumps and restores need MariaDB client tools\./);
  assert.match(dumpGate, /Choose client tools…/);
  // The Tool select offers only tools that can run: none here.
  assert.deepEqual(await page.$$eval(`${view} select[aria-label="Tool"] option`, (os) => os.map((o) => [o.textContent, o.disabled])),
    [["No dump tool for this server", true]], "no runnable tool is offered");
  assert.equal(await page.$eval(`${view} select[aria-label="Tool"]`, (e) => e.disabled), true);
  assert.equal(await page.$eval(`${view} .ops-actions button.primary`, (e) => e.disabled || e.getAttribute("aria-disabled") === "true"), true, "Start dump stays greyed");
  assert.doesNotMatch(await text(`${view} .ops-actions`), /No usable mariadb-dump|Checks first/, "missing-tool reason stays in the gate above without repeating beside Start");
  await captureSheet("dump-no-tool");
  const gateReadsBefore = toolsReads().length;
  await h.button("Choose client tools…", `${view} .gate `);
  await page.waitForSelector("dialog.client-tools-dialog[open]");
  for (let i = 0; i < 100 && toolsReads().length === gateReadsBefore; i++) await new Promise((r) => setTimeout(r, 25));
  assert.equal(toolsReads().at(-1).body.read_server, undefined, "Choose client tools… never sends read_server");
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector("dialog.client-tools-dialog"));
  assert.equal(await page.evaluate(() => document.activeElement?.textContent), "Choose client tools…", "closing the dialog returns focus to the gate button");
  await section("Restore");
  await page.waitForSelector(`${view} .gate`);
  assert.match(await text(`${view} .gate`), /No usable mariadb was found\./);
  assert.match(await text(`${view} .gate`), /Dumps and restores need MariaDB client tools\./);
  assert.doesNotMatch(await text(`${view} .ops-actions`), /No usable mariadb|Checks first/);
  await captureSheet("restore-no-tool");
  // Back to the MySQL tools for the closing screenshots.
  state.queue.push({ status: 200, body: tools });
  await section("Tools");
  await h.refresh(); await h.idle(view);

  // JB2: editing the saved owner does not move a running job to the new
  // server. The saved-owner request can still list, poll and cancel it.
  held.set("job-edited-owner", job(running, "job-edited-owner"));
  owners.set("job-edited-owner", endpoint(originalOwner));
  await connect("Archive");
  const primaryProfile = (await api("/api/profiles/list", {})).items.find(p => p.id === originalOwner.profile_id);
  assert.ok(primaryProfile, "the owning saved connection still exists");
  const savedEdit = await api("/api/profiles/save", {
    id: primaryProfile.id, value: { ...primaryProfile, host: "replacement.test", port: 3310 },
  });
  assert.equal(savedEdit.error, undefined, "the endpoint edit was saved");
  savedEndpoints.set(primaryProfile.id, endpoint({ ...primaryProfile, profile_id: primaryProfile.id, host: "replacement.test", port: 3310 }));
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await connect("Primary");
  await section("Dump");
  const editedOwnerCard = `${view} .ops-job[data-job=job-edited-owner]`;
  await page.waitForSelector(`${editedOwnerCard}[data-state=running]`);
  assert.match(await text(`${editedOwnerCard} .ops-job-head`), /started on primary\.test:3306/,
    "JB2 the adopted card identifies the immutable start endpoint");
  assert.doesNotMatch(await text(`${editedOwnerCard} .ops-job-head`), /replacement\.test/,
    "JB2 the job never takes the saved owner's replacement address as its target");
  for (let i = 0; i < 100 && !calls(STATUS).some(o => o.body.id === "job-edited-owner"); i++) await pause(25);
  const editedStatus = calls(STATUS).find(o => o.body.id === "job-edited-owner");
  assert.ok(editedStatus, "the adopted job is polled");
  assert.equal(editedStatus.body.connection.host, "replacement.test", "status uses the current saved owner");
  assert.equal(editedStatus.body.connection.port, 3310);
  await page.locator(`${editedOwnerCard} button ::-p-text(Cancel)`).click();
  await page.waitForSelector(`${editedOwnerCard}[data-state=cancelled]`);
  assert.equal(calls(CANCEL).at(-1).body.connection.host, "replacement.test", "Cancel uses the current saved owner");
  assert.match(await text(`${editedOwnerCard} .ops-job-head`), /started on primary\.test:3306/,
    "a cancellation reply preserves the original execution target");
  await section("Tools");

  await h.narrow("maintenance-390.png");
  await page.screenshot({ path: path.join(h.shots, "maintenance-1440.png") });
  assert.deepEqual(h.errors, []);
  console.log("maintenance: ok");
} finally {
  await h.close();
}
