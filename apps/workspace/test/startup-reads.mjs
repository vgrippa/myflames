// Nothing reads a server until its view is opened on screen. Startup (a reload
// with a restored connection, choosing a connection in a place) sends only the
// connected account's privileges read, which is not a view read: it enables or
// greys actions (accounts skill, "When to read it again"). It is sent only for
// a connection the user opened: the untouched default form of a first start
// (no saved connection, the default endpoint, no Use or Test connection in this
// window) is shown as in use but is never signed in to, so a fresh load sends
// no privileges read at all; Use on that form (a double click on its Home row)
// then sends exactly one.
// The opened connection is an endpoint, not a flag: a session that replaces
// the form without a choice of the user (a save conflict adopting another
// window's untouched default form) is never signed in to, in the privileges
// read or in Client tools. Test connection on the default form, a Query editor
// session opened by Reconnect and one opened by a Run each send exactly one read.
// A Run that opens a session on a connection already read adds none; a Test with
// a password typed in the form opens nothing; and a failed read is not retried by
// the window's focus (a new Use or a successful read ends the pause).
// Opening Replication or Server reads once; Replication opened for a new
// connection reads once for that connection instead of keeping the report
// of the previous one. Run after `npm run build`: node test/startup-reads.mjs
import assert from "node:assert/strict";
import { load, open, pause } from "./perf-harness.mjs";
import { EDITOR, setEditorText } from "./editor-helpers.mjs";
import { chooseConnection, connectionOption, openConnectionPicker, openRefreshMenu } from "./chrome-helpers.mjs";

const healthy = await load("replication-mysql-8.4-healthy.json");
const extra = {};
const h = await open("/api/live/replication", "startup-reads", extra, { fallback: { status: 200, body: healthy } });
const { page, state } = h;
// Skip loop status lists the loops this myflames holds and reads no database.
const viewReads = () => [...state.seen.map(() => "/api/live/replication"), ...state.other.map((o) => o.path)].filter((p) => p !== "/api/live/replication/skip-loop/status"
  // A connection chosen in the picker checks its readiness: not a view read.
  && p !== "/api/live/readiness");
const reset = () => { state.seen.length = 0; state.other.length = 0; state.privilegeReads.length = 0; };
const place = async (label) => {
  await page.locator(`.main-nav button ::-p-text(${label})`).click();
  await pause(900);
};
try {
  // A fresh load on the default (unsaved, nothing listening) connection: the
  // user did not choose it, so nothing signs in to it.
  await pause(1000);
  assert.deepEqual(viewReads(), [], "a fresh load reads no view");
  assert.equal(state.privilegeReads.length, 0, "a fresh load on the untouched default connection sends no privileges read");
  // Focus returns to the window: still no sign-in (the focus refresh is the same read).
  await page.evaluate(() => {
    const now = Date.now;
    Date.now = () => now() + 61_000;
    try { window.dispatchEvent(new Event("focus")); } finally { Date.now = now; }
  });
  await pause(300);
  assert.equal(state.privilegeReads.length, 0, "a focus refresh does not sign in to the untouched default connection either");
  // Use on the default form (a double click on its Home row) opens it: exactly one read.
  await page.waitForSelector("#connections-table tbody tr");
  await page.click("#connections-table tbody tr .cell-name", { count: 2 });
  for (let i = 0; i < 100 && state.privilegeReads.length === 0; i++) await pause(20);
  await pause(600);
  assert.equal(state.privilegeReads.length, 1, "Use on the default form sends exactly one privileges read");
  assert.equal(state.privilegeReads[0].connection.host, "127.0.0.1");
  await page.evaluate(async () => {
    const token = (await (await fetch("/api/auth/session", { method: "POST", headers: { "Content-Type": "application/json", "X-Myflames-Bootstrap": "1", "X-Myflames-Token": localStorage.getItem("myflames.session-proof") || "" }, body: "{}" })).json()).token;
    for (const [name, host, port] of [["Staging", "db.staging", 3307], ["Archive", "db.archive", 3308]])
      await fetch("/api/profiles/save", { method: "POST", headers: { "Content-Type": "application/json", "X-Myflames-Token": token }, body: JSON.stringify({ value: { name, host, port, user: "dev", database: "", ssl_mode: "PREFERRED", ssl_ca: "" } }) });
  });
  reset();
  await page.reload({ waitUntil: "networkidle0" });
  await pause(1000);
  assert.deepEqual(viewReads(), [], "a reload on Home reads no view");

  // Choosing a connection while Replication is on screen reads nothing by
  // itself: the report stays greyed ("refresh to load this server") until
  // Refresh, like the Server views. Refresh then reads once for the new connection.
  await place("Replication");
  assert.deepEqual(viewReads(), ["/api/live/replication"], "opening Replication reads once");
  reset();
  await chooseConnection(page, await connectionOption(page, "Staging"));
  await pause(1200);
  assert.deepEqual(viewReads(), [], "choosing a connection reads no view");
  assert.equal(state.privilegeReads.length, 1, "one privileges read for the new connection");
  await page.waitForSelector('.server-view[data-view="replication"][data-other-connection="true"]');
  await h.refresh();
  await page.waitForFunction(() => !document.querySelector('.server-view[data-view="replication"][data-other-connection]'));
  assert.deepEqual(viewReads(), ["/api/live/replication"], "Refresh reads once");
  assert.equal(state.seen.at(-1).connection.host, "db.staging");

  // Back on Home after a reload: the restored connection reads no view either.
  await place("Home");
  reset();
  await page.reload({ waitUntil: "networkidle0" });
  await pause(1000);
  assert.deepEqual(viewReads(), [], "a reload on Home with a restored connection reads no view");
  assert.equal(state.privilegeReads.length, 1, "one privileges read for the restored connection");

  // Opening Server reads its first view once; Home reads nothing.
  reset();
  await place("Server");
  assert.deepEqual(viewReads(), ["/api/live/health"], "opening Server reads its first view once");
  reset();
  await place("Home");
  await pause(300);
  assert.deepEqual(viewReads(), [], "leaving a place reads nothing");

  // Another connection chosen in Server: Replication, opened afterwards, reads
  // once for that connection and does not keep showing the Staging report
  // (the reload above emptied it, so first read it for Staging).
  await place("Replication");
  await place("Server");
  await place("Server");
  await chooseConnection(page, await connectionOption(page, "Archive"));
  await pause(1200);
  reset();
  await place("Replication");
  assert.deepEqual(viewReads(), ["/api/live/replication"], "opening Replication for a new connection reads once");
  assert.equal(state.seen.at(-1).connection.host, "db.archive");
  assert.equal(await page.$('.server-view[data-view="replication"][data-other-connection]'), null, "the report shown is this connection's");

  // Revisiting Replication for the same connection reads nothing, and
  // choosing another connection while it stays on screen greys the report.
  await place("Home");
  reset();
  await place("Replication");
  assert.deepEqual(viewReads(), [], "reopening Replication for the same connection reads nothing");
  await chooseConnection(page, await connectionOption(page, "Staging"));
  await pause(1000);
  assert.deepEqual(viewReads(), [], "choosing a connection while on screen reads nothing");
  await page.waitForSelector('.server-view[data-view="replication"][data-other-connection="true"]');

  // Refresh all (Server) reads Staging; choosing Archive and opening
  // Replication then reads once for Archive, although Archive was read here
  // before: the report on hand is Staging's.
  const replicationReads = () => state.seen.length;
  await place("Server");
  const beforeAll = replicationReads();
  await page.evaluate(() => window.scrollTo(0, 0));
  await openRefreshMenu(page);
  await page.click(".server-place [data-action=refresh-all]");
  await page.waitForFunction(() => !document.querySelector(".server-place .refresh-all-stop") && /refreshed/.test(document.querySelector(".server-place .refresh-all-status")?.textContent || ""));
  assert.equal(replicationReads(), beforeAll + 1, "Refresh all reads replication once");
  await chooseConnection(page, await connectionOption(page, "Archive"));
  await pause(500);
  const beforeOpen = replicationReads();
  await place("Replication");
  assert.equal(replicationReads(), beforeOpen + 1, "opening Replication reads once for Archive");
  assert.equal(state.seen.at(-1).connection.host, "db.archive");
  assert.equal(await page.$('.server-view[data-view="replication"][data-other-connection]'), null, "the report shown is Archive's");


  // Password drafts must never authenticate. Focus refresh is suppressed too;
  // committing with Enter and then blurring sends the full password only once.
  await openConnectionPicker(page);
  const password = '.window-toolbar .picker-password';
  reset();
  await page.type(password, "secret", { delay: 20 });
  await page.evaluate(() => {
    const now = Date.now;
    Date.now = () => now() + 61_000;
    try { window.dispatchEvent(new Event("focus")); } finally { Date.now = now; }
  });
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.equal(state.privilegeReads.length, 0, "typing never sends a partial password");
  await Promise.all([page.waitForResponse(r => new URL(r.url()).pathname === "/api/live/privileges"), page.keyboard.press("Enter")]);
  await page.keyboard.press("Tab");
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.deepEqual(state.privilegeReads.map(r => r.connection.password), ["secret"], "Enter plus blur commits once with all six characters");
  await page.keyboard.press("Escape");

  // Parameters and Instruments share the same on-open rule as other views:
  // no automatic request on an on-screen connection switch, explicit Refresh.
  for (const [kind, fixture] of [["config", "parameters-mysql.json"], ["instruments", "instruments-mysql-8.4.json"]]) {
    const report = await load(fixture);
    let reads = 0;
    extra[`/api/live/${kind}`] = () => { reads++; return { status: 200, body: report }; };
    await h.view(kind);
    const selector = `.server-view[data-view=${kind}]`;
    await page.waitForFunction(s => !!document.querySelector(`${s} .summary-line`), {}, selector);
    await h.idle(selector);
    assert.equal(reads, 1, `${kind} reads on open`);
    const next = kind === "config" ? "Staging" : "Archive";
    await chooseConnection(page, await connectionOption(page, next));
    await page.waitForSelector(`${selector}[data-other-connection=true]`);
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    assert.equal(reads, 1, `${kind} keeps the old report until Refresh`);
    await page.click(`${selector} [data-action=refresh]`);
    await page.waitForFunction(s => !document.querySelector(`${s}[data-other-connection]`), {}, selector);
    assert.equal(reads, 2, `${kind} Refresh reads the chosen connection`);
  }

  // Hold fetch before it reaches the network. A connection switch must abort
  // each view's actual API signal, not only ignore an eventual stale response.
  for (const [kind, fixture] of [["waits", "waits-mysql-8.4.json"], ["innodb", "innodb-mysql-8.4.json"],
    ["locks", "locks-mysql-8.4.json"], ["sessions", "sessions-mysql-8.4-active.json"]]) {
    extra[`/api/live/${kind}`] = { status: 200, body: await load(fixture) };
    await h.view(kind);
    const selector = `.server-view[data-view=${kind}]`;
    await page.waitForFunction(s => !!document.querySelector(`${s} .summary-line`), {}, selector);
    await h.idle(selector);
    await page.evaluate(route => {
      const original = window.fetch;
      window.__readAbort = { started: false, aborted: false };
      window.__restoreReadFetch = () => { window.fetch = original; };
      window.fetch = (url, options) => {
        if (new URL(String(url), location.href).pathname !== route) return original(url, options);
        window.__readAbort.started = true;
        return new Promise((resolve, reject) => {
          options?.signal?.addEventListener("abort", () => {
            window.__readAbort.aborted = true;
            reject(new DOMException("Aborted", "AbortError"));
          }, { once: true });
        });
      };
    }, `/api/live/${kind}`);
    await page.click(`${selector} [data-action=refresh]`);
    await page.waitForFunction(() => window.__readAbort.started);
    const next = ["waits", "locks"].includes(kind) ? "Staging" : "Archive";
    await chooseConnection(page, await connectionOption(page, next));
    await page.waitForFunction(() => window.__readAbort.aborted);
    await page.evaluate(() => { window.__restoreReadFetch(); delete window.__restoreReadFetch; delete window.__readAbort; });
  }

  assert.deepEqual(h.errors, []);
} finally {
  await h.close();
}

// ---- The opened connection is an endpoint --------------------------------------------

const authed = (page, route, body) => page.evaluate(async ([route, body]) => {
  const token = (await (await fetch("/api/auth/session", { method: "POST", headers: { "Content-Type": "application/json", "X-Myflames-Bootstrap": "1", "X-Myflames-Token": localStorage.getItem("myflames.session-proof") || "" }, body: "{}" })).json()).token;
  const r = await fetch(route, { method: "POST", headers: { "Content-Type": "application/json", "X-Myflames-Token": token }, body: JSON.stringify(body) });
  return { status: r.status, body: await r.json() };
}, [route, body]);
const waitFor = async (check, message, ms = 8000) => {
  for (let end = Date.now() + ms; Date.now() < end;) {
    if (await check()) return;
    await pause(25);
  }
  assert.fail(message);
};
const DEFAULT_FORM = { name: "Local MySQL", host: "127.0.0.1", port: 3306, user: "", database: "", ssl_mode: "PREFERRED", ssl_ca: "", read_only: false };
// Client tools, as much as the dialog needs to render: no tools found, no managed Shell.
const noTools = {
  "/api/client/tools": { status: 200, body: { schema_version: "client-tools-1.0", installations: [], shells: [], skipped: [],
    choice: { mysql: { path: null, installation: null, error: null }, mariadb: { path: null, installation: null, error: null } } } },
  "/api/client/shell/status": { status: 200, body: { schema_version: "managed-shell-status-1.0", supported: false,
    unsupported_reason: "Not offered in this test.", platform: "test", pinned: null, installed: null, job: null } },
};
const toolsRequests = (state) => state.other.filter((r) => r.path === "/api/client/tools").map((r) => r.body);
const openClientTools = async (page) => {
  await page.click(".settings-button");
  await page.waitForSelector(".settings-page .source-item");
  await page.locator(".settings-page .source-item ::-p-text(Client tools)").click();
  await page.locator(".settings-panel button ::-p-text(Client tools…)").click();
  await page.waitForSelector("dialog.client-tools-dialog[open]");
};

// A save conflict adopts another window's session. The connection it brings is
// not one this window's user chose: when it is the untouched default form, nothing
// signs in to it, even though this window opened another connection earlier.
{
  const c = await open("/api/unused", "startup-reads-conflict", noTools);
  const { page, state } = c;
  try {
    await pause(800);
    await authed(page, "/api/profiles/save", { value: { name: "Staging", host: "db.staging", port: 3307, user: "dev", database: "", ssl_mode: "PREFERRED", ssl_ca: "" } });
    await page.reload({ waitUntil: "networkidle0" });
    await pause(800);
    assert.equal(state.privilegeReads.length, 0, "a fresh load sends no privileges read");
    // This window chooses Staging (an explicit choice), from the Server place's picker.
    await page.locator(".main-nav button[data-place=server]").click();
    await pause(900);
    await chooseConnection(page, await connectionOption(page, "Staging"));
    await waitFor(() => state.privilegeReads.some((r) => r.connection?.host === "db.staging"), "the chosen connection is read");
    // Let this window save its state, then read it back.
    await page.locator(".main-nav button[data-place=home]").click();
    await pause(2500);
    const loaded = await authed(page, "/api/session/load", {});
    const saved = loaded.body.state;
    assert.equal(saved.query_lab.connection.host, "db.staging", "this window saved its choice");
    // Another client (another window of the same store) saves the untouched default form
    // at the current revision.
    saved.query_lab.profile_id = "";
    saved.query_lab.connection = DEFAULT_FORM;
    const other = await authed(page, "/api/session/save", { revision: loaded.body.revision, client_id: "another-window", seq: 1, state: saved });
    assert.equal(other.status, 200, JSON.stringify(other.body));
    state.privilegeReads.length = 0;
    state.other.length = 0;
    // This window changes something: its save conflicts and it adopts the other session.
    await page.locator(".main-nav button[data-place=server]").click();
    await waitFor(() => page.evaluate(() => [...document.querySelectorAll(".connection-row.is-active")].some((row) => /Local MySQL.*In use/.test(row.textContent || ""))),
      "the conflict adopted the other window's default form");
    await pause(3000);
    assert.deepEqual(state.privilegeReads.filter((r) => r.connection?.host === "127.0.0.1"), [],
      "a session adopted on a save conflict is not signed in to");
    // Focus returns: still nothing.
    await page.evaluate(() => {
      const now = Date.now;
      Date.now = () => now() + 61_000;
      try { window.dispatchEvent(new Event("focus")); } finally { Date.now = now; }
    });
    await pause(400);
    assert.deepEqual(state.privilegeReads.filter((r) => r.connection?.host === "127.0.0.1"), [], "nor on a focus refresh");
    // Client tools names no connection in use either.
    await openClientTools(page);
    await waitFor(() => toolsRequests(state).length > 0, "the dialog reads the client tools");
    assert.equal(toolsRequests(state).at(-1).connection, undefined, "Client tools sends no connection after a conflict adoption");
    assert.equal(await page.$("dialog.client-tools-dialog [data-server-read]"), null, "no not-read line or button");
    assert.deepEqual(c.errors, []);
  } finally {
    await c.close();
  }
}

// Test connection on the untouched default form is the user opening it: exactly one read.
{
  const c = await open("/api/unused", "startup-reads-test", {});
  const { page, state } = c;
  try {
    await pause(800);
    assert.equal(state.privilegeReads.length, 0, "a fresh load sends no privileges read");
    await page.waitForSelector("#connections-table tbody tr");
    await page.click('button[aria-label="Actions for Local MySQL"]');
    await page.click('button[aria-label="Save Local MySQL"]');
    await page.locator("button ::-p-text(Test connection)").click();
    await waitFor(() => state.privilegeReads.length > 0, "Test connection opens the default form");
    await pause(800);
    assert.equal(state.privilegeReads.length, 1, "Test connection on the default form sends exactly one privileges read");
    assert.equal(state.privilegeReads[0].connection.host, "127.0.0.1");
  } finally {
    await c.close();
  }
}

// A Test with a password typed in the form is not the user opening the connection in use:
// the privileges read signs in with the connection in use, which does not have that
// password, so nothing is read (a Test without one is the case above).
{
  const c = await open("/api/unused", "startup-reads-test-password", {});
  const { page, state } = c;
  try {
    await pause(800);
    await page.waitForSelector("#connections-table tbody tr");
    await page.click('button[aria-label="Actions for Local MySQL"]');
    await page.click('button[aria-label="Save Local MySQL"]');
    await page.waitForSelector(".password-field input[type=password]");
    await page.type(".password-field input[type=password]", "typed-secret");
    await page.locator("button ::-p-text(Test connection)").click();
    await waitFor(() => state.other.some((o) => o.path === "/api/connection/test"), "the Test reached the server");
    assert.ok(state.other.find((o) => o.path === "/api/connection/test").body.connection?.password, "the Test itself sends the typed password");
    await pause(1000);
    assert.equal(state.privilegeReads.length, 0, "a Test with a typed password opens nothing: no privileges read");
    // Nor does the window's focus returning.
    await page.evaluate(() => {
      const now = Date.now;
      Date.now = () => now() + 61_000;
      try { window.dispatchEvent(new Event("focus")); } finally { Date.now = now; }
    });
    await pause(400);
    assert.equal(state.privilegeReads.length, 0, "nor does a focus refresh");
  } finally {
    await c.close();
  }
}

// A failed privileges read is not retried by the window's focus: every retry is one more
// failed login. A new Use (another connection), and a successful read, end the pause.
{
  const c = await open("/api/unused", "startup-reads-failed", noTools);
  const { page, state } = c;
  const focus = async () => {
    await page.evaluate(() => {
      const now = Date.now;
      Date.now = () => now() + 61_000;
      try { window.dispatchEvent(new Event("focus")); } finally { Date.now = now; }
    });
    await pause(500);
  };
  try {
    await pause(800);
    await authed(page, "/api/profiles/save", { value: { name: "Staging", host: "db.staging", port: 3307, user: "dev", database: "", ssl_mode: "PREFERRED", ssl_ca: "" } });
    await page.reload({ waitUntil: "networkidle0" });
    await pause(800);
    state.privilegesFail = "ERROR 1045 (28000): Access denied for user 'dba'@'localhost' (using password: NO)";
    await page.waitForSelector("#connections-table tbody tr");
    await page.click('#connections-table tbody tr[data-row-key="active"] .cell-name', { count: 2 });
    await waitFor(() => state.privilegeReads.length > 0, "Use reads the account");
    await pause(600);
    assert.equal(state.privilegeReads.length, 1, "Use sends one read, and it fails");
    await focus();
    await focus();
    assert.equal(state.privilegeReads.length, 1, "two focus events after a failed read send nothing");
    // Even once the server would answer: only a new read clears the failure.
    state.privilegesFail = "";
    await focus();
    assert.equal(state.privilegeReads.length, 1, "a focus event does not retry a failed read");
    // A new Use reads again.
    await page.locator(".main-nav button[data-place=server]").click();
    await pause(900);
    await chooseConnection(page, await connectionOption(page, "Staging"));
    await waitFor(() => state.privilegeReads.length > 1, "a new Use reads again");
    await pause(600);
    assert.equal(state.privilegeReads.length, 2, "a new Use sends one read");
    assert.equal(state.privilegeReads[1].connection.host, "db.staging");
    // That read succeeded: the window's focus refreshes it as usual.
    await focus();
    assert.equal(state.privilegeReads.length, 3, "after a successful read the focus refresh is back");
    assert.deepEqual(c.errors, []);
  } finally {
    await c.close();
  }
}

// A Query editor session opened on the default form is the user opening it: exactly
// one read, whether the session was opened by a Run (the first Run opens it) or by
// Reconnect (editor/open). Another endpoint's session never opens the default form.
{
  const session = (tab, over = {}) => ({
    schema_version: "editor-session-1.0", tab_id: tab, state: "idle",
    connection: { profile_id: null, name: "Local MySQL", host: "127.0.0.1", port: 3306, user: "", type: "production", read_only: false },
    engine: "mysql", server_version: "8.4.3", connection_id: 42, autocommit: true, in_transaction: false,
    transaction_source: "performance_schema", transaction_note: null, transaction_meter: null,
    sql_mode: "", backslash_escapes: true, safe_updates: true, safe_updates_default: true, read_only_transactions: false,
    started_at: "2026-11-09T12:00:00Z", idle_seconds: 0, idle_timeout_seconds: 1800, ended: false, ended_reason: null,
    message: null, notes: [], run: null, ...over,
  });
  const ok = (body) => ({ status: 200, body });
  const runOf = (sql) => ({
    schema_version: "editor-run-1.0", id: "run-1", kind: "run", state: "complete", scope: "selection",
    started_at: "2026-10-15T12:00:00+00:00", finished_at: "2026-10-15T12:00:00+00:00", duration_ms: 9, limit: 1000,
    statements: [{ index: 0, text: sql, start: 0, end: sql.length, verb: "select", kind: "read", category: "read", status: "ok", duration_ms: 3 }],
    results: [{ type: "rows", statement: 0, columns: [{ name: "1", hex: false, type: null }], columns_known: true, rows: [["1"]], row_count: 1,
      truncated: false, limit: 1000, stopped: null, label: null, server_rows: 1, warnings: 0, duration_ms: 3 }],
    error: null, stopped: null, message: null,
    counts: { statements: 1, run: 1, rows: 1, affected_rows: 0, warnings: 0, errors: 0 }, audit_id: null, history_id: null,
  });
  const editorMocks = (probe) => ({
    "/api/editor/status": (body) => ok(body.run_id ? { status: "idle", session: session(body.tab_id), run: null } : probe(body)),
    "/api/editor/preview": ok({ status: "ready", statements: [], aggregate: { state: "unknown", missing: [], reason: "", warning: "" }, policy: { action: "allow", text: "" } }),
    "/api/editor/history": ok({ items: [] }),
    "/api/editor/saved/list": ok({ items: [] }),
    "/api/live/schemas": ok({ schema_version: "schemas-1.0", engine: "mysql", server_version: "8.4.3", taken_at: "x", uptime_s: 1,
      performance_schema: true, schemas: [{ name: "shop", tables: 1, system: false }], user_tables: 1, all_limit: 2000, all_note: "", system: ["mysql"] }),
  });
  const mac = (page) => page.evaluate(() => /Mac|iPhone|iPad|iPod/.test(navigator.platform || navigator.userAgent));

  // The first Run opens the session.
  {
    const runs = [];
    const c = await open("/api/unused", "startup-reads-run", {
      ...editorMocks(() => ({ status: "none", session: null, run: null })),
      "/api/editor/run": (body) => { runs.push(body); return ok({ status: "complete", session: session(body.tab_id), run: runOf(body.sql || "SELECT 1") }); },
    });
    const { page, state } = c;
    try {
      await pause(800);
      assert.equal(state.privilegeReads.length, 0, "a fresh load sends no privileges read");
      await page.locator(".main-nav button ::-p-text(Query editor)").click();
      await page.waitForSelector(EDITOR);
      await pause(600);
      assert.equal(state.privilegeReads.length, 0, "opening the editor on the untouched default form signs in to nothing");
      await setEditorText(page, "SELECT 1");
      const modifier = (await mac(page)) ? "Meta" : "Control";
      await page.keyboard.down(modifier);
      await page.keyboard.press("Enter");
      await page.keyboard.up(modifier);
      await waitFor(() => runs.length === 1, "the Run reached the server");
      await waitFor(() => state.privilegeReads.length > 0, "a session opened by a Run is the user opening the connection");
      await pause(800);
      assert.equal(state.privilegeReads.length, 1, "a session opened by a Run sends exactly one privileges read");
      assert.equal(state.privilegeReads[0].connection.host, "127.0.0.1");
      assert.deepEqual(c.errors, []);
    } finally {
      await c.close();
    }
  }

  // A saved connection: Use read the account once. The first Run of each new tab opens a
  // session on it, and that is not a reconnect: no further read, however many tabs open.
  {
    let nextId = 50;
    let staging = null;
    const runs = [];
    const c = await open("/api/unused", "startup-reads-run-saved", {
      ...editorMocks(() => ({ status: "none", session: null, run: null })),
      "/api/editor/run": (body) => { runs.push(body); return ok({ status: "complete", session: session(body.tab_id, { connection: staging, connection_id: nextId++ }), run: runOf(body.sql || "SELECT 1") }); },
    });
    const { page, state } = c;
    try {
      await pause(800);
      const saved = await authed(page, "/api/profiles/save", { value: { name: "Staging", host: "db.staging", port: 3307, user: "dev", database: "", ssl_mode: "PREFERRED", ssl_ca: "" } });
      staging = { profile_id: saved.body.id, name: "Staging", host: "db.staging", port: 3307, user: "dev", type: "production", read_only: false };
      await page.reload({ waitUntil: "networkidle0" });
      await pause(800);
      await page.locator(".main-nav button ::-p-text(Query editor)").click();
      await page.waitForSelector(EDITOR);
      await chooseConnection(page, await connectionOption(page, "Staging"));
      await waitFor(() => state.privilegeReads.length > 0, "Use reads the account");
      await pause(800);
      assert.equal(state.privilegeReads.length, 1, "Use on a saved connection sends one read");
      const modifier = (await mac(page)) ? "Meta" : "Control";
      const runHere = async (count) => {
        await setEditorText(page, "SELECT 1");
        await page.keyboard.down(modifier);
        await page.keyboard.press("Enter");
        await page.keyboard.up(modifier);
        await waitFor(() => runs.length === count, `Run ${count} reached the server`);
        await pause(1200);
      };
      await runHere(1);
      assert.equal(state.privilegeReads.length, 1, "the first Run of a tab (a new session) reads nothing more");
      await page.click('button[aria-label="New query tab"]');
      await pause(600);
      await runHere(2);
      assert.equal(state.privilegeReads.length, 1, "nor does the first Run of a second tab");
      assert.deepEqual(state.privilegeReads.map((r) => r.connection.host), ["db.staging"]);
      assert.deepEqual(c.errors, []);
    } finally {
      await c.close();
    }
  }

  // Reconnect (editor/open) after a session that ended.
  {
    const opens = [];
    const c = await open("/api/unused", "startup-reads-reconnect", {
      ...editorMocks((body) => ({ status: "idle", session: session(body.tab_id, { ended: true, ended_reason: "connection_lost", state: "ended",
        message: "Session ended. Session settings were lost and any open transaction was rolled back." }), run: null })),
      "/api/editor/open": (body) => { opens.push(body); return ok({ status: "idle", session: session(body.tab_id, { connection_id: 43 }) }); },
    });
    const { page, state } = c;
    try {
      await pause(800);
      await page.locator(".main-nav button ::-p-text(Query editor)").click();
      await page.waitForSelector('[data-banner="ended"]');
      await pause(600);
      assert.equal(state.privilegeReads.length, 0, "a session that ended before is not the user opening the connection");
      await page.locator('[data-banner="ended"] button ::-p-text(Reconnect)').click();
      await waitFor(() => opens.length === 1, "Reconnect reached the server");
      await waitFor(() => state.privilegeReads.length > 0, "a session opened by Reconnect is the user opening the connection");
      await pause(800);
      assert.equal(state.privilegeReads.length, 1, "a session opened by Reconnect sends exactly one privileges read");
      assert.equal(state.privilegeReads[0].connection.host, "127.0.0.1");
      assert.deepEqual(c.errors, []);
    } finally {
      await c.close();
    }
  }
}
console.log("startup-reads: ok");
