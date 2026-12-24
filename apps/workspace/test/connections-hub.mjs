// Connections area wiring (ConnectionsHub.tsx, ConnectionsView.tsx, ConnectionsGrid.tsx,
// ConnectionsStack.tsx): Grid is the default view, a stored "map" opens Grid, and
// the view choice is remembered; Grid and List offer "All connections" while Stack
// shows one topology at a time and never offers "All connections"; the last scope
// per view is remembered; one search narrows every area and Clear search restores
// it; linked SSH hosts fold behind a toggle in Grid, show while searched, and
// unfold when selected from the inspector; cluster suggestions appear above Grid
// and Stack; Cluster actions buttons appear only for cluster kinds and open the
// Topology place on its Cluster actions tab; List shows one area at a time;
// a click only selects, double click uses, right click shows the item menu
// (Escape, Shift+F10, Show details opens the inspector); deleting an SSH connection confirms first;
// a failed server-connection read says so with Retry; the topology editor lists
// database and SSH connections apart and sends ssh_ids.
// Saved metadata only: no database or SSH session is opened until an explicit action.
// Run after npm run build: node test/connections-hub.mjs
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import path from "node:path";
import os from "node:os";
import { layoutMatrix } from "./chrome-helpers.mjs";
import { showHomeList } from "./connection-helpers.mjs";
import { open, pause } from "./perf-harness.mjs";

const RMUICN_SHOTS_DIR = path.join(os.tmpdir(), "myflames-connections-hub-shots");

const clickAddMenu = async (page, label) => {
  await page.locator(".connections-add button").click();
  await page.waitForSelector('.popover[role="menu"][aria-label="Add"]', { visible: true });
  await page.locator(`.popover[role="menu"][aria-label="Add"] button[role="menuitem"] ::-p-text(${label})`).click();
};

// A click only selects; right click > Show details opens the side panel (the inspector).
const MENU = '.context-menu.has-facts[role="menu"]';
const showDetails = async (page, sel) => {
  await page.locator(sel).click({ button: "right" });
  await page.waitForSelector(MENU, { visible: true });
  await page.locator(`${MENU} [role="menuitem"] ::-p-text(Show details)`).click();
  await page.waitForFunction((m) => !document.querySelector(m), {}, MENU);
  await page.waitForSelector(".connections-inspector");
};

const selectServerFromGrid = async (page, dbId, expectedName) => {
  await showDetails(page, `.connections .cgrid [data-ckey='database:${dbId}']`);
  await page.waitForFunction((n) => {
    const el = document.querySelector(".connections-inspector");
    return el?.getAttribute("data-kind") === "database" && (el.querySelector(".conn-inspector-name")?.textContent || "").includes(n);
  }, {}, expectedName);
  await page.locator(".connections-inspector .conn-inspector-rel-button").click();
  await page.waitForFunction((n) => {
    const el = document.querySelector(".connections-inspector");
    return el?.getAttribute("data-kind") === "server" && (el.textContent || "").includes(n);
  }, {}, expectedName);
};

const seed = `from myflames.workspace_store import WorkspaceStore
import json,sys
s=WorkspaceStore(sys.argv[1]); out=[]
for i,(g,t) in enumerate([("Prod","production"),("Prod","development"),("","production"),("Lab","development")],1):
 p=s.save('profile', dict(name='Conn %d'%i,host='db%d.example'%i,port=3306,user='dba',database='shop',ssl_mode='REQUIRED',type=t,read_only=False,group=g))
 out.append(p['id'])
print(json.dumps(out))`;
const ssh = [
  { id: "ssh-1", name: "Bastion", host: "bastion.example", port: 22, user: "ops", auth: "agent", key_path: "", has_secret: false, remote_dir: "", local_dir: "", updated: "2026-12-01T00:00:00Z", group: "Prod" },
  { id: "ssh-3", name: "Lab host", host: "lab.example", port: null, user: "", auth: "agent", key_path: "", has_secret: false, remote_dir: "", local_dir: "", updated: "2026-12-01T00:00:00Z", group: "Lab" },
  { id: "ssh-2", name: "Spare", host: "spare.example", port: null, user: "", auth: "agent", key_path: "", has_secret: false, remote_dir: "", local_dir: "", updated: "2026-12-01T00:00:00Z", group: "" },
];
const calls = { delete: [], groupSave: [], links: 0 };
let profileIds = [];
let linksFail = false;
let sshListHold = null;
let profileSaveHold = null;
const extra = {
  "/api/ssh/connections/list": (_body, req) => {
    if (sshListHold) { sshListHold(req); sshListHold = null; return null; }
    return { status: 200, body: { connections: ssh, known_hosts_file: "" } };
  },
  "/api/profiles/save": (_body, req) => {
    if (profileSaveHold) { profileSaveHold(req); profileSaveHold = null; return null; }
    req.continue();
    return null;
  },
  "/api/ssh/connections/save": (body) => {
    const c = { ...body.connection, id: "ssh-new", has_secret: false, updated: "2026-12-08T00:00:00Z", group: "" };
    ssh.push(c); return { status: 200, body: { connection: c } };
  },
  "/api/ssh/connections/delete": (body) => { calls.delete.push(body); return { status: 200, body: { deleted: true } }; },
  "/api/remote/access/list": () => { calls.links++; return linksFail ? { status: 500, body: { error: "Synthetic read failure" } } : { status: 200, body: { links: profileIds[0] ? [{ profile_id: profileIds[0], ssh_connection_id: "ssh-1", unit: "mysqld", state: "linked" }] : [] } }; },
  "/api/profiles/groups/save": (body) => { calls.groupSave.push(body); return { status: 200, body: { group: body.name, name: body.name, profile_ids: body.profile_ids, updated: [], groups: [], profiles: [] } }; },
};
const h = await open("/api/unused-connections-hub", "connections-hub", extra, { seed, connectionsView: null });
const { page, state } = h;
try {
  profileIds = h.seeded;
  await page.reload({ waitUntil: "networkidle0" });
  const gridCards = () => page.$$eval(".connections .cgrid [data-ckey]", (els) => els.map((e) => e.getAttribute("data-ckey")));
  const gridKinds = async (kind) => (await gridCards()).filter((c) => c.startsWith(kind + ":")).map((c) => c.slice(kind.length + 1));
  const pick = async (label) => {
    const value = await page.$$eval(".connections-filter select option", (os, l) => os.find((o) => o.textContent.startsWith(l + " ("))?.value, label);
    assert.ok(value, `scope option ${label}`);
    await page.select(".connections-filter select", value);
  };
  const options = () => page.$$eval(".connections-filter select option", (os) => os.map((o) => o.textContent.split(" (")[0]));

  // 1. Grid by default, nothing stored yet; every topology group plus "Not in a topology" shows; stored "map" opens Grid.
  await page.waitForSelector(".connections .cgrid [data-ckey]");
  assert.equal(await page.evaluate(() => localStorage.getItem("myflames.connections.view")), null);
  assert.equal(await page.$("#connections-table"), null, "Grid does not draw the table");
  assert.deepEqual(await options(), ["All connections", "Lab", "Prod", "Not in a topology"], "Grid offers All connections");
  assert.equal(await page.$eval(".connections-filter select", (e) => e.value), "all");
  const groupLabels = await page.$$eval(".connections .cgrid section.cgrid-group", (els) => els.map((e) => e.getAttribute("aria-label")));
  assert.deepEqual(groupLabels, ["Topology Lab", "Topology Prod", "Not in a topology"]);
  assert.deepEqual(await gridKinds("topology"), ["Lab", "Prod"]);
  assert.equal((await gridKinds("database")).length, 4);
  assert.equal(await page.$(".connections-header-actions .pane-action"), null, "no Add buttons in the pane header");

  // Stored "map" from earlier versions opens Grid.
  await page.evaluate(() => localStorage.setItem("myflames.connections.view", "map"));
  await page.reload({ waitUntil: "networkidle0" });
  await page.waitForSelector(".connections .cgrid [data-ckey]");
  assert.equal(await page.$eval('.connections-view-switch button[data-value="grid"]', (b) => b.getAttribute("aria-pressed")), "true");
  await page.evaluate(() => localStorage.removeItem("myflames.connections.view"));

  // 2. Scope per view (Grid and Stack) and Grid SSH fold.
  await pick("Prod");
  await page.waitForFunction(() => document.querySelectorAll(".connections .cgrid section.cgrid-group").length === 1);
  assert.deepEqual(await gridKinds("topology"), ["Prod"]);
  assert.equal((await gridKinds("database")).length, 2);
  assert.deepEqual(JSON.parse(await page.evaluate(() => localStorage.getItem("myflames.connections.scope.grid"))), { kind: "topology", name: "Prod" });
  // Linked SSH host in Prod folds behind button.cgrid-ssh-fold until clicked, searched, or selected from inspector.
  const prodGroupSel = '.connections .cgrid section.cgrid-group[aria-label="Topology Prod"]';
  assert.equal(await page.$eval(`${prodGroupSel} .cgrid-sub.is-ssh .conn-count`, (e) => e.textContent.trim()), "1");
  assert.equal(await page.$eval(`${prodGroupSel} button.cgrid-ssh-fold`, (b) => b.textContent.trim()), "Show 1 linked host");
  assert.equal(await page.$eval(`${prodGroupSel} button.cgrid-ssh-fold`, (b) => b.getAttribute("aria-expanded")), "false");
  assert.equal(await page.$eval(`${prodGroupSel} button.cgrid-ssh-fold`, (b) => b.getAttribute("aria-controls")), null, "aria-controls omitted while list is not rendered");
  assert.equal(await page.$(`${prodGroupSel} [data-ckey="ssh:ssh-1"]`), null, "linked SSH host is hidden while folded");
  assert.ok(
    (await page.$eval(`${prodGroupSel} [data-ckey="database:${profileIds[0]}"] .ctile-chip.is-link`, (e) => e.textContent)).includes("Bastion"),
    "database tile carries the linked SSH host as a chip",
  );
  await page.locator(`${prodGroupSel} button.cgrid-ssh-fold`).click();
  await page.waitForSelector(`${prodGroupSel} [data-ckey="ssh:ssh-1"]`);
  assert.equal(await page.$eval(`${prodGroupSel} button.cgrid-ssh-fold`, (b) => b.textContent.trim()), "Hide 1 linked host");
  assert.equal(await page.$eval(`${prodGroupSel} button.cgrid-ssh-fold`, (b) => b.getAttribute("aria-expanded")), "true");
  assert.ok(await page.$eval(`${prodGroupSel} button.cgrid-ssh-fold`, (b) => b.getAttribute("aria-controls")), "aria-controls set once list is rendered");
  await page.locator(`${prodGroupSel} button.cgrid-ssh-fold`).click();
  await page.waitForFunction((sel) => !document.querySelector(`${sel} [data-ckey="ssh:ssh-1"]`), {}, prodGroupSel);
  assert.equal(await page.$eval(`${prodGroupSel} button.cgrid-ssh-fold`, (b) => b.getAttribute("aria-expanded")), "false");
  // Searching the host's name shows it even while folded; clearing search folds it back.
  await page.type('.connections-filter input[type="search"]', "bastion");
  await page.waitForSelector(`${prodGroupSel} [data-ckey="ssh:ssh-1"]`);
  assert.equal(await page.$(`${prodGroupSel} button.cgrid-ssh-fold`), null, "fold toggle hides while search is active");
  await page.click('.connections-filter input[type="search"]', { count: 3 });
  await page.keyboard.press("Backspace");
  await page.waitForFunction((sel) => !document.querySelector(`${sel} [data-ckey="ssh:ssh-1"]`), {}, prodGroupSel);
  // Selecting the folded host from the inspector's related list unfolds its group.
  await selectServerFromGrid(page, profileIds[0], "Conn 1");
  await page.locator(".connections-inspector .conn-inspector-rel-button ::-p-text(Bastion)").click();
  await page.waitForSelector(`${prodGroupSel} [data-ckey="ssh:ssh-1"]`);
  assert.equal(await page.$eval(`${prodGroupSel} [data-ckey="ssh:ssh-1"]`, (e) => e.getAttribute("aria-pressed")), "true");
  await page.waitForFunction(() => document.activeElement?.classList.contains("conn-inspector-name"));
  assert.equal(await page.evaluate(() => document.activeElement?.textContent.trim()), "Bastion");
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector(".conn-inspector-actions"));

  // Stack view: never offers "All connections", starts on first topology by name, remembers its own scope.
  await page.locator('.connections-view-switch button[data-value="stack"]').click();
  await page.waitForSelector(".connections .cstack .cstack-banner");
  assert.equal(await page.evaluate(() => localStorage.getItem("myflames.connections.view")), "stack");
  assert.deepEqual(await options(), ["Lab", "Prod", "Not in a topology"], "Stack never offers All connections");
  assert.ok(await page.$('.connections .cstack .cstack-banner [data-ckey="topology:Lab"]'), "Stack starts on first topology by name");
  await pick("Prod");
  await page.waitForSelector('.connections .cstack .cstack-banner [data-ckey="topology:Prod"]');
  assert.equal(await page.$$eval(".connections .cstack [data-ckey^='database:']", (els) => els.length), 2);
  assert.ok(await page.$(`.connections .cstack [data-ckey="server:${profileIds[0]}"]`), "Stack hangs the server connection host plate under its database tile");
  assert.deepEqual(JSON.parse(await page.evaluate(() => localStorage.getItem("myflames.connections.scope.stack"))), { kind: "topology", name: "Prod" });

  // Switch back to Grid: remembers Grid's scope; "Not in a topology" shows ungrouped connections.
  await page.locator('.connections-view-switch button[data-value="grid"]').click();
  await page.waitForSelector('.connections .cgrid [data-ckey="topology:Prod"]');
  assert.equal(await page.evaluate(() => localStorage.getItem("myflames.connections.view")), "grid");
  await pick("Not in a topology");
  await page.waitForFunction(() => !document.querySelector(".connections .cgrid [data-ckey^='topology:']"));
  assert.deepEqual(await gridKinds("ssh"), ["ssh-2"]);
  await pick("Prod");
  await page.waitForSelector('.connections .cgrid [data-ckey="topology:Prod"]');

  // 3. Search narrows every area; Clear search restores it.
  await page.type('.connections-filter input[type="search"]', "bastion");
  await page.waitForFunction(() => document.querySelectorAll(".connections .cgrid [data-ckey^='ssh:']").length === 1 && !document.querySelector(".connections .cgrid [data-ckey^='database:']"));
  assert.deepEqual(await gridKinds("topology"), ["Prod"], "a topology with a shown member stays");
  assert.deepEqual(
    await page.$eval(prodGroupSel, (sec) => {
      const title = sec.querySelector("[data-ckey='topology:Prod']");
      return [
        sec.querySelector(".cgrid-group-meta")?.textContent.trim(),
        title.querySelector(".cgrid-group-kind")?.textContent.trim(),
        title.getAttribute("aria-label"),
      ];
    }),
    ["2 databases · 1 SSH", "Kind not read yet", "Topology Prod, Kind not read yet, 2 databases · 1 SSH"],
    "Z7: topology header keeps real member counts and cluster kind when search hides its database connections",
  );
  await page.click('.connections-filter input[type="search"]', { count: 3 });
  await page.keyboard.type("zzz-no-match");
  // Z5: a search that matches nothing keeps the scope's topology group and offers Clear search.
  await page.waitForFunction(() => !document.querySelector(".connections .cgrid [data-ckey^='database:']") && !document.querySelector(".connections .cgrid [data-ckey^='ssh:']"));
  assert.deepEqual(await gridKinds("topology"), ["Prod"], "the scope's topology stays when the search matches nothing");
  assert.match(await page.$eval(`${prodGroupSel} .cgrid-empty`, (e) => e.textContent), /No matches in this topology\./);
  await page.locator(`${prodGroupSel} .cgrid-empty button ::-p-text(Clear search)`).click();
  await page.waitForFunction(() => document.querySelectorAll(".connections .cgrid [data-ckey^='database:']").length === 2);

  // 4a. A click only selects: the side panel stays closed.
  const db1 = `.connections .cgrid [data-ckey='database:${profileIds[0]}']`;
  await page.locator(db1).click();
  await page.waitForFunction((sel) => document.querySelector(sel)?.getAttribute("aria-pressed") === "true", {}, db1);
  await pause(150);
  assert.equal(await page.$(".connections-inspector"), null, "a click selects without opening the side panel");
  // Right click: one menu with the item's key facts, then its actions, Show details last.
  await page.locator(db1).click({ button: "right" });
  await page.waitForSelector(MENU, { visible: true });
  const menuFacts = await page.$eval(`${MENU} .context-menu-header`, (e) => [...e.children].map((c) => c.textContent.trim()));
  assert.deepEqual(menuFacts, ["Conn 1", "dba@db1.example:3306", "Database connection, Production", "Topology: Prod", "SSH: Bastion"], "the menu header lists the key facts");
  const menuItems = await page.$$eval(`${MENU} [role="menuitem"]`, (els) => els.map((e) => e.textContent.trim()));
  assert.deepEqual(menuItems, ["Use", "Edit…", "Remove link…", "Show in Stack", "Copy address", "Delete…", "Show details"]);
  assert.equal(await page.$eval(MENU, (e) => e.getAttribute("aria-label")), "Database connection Conn 1 actions");
  // Escape closes the menu (nothing else) and focus returns to the tile.
  await page.keyboard.press("Escape");
  await page.waitForFunction((m) => !document.querySelector(m), {}, MENU);
  await page.waitForFunction((sel) => document.activeElement === document.querySelector(sel), {}, db1);
  assert.equal(await page.$(".connections-inspector"), null, "Escape closes only the menu");
  // Shift+F10 on the focused tile opens the same menu; Show details opens the side panel.
  await page.keyboard.down("Shift");
  await page.keyboard.press("F10");
  await page.keyboard.up("Shift");
  await page.waitForSelector(MENU, { visible: true });
  await page.locator(`${MENU} [role="menuitem"] ::-p-text(Show details)`).click();
  await page.waitForSelector('.connections-inspector[data-kind="database"]');
  // While the side panel is open it follows the selection.
  await page.locator(".connections .cgrid [data-ckey='topology:Prod']").click();
  await page.waitForSelector('.connections-inspector[data-kind="topology"]');
  // A topology header's menu offers the topology's actions.
  await page.locator(".connections .cgrid [data-ckey='topology:Prod']").click({ button: "right" });
  await page.waitForSelector(MENU, { visible: true });
  assert.deepEqual(await page.$$eval(`${MENU} [role="menuitem"]`, (els) => els.map((e) => e.textContent.trim())),
    ["Use topology", "Open Topology place", "Show in Stack", "Edit topology…", "Delete topology…", "Show details"]);
  await page.keyboard.press("Escape");
  await page.waitForFunction((m) => !document.querySelector(m), {}, MENU);
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector(".connections-inspector"));

  // 4. Show details on a tile shows the inspector beside Grid, which stays.
  if (!(await page.$(`${prodGroupSel} [data-ckey='ssh:ssh-1']`))) {
    await page.locator(`${prodGroupSel} button.cgrid-ssh-fold`).click();
    await page.waitForSelector(`${prodGroupSel} [data-ckey='ssh:ssh-1']`);
  }
  await showDetails(page, ".connections .cgrid [data-ckey='ssh:ssh-1']");
  await page.waitForSelector(".conn-inspector-actions");
  assert.ok(await page.$(".connections .cgrid"), "Grid stays beside the inspector");

  // 4b. N2: adding an SSH connection under a topology scope switches to the scope that holds it.
  await clickAddMenu(page, "SSH connection…");
  await page.waitForSelector("#ssh-conn-name");
  await page.type("#ssh-conn-name", "Fresh box");
  await page.type("#ssh-conn-host", "fresh.example");
  await page.click(".ssh-save-button");
  await page.waitForSelector(".connections .cgrid [data-ckey='ssh:ssh-new']");
  assert.match(await page.$eval('[data-testid="connections-scope-note"]', (e) => e.textContent), /^Showing All connections to include Fresh box\./);
  assert.equal(await page.$eval(".connections-filter select", (e) => e.selectedOptions[0].textContent.startsWith("All connections")), true);
  assert.equal(await page.$eval(".connections .cgrid [data-ckey='ssh:ssh-new']", (e) => e.getAttribute("aria-pressed") === "true" || e.classList.contains("is-selected")), true, "the new tile is selected");
  await pick("Prod");
  await page.waitForSelector(prodGroupSel);
  if (!(await page.$(`${prodGroupSel} [data-ckey='ssh:ssh-1']`))) {
    await page.locator(`${prodGroupSel} button.cgrid-ssh-fold`).click();
  }
  await page.waitForSelector(".connections .cgrid [data-ckey='ssh:ssh-1']");
  await showDetails(page, ".connections .cgrid [data-ckey='ssh:ssh-1']");
  await page.waitForSelector(".conn-inspector-actions");

  // 5. Deleting an SSH connection asks first and sends nothing until confirmed.
  await page.locator(".conn-inspector-actions button ::-p-text(Delete…)").click();
  await page.waitForSelector("dialog.confirm-sheet[open]");
  assert.equal(calls.delete.length, 0);
  assert.match(await page.$eval('[data-testid="delete-ssh-links"]', (e) => e.textContent),
    /^Deleting Bastion also removes its link from 1 database connection: Conn 1\. Their server connections disappear; the database connections stay\.$/);
  await page.locator("dialog.confirm-sheet button ::-p-text(Cancel)").click();
  await page.waitForFunction(() => !document.querySelector("dialog.confirm-sheet[open]"));
  assert.equal(calls.delete.length, 0);
  await page.locator(".conn-inspector-actions button ::-p-text(Delete…)").click();
  await page.locator("dialog.confirm-sheet button ::-p-text(Delete SSH connection)").click();
  await page.waitForFunction(() => !document.querySelector("dialog.confirm-sheet[open]"));
  assert.deepEqual(calls.delete.map((b) => b.id), ["ssh-1"]);

  // The next confirmation does not show the previous result.
  await showDetails(page, ".connections .cgrid [data-ckey='ssh:ssh-1']");
  await page.locator(".conn-inspector-actions button ::-p-text(Delete…)").click();
  await page.waitForSelector("dialog.confirm-sheet[open]");
  assert.doesNotMatch(await page.$eval("dialog.confirm-sheet", (e) => e.textContent), /deleted\./, "a fresh confirmation carries no old notice");
  await page.locator("dialog.confirm-sheet button ::-p-text(Cancel)").click();
  await page.waitForFunction(() => !document.querySelector("dialog.confirm-sheet[open]"));

  // 6. List: scope starts at All connections, the four areas in order, remembered across a reload.
  await showHomeList(page, "databases");
  assert.equal(await page.evaluate(() => localStorage.getItem("myflames.connections.view")), "list");
  assert.deepEqual(await options(), ["All connections", "Lab", "Prod", "Not in a topology"]);
  assert.equal(await page.$eval(".connections-filter select", (e) => e.value), "all");
  const chooseList = (kind) => showHomeList(page, kind);
  assert.deepEqual(await page.$$eval('[aria-label="Connection lists"] button', (els) => els.map((e) => e.textContent.trim())), ["Topologies (2)", "Servers (1)", "Databases (4)", "SSH (4)"]);
  assert.equal(await page.$('[aria-label="Server connections table"]'), null);
  assert.equal(await page.$('[data-testid="home-group-connections"]'), null);
  assert.ok(await page.$$eval(".connections h3", (els) => els.some((e) => e.textContent.trim() === "Database connections")));
  assert.equal(await page.$$eval("#connections-table tbody [data-row-key]", (r) => r.filter((e) => e.dataset.rowKey !== "active").length), 4);
  // RL1: the count is the saved database connections; while the unsaved connection in use has a row, the count names it apart.
  const dbCount = () => page.$eval(".connections-table-toolbar .connections-count", (e) => e.textContent);
  assert.equal(await page.$$eval('#connections-table tbody [data-row-key="active"]', (r) => r.length), 1, "the unsaved connection in use has its row");
  assert.equal(await dbCount(), "4 connections · 1 not saved", "saved database connections, plus the unsaved row shown");
  // Search can offer the only other list with a match.
  await page.type('.connections-filter input[type="search"]', "spare.example");
  await page.locator('.connections .view-main button ::-p-text(Show SSH)').click();
  await page.waitForSelector('[aria-label="SSH connections table"] [data-row-key="ssh-2"]');
  await page.click('.connections-filter input[type="search"]', { count: 3 });
  await page.keyboard.press("Backspace");
  await page.reload({ waitUntil: "networkidle0" });
  await page.waitForSelector('[aria-label="SSH connections table"]');
  assert.equal(await page.evaluate(() => localStorage.getItem("myflames.connections.list")), "ssh");
  await page.screenshot({ path: path.join(os.tmpdir(), "connections-list-1440.png") });
  await page.setViewport({ width: 720, height: 900 });
  await page.screenshot({ path: path.join(os.tmpdir(), "connections-list-720.png") });
  await page.setViewport({ width: 1440, height: 900 });
  await chooseList("servers");
  await page.locator(`[aria-label="Server connections table"] tbody [data-row-key="${profileIds[0]}"]`).click({ button: "right" });
  await page.waitForSelector(MENU, { visible: true });
  assert.ok(await page.$(`${MENU} .context-menu-header`));
  await page.keyboard.press("Escape");
  await chooseList("databases");
  await page.locator(`#connections-table tbody [data-row-key="${profileIds[0]}"]`).click({ button: "right" });
  await page.waitForSelector(MENU, { visible: true });
  assert.ok(await page.$(`${MENU} .context-menu-header`));
  await page.keyboard.press("Escape");
  // FX-D item 6: at 1440 px every column of the Database connections table stays and the table fits its frame (no sideways scroll).
  if (await page.$(".conn-inspector-actions")) {
    await page.focus("#connections-table");
    await page.keyboard.press("Escape");
    await page.waitForFunction(() => !document.querySelector(".conn-inspector-actions"));
  }
  await page.waitForFunction(() => !!document.querySelector('#connections-table thead th[data-col="last-used"]'));
  const dbFrame = await page.$eval("#connections-table .data-table-wrap", (w) => ({ viewport: innerWidth, scroll: w.scrollWidth, client: w.clientWidth,
    cols: [...w.querySelectorAll("thead th[data-col]")].map((th) => `${th.dataset.col}:${Math.round(th.getBoundingClientRect().width)}`) }));
  assert.equal(dbFrame.viewport, 1440);
  assert.deepEqual(dbFrame.cols.map((c) => c.split(":")[0]), ["select", "name", "type", "endpoint", "schema", "server", "password", "last-used"], "every column shows");
  assert.ok(dbFrame.scroll <= dbFrame.client, `the Database connections table fits at 1440 px: ${JSON.stringify(dbFrame)}`);
  await page.type('.connections-filter input[type="search"]', "Conn ");
  await page.waitForFunction(() => !document.querySelector('#connections-table tbody [data-row-key="active"]') && document.querySelectorAll("#connections-table tbody [data-row-key]").length === 4);
  assert.equal(await dbCount(), "4 connections", "saved database connections only when the unsaved row is not shown");
  await page.click('.connections-filter input[type="search"]', { count: 3 });
  await page.keyboard.press("Backspace");
  await page.waitForFunction(() => !!document.querySelector('#connections-table tbody [data-row-key="active"]'));
  // N1: in the List a server connection shown through one side keeps both names.
  await page.type('.connections-filter input[type="search"]', "bastion");
  await chooseList("servers");
  await page.waitForFunction(() => document.querySelectorAll('[aria-label="Server connections table"] tbody [data-row-key]').length === 1);
  const serverRow = await page.$eval('[aria-label="Server connections table"] tbody [data-row-key]', (e) => e.textContent);
  assert.ok(serverRow.includes("Conn 1") && serverRow.includes("Bastion") && !/Deleted/.test(serverRow), "list row names both sides");
  await page.click('.connections-filter input[type="search"]', { count: 3 });
  await page.keyboard.press("Backspace");
  await chooseList("databases");
  await page.waitForFunction(() => document.querySelectorAll("#connections-table tbody [data-row-key]:not([data-row-key=active])").length === 4);
  // The List's scope and search narrow the Topologies list, the database table and the SSH table.
  await pick("Lab");
  await page.waitForFunction(() => document.querySelectorAll("#connections-table tbody [data-row-key]").length === 1);

  await chooseList("databases");
  assert.match(await page.$eval(".connections-table-toolbar .connections-count", (e) => e.textContent), /^1 connection$/, "M is the Lab scope total");

  await page.type('.connections-filter input[type="search"]', "nothing-here");
  await page.waitForFunction(() => document.querySelector(".connections-table-toolbar + * .empty-small, #connections-table .empty-small"));
  assert.match(await page.$eval("#connections-table .empty-small", (e) => e.textContent), /No matches\./);
  await page.locator("#connections-table button ::-p-text(Clear search)").click();
  await page.waitForFunction(() => document.querySelectorAll("#connections-table tbody [data-row-key]").length === 1);
  assert.deepEqual(JSON.parse(await page.evaluate(() => localStorage.getItem("myflames.connections.scope.list"))), { kind: "topology", name: "Lab" });
  await pick("All connections");
  await page.waitForFunction(() => document.querySelectorAll("#connections-table tbody [data-row-key]:not([data-row-key=active])").length === 4);

  await chooseList("topologies");
  // A Topologies row selects on click without opening the side panel; right click shows its menu,
  // Escape closes it and focus returns to the row; Show details opens the inspector.
  await page.locator('[data-group="Prod"] .group-connection-name').click();
  await page.waitForFunction(() => document.querySelector('[data-group="Prod"]')?.classList.contains("is-selected"));
  await pause(150);
  assert.equal(await page.$(".conn-inspector-actions"), null, "a List row click only selects");
  await page.locator('[data-group="Prod"] .group-connection-name').click({ button: "right" });
  await page.waitForSelector(MENU, { visible: true });
  assert.ok((await page.$eval(`${MENU} .context-menu-header`, (e) => e.textContent)).startsWith("Prod"), "the menu header names the topology");
  await page.keyboard.press("Escape");
  await page.waitForFunction((m) => !document.querySelector(m), {}, MENU);
  await page.waitForFunction(() => document.activeElement?.getAttribute("data-group") === "Prod");
  await showDetails(page, '[data-group="Prod"] .group-connection-name');
  await page.waitForSelector(".conn-inspector-actions");
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector(".conn-inspector-actions"));
  await page.waitForFunction(() => document.activeElement?.getAttribute("data-group") === "Prod");
  // Enter on a focused row selects it too (no side panel); Shift+F10 opens its menu; "Show inspector" never opens the Add form.
  await page.focus('[data-group="Lab"]');
  await page.keyboard.press("Enter");
  await page.waitForFunction(() => document.querySelector('[data-group="Lab"]')?.classList.contains("is-selected"));
  assert.equal(await page.$(".conn-inspector-actions"), null);
  await page.keyboard.down("Shift");
  await page.keyboard.press("F10");
  await page.keyboard.up("Shift");
  await page.waitForSelector(MENU, { visible: true });
  await page.keyboard.press("Escape");
  await page.waitForFunction((m) => !document.querySelector(m), {}, MENU);
  assert.equal(await page.$("#connection-form-title"), null);
  await chooseList("ssh");
  // A List table row (DataTable rowContextMenu): the same facts and actions above Copy cell.
  await page.locator('[aria-label="SSH connections table"] tbody [data-row-key="ssh-3"]').click({ button: "right" });
  await page.waitForSelector(MENU, { visible: true });
  assert.ok((await page.$eval(`${MENU} .context-menu-header`, (e) => e.textContent)).startsWith("Lab host"));
  assert.deepEqual(await page.$$eval(`${MENU} [role="menuitem"]`, (els) => els.map((e) => e.textContent.trim())),
    ["Edit…", "Open in File transfer", "Show in Stack", "Copy address", "Delete…", "Show details", "Copy cell"]);
  await page.keyboard.press("Escape");
  await page.waitForFunction((m) => !document.querySelector(m), {}, MENU);

  // 7. A failed server-connection read (the reload reads again) says so, and Retry reads again.
  linksFail = true;
  await page.reload({ waitUntil: "networkidle0" });
  await page.waitForSelector('[aria-label="SSH connections table"]');
  assert.equal(await page.evaluate(() => localStorage.getItem("myflames.connections.list")), "ssh");
  await page.waitForSelector('[data-testid="connections-read-error"]');
  assert.match(await page.$eval('[data-testid="connections-read-error"]', (e) => e.textContent), /Server connections could not be read\./);
  const before = calls.links;
  linksFail = false;
  // DataTable closes its row context menu when its row leaves the current rows
  // and moves focus to a surviving row instead of leaving the menu open on Copy cell.
  let heldSshReq = null;
  sshListHold = (req) => { heldSshReq = req; };
  await page.locator('[data-testid="connections-read-error"] button ::-p-text(Retry)').click();
  for (let i = 0; i < 60 && !heldSshReq; i += 1) await pause(25);
  assert.ok(heldSshReq, "Retry started an SSH connections reload");
  await page.locator('[aria-label="SSH connections table"] tbody [data-row-key="ssh-2"]').click({ button: "right" });
  await page.waitForSelector(MENU, { visible: true });
  await page.waitForFunction((m) => !!document.activeElement?.closest(m), {}, MENU);
  const ssh2Idx = ssh.findIndex((c) => c.id === "ssh-2");
  assert.ok(ssh2Idx >= 0, "ssh-2 is in the list before reload");
  const expectedAfterDrop = ssh.length - 1;
  const [removedSsh] = ssh.splice(ssh2Idx, 1);
  await heldSshReq.respond({ status: 200, contentType: "application/json", body: JSON.stringify({ connections: ssh, known_hosts_file: "" }) });
  await page.waitForFunction((m) => !document.querySelector(m), {}, MENU);
  await page.waitForFunction((n) => document.querySelectorAll('[aria-label="SSH connections table"] tbody [data-row-key]').length === n, {}, expectedAfterDrop);
  const survivingFocus = await page.evaluate(() => document.activeElement?.closest('[aria-label="SSH connections table"] tbody tr[data-row-key]')?.getAttribute("data-row-key") || null);
  assert.ok(survivingFocus && survivingFocus !== "ssh-2", `focus moved to a surviving SSH row, got ${survivingFocus}`);
  ssh.splice(ssh2Idx, 0, removedSsh);
  await page.waitForFunction(() => !document.querySelector('[data-testid="connections-read-error"]'));
  assert.ok(calls.links > before);

  await chooseList("databases");
  // Navigation menu actions ("Open Topology place" and "Open in File transfer")
  // follow the inspector's busy rules while a profile save is in flight.
  await page.locator(`#connections-table tbody [data-row-key="${profileIds[1]}"]`).click({ button: "right" });
  await page.waitForSelector(MENU, { visible: true });
  const editItem = (await page.$$(`${MENU} [role="menuitem"]`))[1];
  assert.equal(await editItem.evaluate((el) => el.textContent), "Edit…");
  await editItem.click();
  await page.waitForSelector("#connection-form-title");
  let heldSaveReq = null;
  profileSaveHold = (req) => { heldSaveReq = req; };
  await page.locator(".connection-panel button ::-p-text(Save connection)").click();
  for (let i = 0; i < 60 && !heldSaveReq; i += 1) await pause(25);
  assert.ok(heldSaveReq, "Save connection request is in flight");
  // Return to the list while the save is still running (busy stays true).
  await page.locator(".connections .detail-back").click();
  await page.waitForFunction(() => !document.querySelector("#connection-form-title"));
  await chooseList("topologies");
  await page.locator('[data-group="Prod"] .group-connection-name').click({ button: "right" });
  await page.waitForSelector(MENU, { visible: true });
  const openTopoBusy = await page.$$eval(`${MENU} [role="menuitem"]`, (els) => els.find((e) => e.textContent.trim() === "Open Topology place")?.disabled ?? null);
  assert.equal(openTopoBusy, true, "Open Topology place is disabled while busy");
  await page.keyboard.press("Escape");
  await page.waitForFunction((m) => !document.querySelector(m), {}, MENU);
  await chooseList("ssh");
  await page.locator('[aria-label="SSH connections table"] tbody [data-row-key="ssh-3"]').click({ button: "right" });
  await page.waitForSelector(MENU, { visible: true });
  const openFilesBusy = await page.$$eval(`${MENU} [role="menuitem"]`, (els) => els.find((e) => e.textContent.trim() === "Open in File transfer")?.disabled ?? null);
  assert.equal(openFilesBusy, true, "Open in File transfer is disabled while busy");
  await page.keyboard.press("Escape");
  await page.waitForFunction((m) => !document.querySelector(m), {}, MENU);
  await heldSaveReq.continue();
  await page.waitForFunction(() => !document.querySelector(".connections-add button:disabled"));
  await chooseList("topologies");
  await page.locator('[data-group="Prod"] .group-connection-name').click({ button: "right" });
  await page.waitForSelector(MENU, { visible: true });
  assert.equal(await page.$$eval(`${MENU} [role="menuitem"]`, (els) => els.find((e) => e.textContent.trim() === "Open Topology place")?.disabled ?? null), false, "Open Topology place re-enables once idle");
  await page.keyboard.press("Escape");
  await page.waitForFunction((m) => !document.querySelector(m), {}, MENU);
  await chooseList("ssh");
  await page.locator('[aria-label="SSH connections table"] tbody [data-row-key="ssh-3"]').click({ button: "right" });
  await page.waitForSelector(MENU, { visible: true });
  assert.equal(await page.$$eval(`${MENU} [role="menuitem"]`, (els) => els.find((e) => e.textContent.trim() === "Open in File transfer")?.disabled ?? null), false, "Open in File transfer re-enables once idle");
  await page.keyboard.press("Escape");
  await page.waitForFunction((m) => !document.querySelector(m), {}, MENU);

  // Z6 F1: one denominator. In List under Lab (1 database, 1 SSH, no server connection) every area counts inside the scope.
  await pick("Lab");
  await chooseList("servers");
  const areaCount = (label) => page.$eval(`section[aria-label="${label}"] .connections-section-count, section[aria-label="${label}"] .connections-count`, (e) => e.textContent.trim());
  assert.equal(await areaCount("Server connections"), "0 connections", "no 'of M' against the global total");
  await chooseList("ssh");
  assert.equal(await areaCount("SSH connections"), "1 connection");
  await chooseList("topologies");
  assert.equal(await areaCount("Topologies"), "1");
  await chooseList("databases");
  assert.match(await page.$eval(".connections-table-toolbar .connections-count", (e) => e.textContent), /^1 connection$/, "databases: scope total, not 1 of 4");
  await chooseList("servers");
  assert.match(await page.$eval('section[aria-label="Server connections"] .connections-section-empty', (e) => e.textContent), /Nothing in this topology matches\./, "an empty scope says so, not 'No server connections yet'");

  // Z6 F5: only the search hides an item of the scope: keep the scope, clear the search.
  await pick("Prod");
  await chooseList("databases");
  await page.type('.connections-filter input[type="search"]', "Conn 1");
  await page.waitForFunction(() => document.querySelectorAll("#connections-table tbody [data-row-key]").length === 1);
  await chooseList("topologies");
  await showDetails(page, '[data-group="Prod"] .group-connection-name');
  await page.waitForSelector(".conn-inspector-actions");
  await page.locator(".conn-inspector-rel-button ::-p-text(Conn 2)").click();
  await page.waitForSelector(`#connections-table tbody [data-row-key="${profileIds[1]}"]`);
  assert.equal(await page.evaluate(() => localStorage.getItem("myflames.connections.list")), "databases");
  await page.waitForFunction(() => document.querySelector('.connections-filter input[type="search"]').value === "");
  assert.equal(await page.$eval(".connections-filter select", (e) => e.selectedOptions[0].textContent.startsWith("Prod")), true, "the scope stays");
  assert.equal(await page.$eval('[data-testid="connections-scope-note"]', (e) => e.textContent), "Search cleared to show Conn 2.");
  await page.keyboard.press("Escape");

  // Grid empty search keeps the Add menu and offers Clear search.
  await page.locator('.connections-view-switch button[data-value="grid"]').click();
  await page.waitForSelector(".connections .cgrid");
  await pick("Not in a topology");
  await page.type('.connections-filter input[type="search"]', "zzz-none");
  await page.waitForSelector(".connections .cgrid .cgrid-empty");
  assert.match(await page.$eval(".connections .cgrid .cgrid-empty", (e) => e.textContent), /No matches\./);
  assert.ok(await page.$(".connections-add button:not([disabled])"), "Add menu stays available when search matches nothing");
  await page.locator(".connections .cgrid .cgrid-empty button ::-p-text(Clear search)").click();
  await page.waitForSelector(".connections .cgrid [data-ckey^='database:']");

  // Z6 F6: a new database connection outside the scope is revealed (scope switches, note, tile shown).
  await pick("Prod");
  await page.waitForSelector(".connections .cgrid [data-ckey='topology:Prod']");
  await clickAddMenu(page, "Database connection…");
  await page.waitForSelector("#connection-form-title");
  await page.waitForFunction(() => document.activeElement?.closest(".connection-fields label.field")?.textContent.startsWith("Connection name"));
  await page.keyboard.type("Fresh db");
  const hostInput = await page.evaluateHandle(() => [...document.querySelectorAll(".connection-panel label.field")].find((l) => l.firstChild?.textContent?.trim() === "Host").querySelector("input"));
  await hostInput.type("fresh-db.example");
  await page.locator(".connection-panel button ::-p-text(Save connection)").click();
  await page.waitForSelector('[data-testid="connections-scope-note"]');
  assert.match(await page.$eval('[data-testid="connections-scope-note"]', (e) => e.textContent), /^Showing All connections to include .*Fresh db\./);
  await page.waitForFunction(() => [...document.querySelectorAll(".connections .cgrid [data-ckey^='database:']")].some((e) => e.textContent.includes("Fresh db")));

  // Z6 F3 and F4: a form chunk that fails shows a failure with Retry (not "Loading" forever); Retry loads it and the name field takes focus.
  state.failAssets = /\/ConnectionFormSections-[^/]+\.js$/;
  await page.setCacheEnabled(false);
  await page.reload({ waitUntil: "networkidle0" });
  await page.waitForSelector(".connections .cgrid [data-ckey]");
  await clickAddMenu(page, "Database connection…");
  await page.waitForSelector('[data-testid="connection-form-load-failed"]');
  assert.match(await page.$eval('[data-testid="connection-form-load-failed"]', (e) => e.textContent), /could not be loaded\. Retry/);
  assert.equal(await page.$("#connection-form-title"), null);
  state.failAssets = null;
  await page.locator('[data-testid="connection-form-load-failed"] button ::-p-text(Retry)').click();
  await page.waitForSelector("#connection-form-title");
  await page.waitForFunction(() => document.activeElement?.closest(".connection-fields label.field")?.textContent.startsWith("Connection name"));
  await page.keyboard.press("Escape");
  await page.setCacheEnabled(true);
  await page.locator('.connections-view-switch button[data-value="list"]').click();
  await chooseList("topologies");
  await page.waitForSelector('[data-group="Prod"]');

  // 8. The topology editor: two lists with their own headings; ssh_ids are sent.
  await page.locator('[data-group="Prod"] [data-action="edit-group"]').click();
  await page.waitForSelector("dialog.group-editor-sheet[open] .group-editor-ssh-item");
  const headings = await page.$$eval("dialog.group-editor-sheet .group-editor-heading", (els) => els.map((e) => e.textContent));
  assert.deepEqual(headings, ["Database connections", "SSH connections"]);
  const ticked = await page.$$eval("dialog.group-editor-sheet .group-editor-ssh-item", (els) =>
    els.filter((li) => li.querySelector("input[type=checkbox]").checked).map((li) => li.dataset.sshId));
  assert.deepEqual(ticked, ["ssh-1"]);
  await page.click('dialog.group-editor-sheet .group-editor-ssh-item[data-ssh-id="ssh-2"] input[type="checkbox"]');
  await page.locator("dialog.group-editor-sheet button ::-p-text(Save topology)").click();
  await page.waitForFunction(() => !document.querySelector("dialog.group-editor-sheet[open]"));
  assert.equal(calls.groupSave.length, 1);
  assert.deepEqual([...calls.groupSave[0].ssh_ids].sort(), ["ssh-1", "ssh-2"]);
  assert.equal(calls.groupSave[0].profile_ids.length, 2, "a topology still sends its database connections");

  // Double click on a database tile uses it (its tile shows In use); no side panel opens.
  await page.locator('.connections-view-switch button[data-value="grid"]').click();
  await page.waitForSelector(".connections .cgrid");
  await pick("All connections");
  const db3 = `.connections .cgrid [data-ckey='database:${profileIds[2]}']`;
  await page.waitForSelector(db3);
  await page.locator(db3).click({ count: 2 });
  await page.waitForFunction(() => document.body.textContent.includes('Using "Conn 3" in the Query editor and Server.'));
  await page.waitForFunction((sel) => document.querySelector(sel)?.classList.contains("is-in-use"), {}, db3);
  assert.equal(await page.$(".connections-inspector"), null, "double click opens no side panel");

  assert.deepEqual(h.errors, []);
  console.log("Connections hub base checks passed.");
} finally {
  await h.close();
}

// In use bar sits in page flow and scrolls away with the Connections scroll
// container (never floating over the list), checked while a connection or
// topology is in use (never .is-none).
async function assertInUseBarScrolls(page) {
  await page.waitForSelector('[data-testid="connections-in-use"]:not(.is-none)', { visible: true });
  const inUseScroll = await page.evaluate(() => {
    const bar = document.querySelector('[data-testid="connections-in-use"]');
    if (!bar) return { error: "missing bar" };
    const isNone = bar.classList.contains("is-none");
    const position = getComputedStyle(bar).position;
    const candidates = [];
    for (let el = bar.parentElement; el; el = el.parentElement) candidates.push(el);
    if (document.scrollingElement && !candidates.includes(document.scrollingElement)) {
      candidates.push(document.scrollingElement);
    }
    const scroller = candidates.find((el) => {
      if (el.scrollHeight <= el.clientHeight + 1) return false;
      const before = el.scrollTop;
      el.scrollTop = before + 1;
      const moved = el.scrollTop !== before;
      el.scrollTop = before;
      return moved;
    });
    if (!scroller) return { error: "no scrollable ancestor", position, isNone };
    const barHeight = bar.getBoundingClientRect().height;
    const beforeScroll = scroller.scrollTop;
    const beforeTop = bar.getBoundingClientRect().top;
    const delta = Math.ceil(barHeight) + 60;
    scroller.scrollTop = beforeScroll + delta;
    const afterScroll = scroller.scrollTop;
    const afterTop = bar.getBoundingClientRect().top;
    scroller.scrollTop = beforeScroll;
    return {
      isNone,
      position,
      barHeight,
      scrolledBy: afterScroll - beforeScroll,
      topDelta: beforeTop - afterTop,
      scrollerTag: scroller.tagName,
      scrollerClass: scroller.className,
    };
  });
  assert.ok(!inUseScroll.error, `In use bar scroll check failed: ${JSON.stringify(inUseScroll)}`);
  assert.equal(inUseScroll.isNone, false, `In use bar must be active, not .is-none: ${JSON.stringify(inUseScroll)}`);
  assert.notEqual(inUseScroll.position, "sticky", "In use bar must not be sticky");
  assert.notEqual(inUseScroll.position, "fixed", "In use bar must not be fixed");
  assert.ok(inUseScroll.scrolledBy > inUseScroll.barHeight, `Connections container scrolled by more than bar height: ${JSON.stringify(inUseScroll)}`);
  assert.ok(
    Math.abs(inUseScroll.topDelta - inUseScroll.scrolledBy) <= 2,
    `In use bar top moved by the scroll amount: ${JSON.stringify(inUseScroll)}`,
  );
}

// Server-reported cluster text must sit in a <bdi> (direction isolation), never as a direct text child of its holder.
async function assertBdiHolds(page, selector, expected, label) {
  const got = await page.$eval(selector, (el) => ({
    bdi: el.querySelector(":scope > bdi")?.textContent ?? null,
    tag: el.querySelector(":scope > bdi")?.tagName ?? null,
    direct: [...el.childNodes].filter((n) => n.nodeType === 3).map((n) => n.textContent).join(""),
  }));
  assert.equal(got.tag, "BDI", `${label}: the cluster text is in a <bdi>`);
  assert.equal(got.bdi, expected, `${label}: the <bdi> holds the cluster text`);
  assert.ok(!got.direct.includes(expected), `${label}: the cluster text is not a direct text child (${got.direct})`);
}

// 9. Cluster identities, roles on tiles, Galera node SSH links, InnoDB Cluster
// Router host labels, Cluster actions button gating, suggestions above Grid/Stack,
// and out-of-order remoteAccessList abort ordering.
const clusterSeed = `from myflames.workspace_store import WorkspaceStore
import json, sys
s = WorkspaceStore(sys.argv[1]); ids = {}
def add(key, name, host, group, identity=None):
    p = s.save('profile', dict(name=name, host=host, port=3306, user='dba', database='shop', ssl_mode='REQUIRED', type='production', read_only=False, group=group))
    if identity:
        s.record_topology_identity(p['id'], identity)
    ids[key] = p['id']

add('g1', 'Galera 1', 'g1.example', 'ShopGalera', {
    'server_uuid': '10000000-0000-4000-8000-000000000001', 'cluster_kind': 'galera', 'wsrep_cluster_uuid': '20000000-0000-4000-8000-000000000001', 'cluster_name': 'shop'})
add('g2', 'Galera 2', 'g2.example', 'ShopGalera', {
    'server_uuid': '10000000-0000-4000-8000-000000000002', 'cluster_kind': 'galera', 'wsrep_cluster_uuid': '20000000-0000-4000-8000-000000000001', 'cluster_name': 'shop'})
add('g3', 'Galera 3', 'g3.example', 'ShopGalera', {
    'server_uuid': '10000000-0000-4000-8000-000000000003', 'cluster_kind': 'galera', 'wsrep_cluster_uuid': '20000000-0000-4000-8000-000000000001', 'cluster_name': 'shop'})
add('g4', 'Galera 4', 'g4.example', '', {
    'server_uuid': '10000000-0000-4000-8000-000000000004'})
add('g5', 'Galera 5', 'g5.example', 'ShopGalera', {
    'server_uuid': '10000000-0000-4000-8000-000000000005', 'cluster_kind': 'galera', 'wsrep_cluster_uuid': '20000000-0000-4000-8000-000000000001', 'cluster_name': 'shop'})
add('ic1', 'IC Primary', 'ic1.example', 'ProdIC', {
    'server_uuid': '10000000-0000-4000-8000-000000000006', 'cluster_kind': 'innodb_cluster', 'cluster_id': 'ic-prod', 'gr_group_name': '20000000-0000-4000-8000-000000000002',
    'cluster_name': 'prod', 'member_role': 'primary', 'router_hosts': ['router1.example']})
add('ic2', 'IC Secondary', 'ic2.example', 'ProdIC', {
    'server_uuid': '10000000-0000-4000-8000-000000000007', 'cluster_kind': 'innodb_cluster', 'cluster_id': 'ic-prod', 'gr_group_name': '20000000-0000-4000-8000-000000000002',
    'cluster_name': 'prod', 'member_role': 'secondary'})
add('m1', 'Mix 1', 'm1.example', 'Mixed', {
    'server_uuid': '10000000-0000-4000-8000-000000000008', 'cluster_kind': 'galera', 'wsrep_cluster_uuid': '20000000-0000-4000-8000-000000000003', 'cluster_name': 'mix-a'})
add('m2', 'Mix 2', 'm2.example', 'Mixed', {
    'server_uuid': '10000000-0000-4000-8000-000000000009', 'cluster_kind': 'galera', 'wsrep_cluster_uuid': '20000000-0000-4000-8000-000000000004', 'cluster_name': 'mix-b'})
add('gp1', 'GP Node 1', 'gp1.example', 'GaleraProxy', {
    'server_uuid': '10000000-0000-4000-8000-00000000000a', 'cluster_kind': 'galera', 'wsrep_cluster_uuid': '20000000-0000-4000-8000-000000000005', 'cluster_name': 'gp'})
add('gp2', 'GP Node 2', 'gp2.example', 'GaleraProxy', {
    'server_uuid': '10000000-0000-4000-8000-00000000000b', 'cluster_kind': 'galera', 'wsrep_cluster_uuid': '20000000-0000-4000-8000-000000000005', 'cluster_name': 'gp'})
add('gpp', 'GP ProxySQL', 'gpp.example', 'GaleraProxy', None)
add('r1', 'Repl Source', 'r1.example', 'Repl', {'server_uuid': '10000000-0000-4000-8000-00000000000c'})
add('r2', 'Repl Replica', 'r2.example', 'Repl', {'server_uuid': '10000000-0000-4000-8000-00000000000d', 'source_uuids': ['10000000-0000-4000-8000-00000000000c']})
add('u1', 'Billing 1', 'b1.example', '', {
    'server_uuid': '10000000-0000-4000-8000-00000000000e', 'cluster_kind': 'pxc', 'wsrep_cluster_uuid': '20000000-0000-4000-8000-000000000006', 'cluster_name': 'billing'})
add('u2', 'Billing 2', 'b2.example', '', {
    'server_uuid': '10000000-0000-4000-8000-00000000000f', 'cluster_kind': 'pxc', 'wsrep_cluster_uuid': '20000000-0000-4000-8000-000000000006', 'cluster_name': 'billing'})
print(json.dumps(ids))`;

const clusterSsh = [
  { id: "ssh-g1", name: "Galera Host 1", host: "g1.example", port: 22, user: "ops", auth: "agent", key_path: "", has_secret: false, remote_dir: "", local_dir: "", updated: "2026-12-01T00:00:00Z", group: "ShopGalera" },
  { id: "ssh-g2", name: "Galera Host 2", host: "g2.example", port: 22, user: "ops", auth: "agent", key_path: "", has_secret: false, remote_dir: "", local_dir: "", updated: "2026-12-01T00:00:00Z", group: "ShopGalera" },
  { id: "ssh-g-ops", name: "Galera Jump", host: "jump.example", port: 22, user: "ops", auth: "agent", key_path: "", has_secret: false, remote_dir: "", local_dir: "", updated: "2026-12-01T00:00:00Z", group: "ShopGalera" },
  { id: "ssh-rtr", name: "Router Box", host: "router1.example", port: 22, user: "ops", auth: "agent", key_path: "", has_secret: false, remote_dir: "", local_dir: "", updated: "2026-12-01T00:00:00Z", group: "ProdIC" },
  { id: "ssh-ops", name: "Ops Box", host: "ops.example", port: 22, user: "ops", auth: "agent", key_path: "", has_secret: false, remote_dir: "", local_dir: "", updated: "2026-12-01T00:00:00Z", group: "ProdIC" },
];
let cIds = {};
let remoteListHandler = null;
const defaultRemoteList = () => ({
  status: 200,
  body: {
    // g1: Galera-only linked; g2: Remote linked + Galera stale; g3: both stale (endpoint edit);
    // g4: outside topology, Remote linked + Galera stale; g5: Galera-only stale.
    links: cIds.g2 ? [
      { profile_id: cIds.g2, ssh_connection_id: "ssh-g2", unit: "mariadb.service", state: "linked" },
      { profile_id: cIds.g3, ssh_connection_id: "ssh-g2", unit: "mariadb.service", state: "stale" },
      { profile_id: cIds.g4, ssh_connection_id: "ssh-g2", unit: null, state: "linked" },
    ] : [],
    galera_nodes: cIds.g1 ? [
      { profile_id: cIds.g1, ssh_connection_id: "ssh-g1", state: "linked" },
      { profile_id: cIds.g2, ssh_connection_id: "ssh-g2", state: "stale" },
      { profile_id: cIds.g3, ssh_connection_id: "ssh-g2", state: "stale" },
      { profile_id: cIds.g4, ssh_connection_id: "ssh-g2", state: "stale" },
      { profile_id: cIds.g5, ssh_connection_id: "ssh-g1", state: "stale" },
    ] : [],
  },
});
const clusterExtra = {
  "/api/ssh/connections/list": () => ({ status: 200, body: { connections: clusterSsh, known_hosts_file: "" } }),
  "/api/remote/access/list": (req, res) => (remoteListHandler ? remoteListHandler(req, res) : defaultRemoteList()),
};

const h2 = await open("/api/unused-connections-hub-clusters", "connections-hub-clusters", clusterExtra, { seed: clusterSeed, connectionsView: null });
try {
  const { page } = h2;
  cIds = h2.seeded;
  await page.reload({ waitUntil: "networkidle0" });
  const pick2 = async (label) => {
    const value = await page.$$eval(".connections-filter select option", (os, l) => os.find((o) => o.textContent.startsWith(l + " ("))?.value, label);
    assert.ok(value, `scope option ${label}`);
    await page.select(".connections-filter select", value);
  };
  await page.waitForSelector(".connections .cgrid [data-ckey]");

  // 9a. InnoDB Cluster: topology kind/name, Primary/Secondary tile roles, Router host vs SSH host, Cluster actions button on Grid and Stack.
  await pick2("ProdIC");
  await page.waitForSelector(".connections .cgrid [data-ckey='topology:ProdIC']");
  const icCardText = await page.$eval(".connections .cgrid [data-ckey='topology:ProdIC']", (e) => e.textContent);
  assert.ok(icCardText.includes("InnoDB Cluster · prod"), `ProdIC header should show kind and name: ${icCardText}`);
  await assertBdiHolds(page, ".connections .cgrid [data-ckey='topology:ProdIC'] .cgrid-group-kind", "InnoDB Cluster · prod", "Grid group kind");
  assert.equal(await page.$eval(`.connections .cgrid [data-ckey='database:${cIds.ic1}'] .ctile-role`, (e) => e.textContent.trim()), "Primary");
  assert.equal(await page.$eval(`.connections .cgrid [data-ckey='database:${cIds.ic2}'] .ctile-role`, (e) => e.textContent.trim()), "Secondary");
  assert.equal(await page.$eval(".connections .cgrid [data-ckey='ssh:ssh-rtr'] .ctile-role", (e) => e.textContent.trim()), "Router host");
  assert.equal(await page.$eval(".connections .cgrid [data-ckey='ssh:ssh-ops'] .ctile-role", (e) => e.textContent.trim()), "SSH host");
  assert.ok(
    await page.$('.connections .cgrid section.cgrid-group[aria-label="Topology ProdIC"] [data-action="topology-cluster-actions"]'),
    "Grid header shows Cluster actions button for InnoDB Cluster",
  );
  // Topology inspector shows kind, member roles, Last read, and Router host vs SSH host.
  await showDetails(page, ".connections .cgrid [data-ckey='topology:ProdIC']");
  await page.waitForSelector('[data-testid="conn-inspector-topology-kind"]');
  assert.equal(await page.$eval('[data-testid="conn-inspector-topology-kind"]', (e) => e.textContent.trim()), "InnoDB Cluster · prod");
  assert.equal(await page.$eval('[data-testid="conn-inspector-topology-kind"] bdi', (e) => e.textContent.trim()), "prod", "Topology inspector wraps cluster name in <bdi>");
  const icInspectorText = await page.$eval(".connections-inspector", (e) => e.textContent);
  assert.ok(icInspectorText.includes("Router host") && icInspectorText.includes("SSH host"), `Topology inspector SSH labels: ${icInspectorText}`);
  assert.ok(icInspectorText.includes("primary") && icInspectorText.includes("secondary") && icInspectorText.includes("Last read"), `Topology inspector roles: ${icInspectorText}`);
  // SSH inspector shows Role in topology.
  await showDetails(page, ".connections .cgrid [data-ckey='ssh:ssh-rtr']");
  await page.waitForFunction(() => document.querySelector(".conn-inspector-name")?.textContent.trim() === "Router Box");
  assert.equal(await page.$eval('[data-testid="conn-inspector-ssh-role"]', (e) => e.textContent.trim()), "Router host");
  await showDetails(page, ".connections .cgrid [data-ckey='ssh:ssh-ops']");
  await page.waitForFunction(() => document.querySelector(".conn-inspector-name")?.textContent.trim() === "Ops Box");
  assert.equal(await page.$eval('[data-testid="conn-inspector-ssh-role"]', (e) => e.textContent.trim()), "SSH host");

  // Open ProdIC as a Stack via the Grid group button: banner shows Cluster actions button and role tiers.
  await page.locator('.connections .cgrid button[aria-label="Show ProdIC as a stack"]').click();
  await page.waitForSelector(".connections .cstack .cstack-banner [data-ckey='topology:ProdIC']");
  assert.ok(await page.$('.connections .cstack .cstack-banner [data-action="topology-cluster-actions"]'), "Stack banner shows Cluster actions button for InnoDB Cluster");
  await assertBdiHolds(page, ".connections .cstack .cstack-banner small", "InnoDB Cluster · prod", "Stack banner kind");
  const icTiers = await page.$$eval(".connections .cstack .cstack-tier-title", (els) => els.map((e) => e.childNodes[0].textContent.trim()));
  assert.deepEqual(icTiers, ["Routers", "Primary", "Secondaries", "Other SSH connections"]);
  await page.locator('.connections-view-switch button[data-value="grid"]').click();
  await page.waitForSelector(".connections .cgrid [data-ckey]");

  // 9b. Galera topology: kind/name, Node tile role, SSH fold with 2 linked hosts, chips, and Stack HostPlate + inspector notes.
  await pick2("ShopGalera");
  await page.waitForSelector(".connections .cgrid [data-ckey='topology:ShopGalera']");
  assert.ok((await page.$eval(".connections .cgrid [data-ckey='topology:ShopGalera']", (e) => e.textContent)).includes("Galera · shop"));
  assert.equal(await page.$eval(`.connections .cgrid [data-ckey='database:${cIds.g1}'] .ctile-role`, (e) => e.textContent.trim()), "Node");
  assert.ok(
    await page.$('.connections .cgrid section.cgrid-group[aria-label="Topology ShopGalera"] [data-action="topology-cluster-actions"]'),
    "Grid header shows Cluster actions button for Galera",
  );
  const galeraGroupSel = '.connections .cgrid section.cgrid-group[aria-label="Topology ShopGalera"]';
  assert.equal(
    await page.$eval(`${galeraGroupSel} button.cgrid-ssh-fold`, (b) => b.textContent.trim()),
    "Show 2 linked hosts",
  );
  assert.ok(await page.$(`${galeraGroupSel} [data-ckey="ssh:ssh-g-ops"]`), "unlinked SSH tile stays visible while linked hosts are folded");
  assert.equal(await page.$(`${galeraGroupSel} [data-ckey="ssh:ssh-g1"]`), null, "linked SSH host 1 is folded");
  assert.equal(await page.$(`${galeraGroupSel} [data-ckey="ssh:ssh-g2"]`), null, "linked SSH host 2 is folded");
  // Selecting an unlinked SSH tile keeps the group's linked hosts folded.
  await showDetails(page, `${galeraGroupSel} [data-ckey="ssh:ssh-g-ops"]`);
  await page.waitForFunction(() => document.querySelector(".conn-inspector-name")?.textContent.trim() === "Galera Jump");
  assert.equal(await page.$eval(`${galeraGroupSel} button.cgrid-ssh-fold`, (b) => b.textContent.trim()), "Show 2 linked hosts", "selecting unlinked SSH tile keeps linked hosts folded");
  assert.equal(await page.$eval(`${galeraGroupSel} button.cgrid-ssh-fold`, (b) => b.getAttribute("aria-expanded")), "false");
  assert.equal(await page.$(`${galeraGroupSel} [data-ckey="ssh:ssh-g1"]`), null, "linked SSH host 1 stays hidden after selecting unlinked SSH tile");
  assert.equal(await page.$(`${galeraGroupSel} [data-ckey="ssh:ssh-g2"]`), null, "linked SSH host 2 stays hidden after selecting unlinked SSH tile");
  // Selecting a linked host through the inspector unfolds the group's linked hosts.
  await selectServerFromGrid(page, cIds.g2, "Galera 2");
  await page.locator(".connections-inspector .conn-inspector-rel-button ::-p-text(Galera Host 2)").click();
  await page.waitForSelector(`${galeraGroupSel} [data-ckey="ssh:ssh-g2"]`);
  assert.ok(await page.$(`${galeraGroupSel} [data-ckey="ssh:ssh-g1"]`), "all linked SSH hosts unfold when a linked host is selected from the inspector");
  assert.equal(await page.$eval(`${galeraGroupSel} [data-ckey="ssh:ssh-g2"]`, (e) => e.getAttribute("aria-pressed")), "true");
  await page.waitForFunction(() => document.activeElement?.classList.contains("conn-inspector-name"));
  assert.equal(await page.evaluate(() => document.activeElement?.textContent.trim()), "Galera Host 2");
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector(".conn-inspector-actions"));
  assert.ok((await page.$eval(`.connections .cgrid [data-ckey='database:${cIds.g1}'] .ctile-chips`, (e) => e.textContent)).includes("Galera Host 1"));
  assert.ok((await page.$eval(`.connections .cgrid [data-ckey='database:${cIds.g3}'] .ctile-chips`, (e) => e.textContent)).includes("Address changed"));
  assert.ok((await page.$eval(`.connections .cgrid [data-ckey='database:${cIds.g5}'] .ctile-chips`, (e) => e.textContent)).includes("Needs review"));

  // Keyboard activation follows the related item, then Escape returns to its tile.
  await selectServerFromGrid(page, cIds.g2, "Galera 2");
  await page.$eval(".connections-inspector .conn-inspector-rel-button ::-p-text(Galera Host 2)", (el) => el.closest("button").focus());
  await page.keyboard.press("Enter");
  await page.waitForFunction(() => document.activeElement?.classList.contains("conn-inspector-name"));
  assert.equal(await page.evaluate(() => document.activeElement?.textContent.trim()), "Galera Host 2");
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector(".connections-inspector"));
  await page.waitForFunction(() => document.activeElement?.getAttribute("data-ckey") === "ssh:ssh-g2");
  assert.equal(await page.evaluate(() => document.activeElement?.getAttribute("data-ckey")), "ssh:ssh-g2", "Escape returns focus to the opened SSH item's tile");

  // Switch to Stack for ShopGalera: HostPlates carry server:<id> and open ServerInspector.
  await page.locator('.connections .cgrid button[aria-label="Show ShopGalera as a stack"]').click();
  await page.waitForSelector(`.connections .cstack [data-ckey='server:${cIds.g1}']`);
  assert.ok(await page.$('.connections .cstack .cstack-banner [data-action="topology-cluster-actions"]'), "Stack banner shows Cluster actions button for Galera");
  await showDetails(page, `.connections .cstack [data-ckey='server:${cIds.g1}']`);
  await page.waitForFunction(() => document.querySelector(".conn-inspector-name")?.textContent.includes("Galera 1"));
  assert.match(await page.$eval('[data-testid="conn-inspector-galera-note"]', (e) => e.textContent), /Galera node SSH settings.*no Remote management link/);
  assert.ok(await page.$('[data-testid="conn-inspector-galera-note"] [data-action="fix-galera-link"]'), "Galera-only server offers link fix button");
  // Stale Galera node access vs linked Remote management shows warning + link to open topology.
  await showDetails(page, `.connections .cstack [data-ckey='server:${cIds.g2}']`);
  await page.waitForFunction(() => document.querySelector(".conn-inspector-name")?.textContent.includes("Galera 2"));
  assert.match(await page.$eval('[data-testid="conn-inspector-galera-note"]', (e) => e.textContent), /Cluster node operations do not use them; Remote management uses Galera Host 2/);
  assert.equal(await page.$eval('[data-testid="conn-inspector-galera-note"] [data-action="fix-galera-cluster"]', (e) => e.textContent.trim()), "Open topology ShopGalera", "H5: Open topology button has no ellipsis");
  // Both-stale (endpoint edited): never claims Remote management uses the SSH connection; offers link fix.
  await showDetails(page, `.connections .cstack [data-ckey='server:${cIds.g3}']`);
  await page.waitForFunction(() => document.querySelector(".conn-inspector-name")?.textContent.includes("Galera 3"));
  const g3Note = await page.$eval('[data-testid="conn-inspector-galera-note"]', (e) => e.textContent);
  assert.doesNotMatch(g3Note, /Remote management uses/, `Both-stale note must not claim Remote management applies: ${g3Note}`);
  assert.match(g3Note, /Remote management does not apply/, `Both-stale note explains Remote management does not apply: ${g3Note}`);
  assert.ok(await page.$('[data-testid="conn-inspector-galera-note"] [data-action="fix-galera-link"]'), "Both-stale node offers link-fix button");
  assert.equal(await page.$('.conn-inspector-actions [data-action="link-ssh"]'), null, "Action bar avoids duplicating link button when link-fix renders");
  await page.locator('.connections-view-switch button[data-value="grid"]').click();
  await page.waitForSelector(".connections .cgrid [data-ckey]");

  // 9c. Disagreeing members show "Kind not read yet" and no Cluster actions button on Grid or Stack.
  await pick2("Mixed");
  await page.waitForSelector(".connections .cgrid [data-ckey='topology:Mixed']");
  assert.ok((await page.$eval(".connections .cgrid [data-ckey='topology:Mixed']", (e) => e.textContent)).includes("Kind not read yet"));
  assert.equal(await page.$('.connections .cgrid section.cgrid-group[aria-label="Topology Mixed"] [data-action="topology-cluster-actions"]'), null, "Grid hides Cluster actions for disagreeing cluster members");
  await page.locator('.connections .cgrid button[aria-label="Show Mixed as a stack"]').click();
  await page.waitForSelector(".connections .cstack .cstack-banner [data-ckey='topology:Mixed']");
  assert.equal(await page.$('.connections .cstack .cstack-banner [data-action="topology-cluster-actions"]'), null, "Stack hides Cluster actions for disagreeing cluster members");
  await page.locator('.connections-view-switch button[data-value="grid"]').click();
  await page.waitForSelector(".connections .cgrid [data-ckey]");

  // 9c2. Galera topology with one extra member with no saved identity (ProxySQL-like):
  // kind text stays "Kind not read yet", while Grid header, Stack banner and inspector offer Cluster actions.
  await pick2("GaleraProxy");
  await page.waitForSelector(".connections .cgrid [data-ckey='topology:GaleraProxy']");
  assert.equal(
    await page.$eval(".connections .cgrid [data-ckey='topology:GaleraProxy'] .cgrid-group-kind", (e) => e.textContent.trim()),
    "Kind not read yet",
    "Grid kind text stays Kind not read yet when an extra member has no saved identity",
  );
  assert.equal(
    await page.$eval('.connections .cgrid section.cgrid-group[aria-label="Topology GaleraProxy"] [data-action="topology-cluster-actions"]', (b) => b.textContent.trim()),
    "Cluster actions",
    "Grid group header shows Cluster actions for Galera with an unnamed member",
  );
  await showDetails(page, ".connections .cgrid [data-ckey='topology:GaleraProxy']");
  await page.waitForSelector('[data-testid="conn-inspector-topology-kind"]');
  assert.equal(await page.$eval('[data-testid="conn-inspector-topology-kind"]', (e) => e.textContent.trim()), "Kind not read yet");
  assert.equal(
    await page.$eval('[data-testid="conn-inspector-cluster-actions"] [data-action="topology-cluster-actions"]', (b) => b.textContent.trim()),
    "Open Cluster actions",
    "Topology inspector shows Open Cluster actions for Galera with an unnamed member",
  );
  await page.locator('.connections .cgrid button[aria-label="Show GaleraProxy as a stack"]').click();
  await page.waitForSelector(".connections .cstack .cstack-banner [data-ckey='topology:GaleraProxy']");
  assert.ok(await page.$('.connections .cstack .cstack-banner [data-action="topology-cluster-actions"]'), "Stack banner shows Cluster actions for Galera with an unnamed member");
  await page.locator('.connections-view-switch button[data-value="grid"]').click();
  await page.waitForSelector(".connections .cgrid [data-ckey]");

  // 9d. Replication topology shows Replication, Source/Replica tile roles, and no Cluster actions button on Grid or Stack.
  await pick2("Repl");
  await page.waitForSelector(".connections .cgrid [data-ckey='topology:Repl']");
  assert.ok((await page.$eval(".connections .cgrid [data-ckey='topology:Repl']", (e) => e.textContent)).includes("Replication"));
  assert.equal(await page.$eval(`.connections .cgrid [data-ckey='database:${cIds.r1}'] .ctile-role`, (e) => e.textContent.trim()), "Source");
  assert.equal(await page.$eval(`.connections .cgrid [data-ckey='database:${cIds.r2}'] .ctile-role`, (e) => e.textContent.trim()), "Replica");
  assert.equal(await page.$('.connections .cgrid section.cgrid-group[aria-label="Topology Repl"] [data-action="topology-cluster-actions"]'), null, "Grid hides Cluster actions for replication");
  await showDetails(page, `.connections .cgrid [data-ckey='database:${cIds.r2}']`);
  await page.waitForFunction(() => document.querySelector(".conn-inspector-name")?.textContent.trim() === "Repl Replica");
  assert.equal(await page.$eval('[data-testid="conn-inspector-cluster"]', (e) => e.textContent.trim()), "Replication");
  assert.equal(await page.$eval('[data-testid="conn-inspector-role"]', (e) => e.textContent.trim()), "replica");
  await page.locator('.connections .cgrid button[aria-label="Show Repl as a stack"]').click();
  await page.waitForSelector(".connections .cstack .cstack-banner [data-ckey='topology:Repl']");
  assert.equal(await page.$('.connections .cstack .cstack-banner [data-action="topology-cluster-actions"]'), null, "Stack hides Cluster actions for replication");
  await page.locator('.connections-view-switch button[data-value="grid"]').click();
  await page.waitForSelector(".connections .cgrid [data-ckey]");

  // 9e. Cluster suggestions above Grid/Stack and in Inspector open topology editor pre-filled.
  await pick2("Not in a topology");
  await page.waitForSelector('[data-testid="conn-cluster-suggestions"] [data-testid="conn-cluster-suggestion"]');
  const sugText = await page.$eval('[data-testid="conn-cluster-suggestion"]', (e) => e.textContent);
  assert.ok(sugText.includes("reported the same") && sugText.includes("Billing 1") && sugText.includes("Billing 2") && sugText.includes("Percona XtraDB Cluster (billing)"), `Grid suggestion text: ${sugText}`);
  assert.equal(
    await page.$eval('[data-testid="conn-cluster-suggestion"] [data-action="create-topology-from-cluster"]', (e) => e.getAttribute("aria-label")),
    "Create topology from this cluster: Percona XtraDB Cluster (billing)",
    "Suggestion button has cluster-specific aria-label",
  );
  assert.ok(
    (await page.$$eval('[data-testid="conn-cluster-suggestion"] bdi', (els) => els.map((e) => e.textContent.trim()))).includes("billing"),
    "Suggestion wraps cluster name in <bdi>",
  );
  // Stale Galera node removed from a topology notes it is outside a topology and renders no Open topology button.
  await selectServerFromGrid(page, cIds.g4, "Galera 4");
  assert.match(await page.$eval('[data-testid="conn-inspector-galera-note"]', (e) => e.textContent), /outside a topology/);
  assert.equal(await page.$('[data-testid="conn-inspector-galera-note"] [data-action="fix-galera-cluster"]'), null);
  await page.locator('[data-testid="conn-cluster-suggestion"] [data-action="create-topology-from-cluster"]').click();
  await page.waitForSelector("dialog.group-editor-sheet[open]");
  assert.equal(await page.$eval('dialog.group-editor-sheet input[aria-label="Topology name"]', (e) => e.value), "billing");
  const preTicked = await page.$$eval("dialog.group-editor-sheet .group-editor-item", (els) =>
    els.filter((li) => li.querySelector("input[type=checkbox]").checked).map((li) => li.dataset.profileId).sort());
  assert.deepEqual(preTicked, [cIds.u1, cIds.u2].sort(), "Suggestion banner pre-fills both cluster connections");
  await page.locator('dialog.group-editor-sheet .dialog-heading [aria-label="Close"]').click();
  await page.waitForFunction(() => !document.querySelector("dialog.group-editor-sheet[open]"));

  // Suggestions also appear above Stack when the scope contains the cluster's connections.
  await page.locator('.connections-view-switch button[data-value="stack"]').click();
  await page.waitForSelector(".connections .cstack");
  await pick2("Not in a topology");
  await page.waitForSelector('[data-testid="conn-cluster-suggestions"] [data-testid="conn-cluster-suggestion"]');
  await page.locator('.connections-view-switch button[data-value="grid"]').click();
  await page.waitForSelector(`.connections .cgrid [data-ckey='database:${cIds.u1}']`);

  // Same action from the database inspector opens the editor pre-filled too.
  await showDetails(page, `.connections .cgrid [data-ckey='database:${cIds.u1}']`);
  await page.waitForSelector('[data-testid="conn-inspector-suggestion"]');
  assert.equal(await page.$eval('[data-testid="conn-inspector-suggestion"] bdi', (e) => e.textContent.trim()), "billing", "Inspector suggestion wraps cluster name in <bdi>");
  assert.equal(await page.$eval('[data-testid="conn-inspector-cluster"] bdi', (e) => e.textContent.trim()), "billing", "Database inspector wraps cluster name in <bdi>");
  await page.locator('.connections-inspector [data-action="create-topology-from-cluster"]').click();
  await page.waitForSelector("dialog.group-editor-sheet[open]");
  assert.equal(await page.$eval('dialog.group-editor-sheet input[aria-label="Topology name"]', (e) => e.value), "billing");
  const preTicked2 = await page.$$eval("dialog.group-editor-sheet .group-editor-item", (els) =>
    els.filter((li) => li.querySelector("input[type=checkbox]").checked).map((li) => li.dataset.profileId).sort());
  assert.deepEqual(preTicked2, [cIds.u1, cIds.u2].sort(), "Inspector action pre-fills both cluster connections");
  await page.locator('dialog.group-editor-sheet .dialog-heading [aria-label="Close"]').click();
  await page.waitForFunction(() => !document.querySelector("dialog.group-editor-sheet[open]"));

  // 9f. List view: SSH Router/SSH host pills and Server connections Galera/mismatch cues.
  await showHomeList(page, "ssh");
  const rtrRowText = await page.$eval('[aria-label="SSH connections table"] [data-row-key="ssh-rtr"]', (e) => e.textContent);
  const opsRowText = await page.$eval('[aria-label="SSH connections table"] [data-row-key="ssh-ops"]', (e) => e.textContent);
  assert.ok(rtrRowText.includes("Router host"), `List SSH router row: ${rtrRowText}`);
  assert.ok(opsRowText.includes("SSH host"), `List SSH non-router row: ${opsRowText}`);
  await pick2("All connections");
  await showHomeList(page, "servers");
  await page.waitForSelector(`[aria-label="Server connections table"] [data-row-key="${cIds.g5}"]`);
  const g1RowText = await page.$eval(`[aria-label="Server connections table"] [data-row-key="${cIds.g1}"]`, (e) => e.textContent);
  const g2RowText = await page.$eval(`[aria-label="Server connections table"] [data-row-key="${cIds.g2}"]`, (e) => e.textContent);
  const g5RowText = await page.$eval(`[aria-label="Server connections table"] [data-row-key="${cIds.g5}"]`, (e) => e.textContent);
  assert.ok(g1RowText.includes("Galera node SSH"), `List Galera-only row shows pill: ${g1RowText}`);
  assert.ok(g2RowText.includes("Node access differs"), `List mismatched row shows Node access differs: ${g2RowText}`);
  assert.ok(g5RowText.includes("Needs review") && !g5RowText.includes("Address changed"), `List stale Galera-only row shows Needs review: ${g5RowText}`);

  // Right-click menus match ConnectionsInspector's source checks: Galera-only
  // records never offer Remove link and offer Link SSH instead; stale Remote
  // management links offer both Link SSH and Remove link; linked Remote records
  // offer Remove link only.
  const menuLabelsOf = async (sel) => {
    await page.locator(sel).click({ button: "right" });
    await page.waitForSelector(MENU, { visible: true });
    const labels = await page.$$eval(`${MENU} [role="menuitem"]`, (els) => els.map((e) => e.textContent.trim()));
    await page.keyboard.press("Escape");
    await page.waitForFunction((m) => !document.querySelector(m), {}, MENU);
    return labels;
  };
  const g1ServerMenu = await menuLabelsOf(`[aria-label="Server connections table"] tbody [data-row-key="${cIds.g1}"]`);
  assert.ok(g1ServerMenu.includes("Link SSH…"), `Galera-only server offers Link SSH: ${g1ServerMenu}`);
  assert.ok(!g1ServerMenu.includes("Remove link…"), `Galera-only server omits Remove link: ${g1ServerMenu}`);
  await showHomeList(page, "databases");
  const g1DbMenu = await menuLabelsOf(`#connections-table tbody [data-row-key="${cIds.g1}"]`);
  assert.ok(g1DbMenu.includes("Link SSH…"), `Galera-only database offers Link SSH: ${g1DbMenu}`);
  assert.ok(!g1DbMenu.includes("Remove link…"), `Galera-only database omits Remove link: ${g1DbMenu}`);
  await showHomeList(page, "servers");
  const g2ServerMenu = await menuLabelsOf(`[aria-label="Server connections table"] tbody [data-row-key="${cIds.g2}"]`);
  assert.ok(g2ServerMenu.includes("Remove link…") && !g2ServerMenu.includes("Link SSH…"), `Remote-linked server offers Remove link only: ${g2ServerMenu}`);
  const g3ServerMenu = await menuLabelsOf(`[aria-label="Server connections table"] tbody [data-row-key="${cIds.g3}"]`);
  assert.ok(g3ServerMenu.includes("Link SSH…") && g3ServerMenu.includes("Remove link…"), `Stale Remote server offers both Link SSH and Remove link: ${g3ServerMenu}`);

  // 9g. Out-of-order / superseded remoteAccessList reply is aborted and never overwrites newer state.
  let firstReq = null;
  let firstAborted = false;
  let listCalls = 0;
  const onReqFailed = (req) => {
    if (req === firstReq && req.failure()?.errorText === "net::ERR_ABORTED") firstAborted = true;
  };
  page.on("requestfailed", onReqFailed);
  remoteListHandler = (_body, req) => {
    listCalls += 1;
    if (listCalls === 1) {
      firstReq = req;
      return null;
    }
    return {
      status: 200,
      body: {
        links: [{ profile_id: cIds.g1, ssh_connection_id: "ssh-g1", unit: "mariadb.service", state: "linked" }],
        galera_nodes: [{ profile_id: cIds.g1, ssh_connection_id: "ssh-g1", state: "linked" }],
      },
    };
  };
  const saveQuickProfile = async (name, host) => {
    await showHomeList(page, "databases");
    await page.locator(".connections button ::-p-text(Add connection)").click();
    await page.waitForSelector("#connection-form-title");
    await page.waitForFunction(() => document.activeElement?.closest(".connection-fields label.field")?.textContent.startsWith("Connection name"));
    await page.keyboard.type(name);
    const hostInput = await page.evaluateHandle(() => [...document.querySelectorAll(".connection-panel label.field")].find((l) => l.firstChild?.textContent?.trim() === "Host").querySelector("input"));
    await hostInput.type(host);
    await page.locator(".connection-panel button ::-p-text(Save connection)").click();
    await page.waitForFunction((n) => [...document.querySelectorAll("#connections-table [data-row-key]")].some((r) => r.textContent.includes(n)), {}, name);
    await page.keyboard.press("Escape");
    await page.waitForFunction(() => !document.querySelector("#connection-form-title"));
  };
  await saveQuickProfile("Race check 1", "race1.example");
  for (let i = 0; i < 100 && listCalls < 1; i += 1) await new Promise((r) => setTimeout(r, 50));
  assert.ok(listCalls >= 1, "first remoteAccessList request was issued");
  if (listCalls < 2) {
    await saveQuickProfile("Race check 2", "race2.example");
  }
  assert.ok(listCalls >= 2, "a newer remoteAccessList request superseded the first");
  await showHomeList(page, "servers");
  await page.waitForFunction(
    (id) => {
      const row = document.querySelector(`[aria-label="Server connections table"] [data-row-key="${id}"]`);
      return Boolean(row && row.textContent.includes("mariadb.service") && row.textContent.includes("Linked"));
    },
    {},
    cIds.g1,
  );
  await firstReq.respond({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({ links: [], galera_nodes: [{ profile_id: cIds.g1, ssh_connection_id: "ssh-g1", state: "stale" }] }),
  }).catch(() => {});
  await new Promise((r) => setTimeout(r, 150));
  assert.equal(firstAborted, true, "superseded remoteAccessList fetch was cancelled via AbortSignal");
  const afterStale = await page.$eval(`[aria-label="Server connections table"] [data-row-key="${cIds.g1}"]`, (e) => e.textContent);
  assert.ok(afterStale.includes("mariadb.service") && afterStale.includes("Linked"), `Stale remoteAccessList reply must not overwrite newer state: ${afterStale}`);
  page.off("requestfailed", onReqFailed);
  remoteListHandler = null;

  assert.deepEqual(h2.errors, []);
  console.log("Connections hub browser checks passed.");
} finally {
  await h2.close();
}

// 10. Connections area remote management actions (ServerInspector, TopologyInspector
// Cluster actions navigation to the Topology place, RemoteSettings revision refresh
// after Check, metadata-only no-request-on-open, and 1440/720 light/dark layout
// screenshots under the temporary directory).
const remoteSeed = `from myflames.workspace_store import WorkspaceStore
import json, sys
s = WorkspaceStore(sys.argv[1]); ids = {}
def add(key, name, host, group, read_only=False, identity=None):
    p = s.save('profile', dict(name=name, host=host, port=3306, user='dba', database='shop', ssl_mode='REQUIRED', type='production', read_only=read_only, group=group))
    if identity:
        s.record_topology_identity(p['id'], identity)
    ids[key] = p['id']

add('g1', 'Galera 1', 'g1.example', 'GaleraProd', False, {
    'server_uuid': '30000000-0000-4000-8000-000000000001', 'cluster_kind': 'galera', 'wsrep_cluster_uuid': '40000000-0000-4000-8000-000000000001', 'cluster_name': 'shop'})
add('g2', 'Galera 2', 'g2.example', 'GaleraProd', False, {
    'server_uuid': '30000000-0000-4000-8000-000000000002', 'cluster_kind': 'galera', 'wsrep_cluster_uuid': '40000000-0000-4000-8000-000000000001', 'cluster_name': 'shop'})
add('g3', 'Galera 3', 'g3.example', 'GaleraProd', False, {
    'server_uuid': '30000000-0000-4000-8000-000000000003', 'cluster_kind': 'galera', 'wsrep_cluster_uuid': '40000000-0000-4000-8000-000000000001', 'cluster_name': 'shop'})
add('ic1', 'IC Primary', 'ic1.example', 'IcProd', False, {
    'server_uuid': '30000000-0000-4000-8000-000000000004', 'cluster_kind': 'innodb_cluster', 'cluster_id': 'ic-prod', 'gr_group_name': '40000000-0000-4000-8000-000000000002',
    'cluster_name': 'icprod', 'member_role': 'primary'})
add('ic2', 'IC Secondary', 'ic2.example', 'IcProd', True, {
    'server_uuid': '30000000-0000-4000-8000-000000000005', 'cluster_kind': 'innodb_cluster', 'cluster_id': 'ic-prod', 'gr_group_name': '40000000-0000-4000-8000-000000000002',
    'cluster_name': 'icprod', 'member_role': 'secondary'})
add('b1', 'Bidi 1', 'b1.example', 'BdiProd', False, {
    'server_uuid': '30000000-0000-4000-8000-000000000006', 'cluster_kind': 'galera', 'wsrep_cluster_uuid': '40000000-0000-4000-8000-000000000003', 'cluster_name': 'west-\\u05e9\\u05dc\\u05d5\\u05dd'})
add('b2', 'Bidi 2', 'b2.example', 'BdiProd', False, {
    'server_uuid': '30000000-0000-4000-8000-000000000007', 'cluster_kind': 'galera', 'wsrep_cluster_uuid': '40000000-0000-4000-8000-000000000003', 'cluster_name': 'west-\\u05e9\\u05dc\\u05d5\\u05dd'})
add('b3', 'Bidi Proxy', 'b3.example', 'BdiProd', False, None)
add('b4', 'Bidi 4', 'b4.example', 'BdiKind', False, {
    'server_uuid': '30000000-0000-4000-8000-000000000009', 'cluster_kind': 'galera', 'wsrep_cluster_uuid': '40000000-0000-4000-8000-000000000004', 'cluster_name': 'west-\\u05e9\\u05dc\\u05d5\\u05dd'})
add('b5', 'Bidi 5', 'b5.example', 'BdiKind', False, {
    'server_uuid': '30000000-0000-4000-8000-00000000000a', 'cluster_kind': 'galera', 'wsrep_cluster_uuid': '40000000-0000-4000-8000-000000000004', 'cluster_name': 'west-\\u05e9\\u05dc\\u05d5\\u05dd'})
add('stale', 'Stale DB', 'stale.example', '', False, None)
add('miss', 'Missing SSH DB', 'miss.example', '', False, None)
print(json.dumps(ids))`;

const remoteSsh = [
  { id: "ssh-g1", name: "Galera Host 1", host: "g1.example", port: 22, user: "ops", auth: "agent", key_path: "", has_secret: false, remote_dir: "", local_dir: "", updated: "2026-12-08T00:00:00Z", group: "GaleraProd" },
  { id: "ssh-g2", name: "Galera Host 2", host: "g2.example", port: 22, user: "ops", auth: "agent", key_path: "", has_secret: false, remote_dir: "", local_dir: "", updated: "2026-12-08T00:00:00Z", group: "GaleraProd" },
  { id: "ssh-g3", name: "Galera Host 3", host: "g3.example", port: 22, user: "ops", auth: "agent", key_path: "", has_secret: false, remote_dir: "", local_dir: "", updated: "2026-12-08T00:00:00Z", group: "GaleraProd" },
  { id: "ssh-ic1", name: "IC Host 1", host: "ic1.example", port: 22, user: "ops", auth: "agent", key_path: "", has_secret: false, remote_dir: "", local_dir: "", updated: "2026-12-08T00:00:00Z", group: "IcProd" },
  { id: "ssh-ic2", name: "IC Host 2", host: "ic2.example", port: 22, user: "ops", auth: "agent", key_path: "", has_secret: false, remote_dir: "", local_dir: "", updated: "2026-12-08T00:00:00Z", group: "IcProd" },
  { id: "ssh-stale", name: "Stale Host", host: "stale.example", port: 22, user: "ops", auth: "agent", key_path: "", has_secret: false, remote_dir: "", local_dir: "", updated: "2026-12-08T00:00:00Z", group: "" },
];

let rIds = {};
const rRevisions = new Map();
const rCalls = { check: [], plan: [], run: [], revoke: [], accessSave: [], connect: [] };
let planRefusalNext = null;
let connectDelay = 0;
// Which member a group open reply makes active (index into its members).
let connectActiveIndex = 0;

function makeCheckReport(profileId, unit = "mariadb.service") {
  const nextRev = (rRevisions.get(profileId) || 1) + 1;
  rRevisions.set(profileId, nextRev);
  return {
    schema: "remote-service-1.1",
    profile_id: profileId,
    revision: nextRev,
    read_at: "2026-12-08T21:10:00+00:00",
    ssh: { id: "ssh-g1", name: "Galera Host 1", target: "ops@g1.example", host_key: "trusted" },
    unit,
    units: [{ unit, load_state: "loaded", active_state: "active" }],
    service: {
      unit,
      load_state: "loaded",
      active_state: "active",
      sub_state: "running",
      main_pid: 412,
      started_at: "2026-12-08T19:00:00+00:00",
      restarts: 1,
      fragment_path: `/usr/lib/systemd/system/${unit}`,
      timeout_stop_s: 90,
      timeout_start_s: 90,
    },
    proof: {
      status: "proved",
      detail: "The process ID and service start time identify the SQL server on this host.",
      checks: [
        { id: "pid", ok: true, detail: "PID 412 (performance_schema); service MainPID 412." },
        { id: "start_time", ok: true, detail: "Service start matches SQL Uptime." },
        { id: "hostname", ok: true, detail: "SSH /etc/hostname matches SQL @@hostname." },
      ],
    },
    sudo: {
      status: "ok",
      detail: `ops can run systemctl restart ${unit} through sudo without a password on this host.`,
      sudoers_line: `ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart ${unit}, /usr/bin/systemctl start ${unit}, /usr/bin/systemctl stop ${unit}, /usr/bin/systemctl start --no-block ${unit}`,
    },
    systemd: true,
    state: "ready",
    reason: null,
    notes: [],
  };
}

function makeRemotePlan(body) {
  const action = body.action;
  const profileId = body.profile_id;
  const unit = "mariadb.service";
  const profileName = Object.entries(rIds).find(([, v]) => v === profileId)?.[0] === "g1" ? "Galera 1" : profileId;
  const cmdStr = action === "service_start"
    ? `sudo -n -- systemctl start ${unit}`
    : action === "service_stop"
      ? `sudo -n -- systemctl stop ${unit}`
      : `sudo -n -- systemctl restart ${unit}`;
  return {
    schema: "remote-action-plan-1.0",
    action,
    label: "Restart service",
    danger: true,
    profile_id: profileId,
    profile_name: profileName,
    unit,
    ssh_target: "ops@g1.example:22",
    host_key_fingerprint: "SHA256:ConnectionsHubTestFingerprint",
    runs_as: "root via sudo -n",
    commands: [{ profile_id: profileId, profile_name: profileName, unit, argv: cmdStr.split(" "), command: cmdStr }],
    proof: {
      mode: "live",
      status: "proved",
      detail: "Same-server proof matched.",
      main_pid: 412,
      started_at: "2026-12-08T19:00:00+00:00",
      fragment_path: `/usr/lib/systemd/system/${unit}`,
      timeout_stop_s: 90,
      timeout_start_s: 90,
    },
    sudo: {
      status: "ok",
      verb: "restart",
      detail: "Passwordless sudo verified.",
      sudoers_line: `ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart ${unit}`,
      matched_command: `/usr/bin/systemctl restart ${unit}`,
    },
    cluster_impact: null,
    warnings: [],
    typed_guard: profileName,
    progress_id: "c".repeat(32),
    review_token: `tok-hub-${rCalls.plan.length}`,
    expires_in: 300,
    policy: {
      action: "confirm",
      kind: "risky",
      connection_type: "production",
      read_only: false,
      title: "Production",
      text: "Type the name to confirm.",
    },
  };
}

const remoteExtra = {
  "/api/connect": (body) => {
    rCalls.connect.push(body);
    const isIc = body.group_name === "IcProd";
    const isBdi = body.group_name === "BdiProd" || body.group_name === "BdiKind";
    const members = body.group_name === "BdiKind"
      ? [
          { profile_id: rIds.b4, profile_name: "Bidi 4", host: "b4.example", port: 3306, safety: { type: "production", read_only: false }, server_uuid: "30000000-0000-4000-8000-000000000009", role: "node", state: "Synced", reachable: true },
          { profile_id: rIds.b5, profile_name: "Bidi 5", host: "b5.example", port: 3306, safety: { type: "production", read_only: false }, server_uuid: "30000000-0000-4000-8000-00000000000a", role: "node", state: "Synced", reachable: true },
        ]
      : isBdi
      ? [
          { profile_id: rIds.b1, profile_name: "Bidi 1", host: "b1.example", port: 3306, safety: { type: "production", read_only: false }, server_uuid: "30000000-0000-4000-8000-000000000006", role: "node", state: "Synced", reachable: true },
          { profile_id: rIds.b2, profile_name: "Bidi 2", host: "b2.example", port: 3306, safety: { type: "production", read_only: false }, server_uuid: "30000000-0000-4000-8000-000000000007", role: "node", state: "Synced", reachable: true },
          { profile_id: rIds.b3, profile_name: "Bidi Proxy", host: "b3.example", port: 3306, safety: { type: "production", read_only: false }, server_uuid: "30000000-0000-4000-8000-000000000008", role: "proxy", state: "ONLINE", reachable: true },
        ]
      : isIc
      ? [
          { profile_id: rIds.ic1, profile_name: "IC Primary", host: "ic1.example", port: 3306, safety: { type: "production", read_only: false }, server_uuid: "30000000-0000-4000-8000-000000000004", role: "primary", state: "ONLINE", reachable: true },
          { profile_id: rIds.ic2, profile_name: "IC Secondary", host: "ic2.example", port: 3306, safety: { type: "production", read_only: true }, server_uuid: "30000000-0000-4000-8000-000000000005", role: "secondary", state: "ONLINE", reachable: true },
        ]
      : [
          { profile_id: rIds.g1, profile_name: "Galera 1", host: "g1.example", port: 3306, safety: { type: "production", read_only: false }, server_uuid: "30000000-0000-4000-8000-000000000001", role: "node", state: "Synced", reachable: true },
          { profile_id: rIds.g2, profile_name: "Galera 2", host: "g2.example", port: 3306, safety: { type: "production", read_only: false }, server_uuid: "30000000-0000-4000-8000-000000000002", role: "node", state: "Synced", reachable: true },
          { profile_id: rIds.g3, profile_name: "Galera 3", host: "g3.example", port: 3306, safety: { type: "production", read_only: false }, server_uuid: "30000000-0000-4000-8000-000000000003", role: "node", state: "Synced", reachable: true },
        ];
    return {
      status: 200,
      delay: connectDelay,
      body: {
        version: isIc ? "8.4.3" : "11.4.4-MariaDB",
        engine: isIc ? "mysql" : "mariadb",
        group_connection: {
          group_name: body.group_name,
          effective_safety: { type: "production", read_only: false },
          active_member_profile_id: (members[connectActiveIndex] || members[0]).profile_id,
          primary_profile_id: isIc ? members[0].profile_id : null,
          members,
        },
      },
    };
  },
  "/api/ssh/connections/list": () => ({ status: 200, body: { connections: remoteSsh, known_hosts_file: "" } }),
  "/api/remote/access/list": () => ({
    status: 200,
    body: {
      links: rIds.g1
        ? [
            { profile_id: rIds.g1, ssh_connection_id: "ssh-g1", unit: "mariadb.service", state: "linked" },
            { profile_id: rIds.g2, ssh_connection_id: "ssh-g2", unit: "mariadb.service", state: "linked" },
            { profile_id: rIds.g3, ssh_connection_id: "ssh-g3", unit: "mariadb.service", state: "linked" },
            { profile_id: rIds.ic1, ssh_connection_id: "ssh-ic1", unit: "mysql.service", state: "linked" },
            { profile_id: rIds.ic2, ssh_connection_id: "ssh-ic2", unit: "mysql.service", state: "linked" },
            { profile_id: rIds.stale, ssh_connection_id: "ssh-stale", unit: "mysql.service", state: "stale" },
            { profile_id: rIds.miss, ssh_connection_id: "ssh-deleted", unit: "mysql.service", state: "missing" },
          ]
        : [],
      galera_nodes: [],
    },
  }),
  "/api/remote/access/get": (body) => {
    const rev = rRevisions.get(body.profile_id) || 1;
    rRevisions.set(body.profile_id, rev);
    return {
      status: 200,
      body: {
        access: {
          profile_id: body.profile_id,
          ssh_connection_id: "ssh-g1",
          ssh_name: "Galera Host 1",
          unit: "mariadb.service",
          revision: rev,
          valid: true,
        },
        suggestions: [],
      },
    };
  },
  "/api/remote/access/save": (body) => {
    rCalls.accessSave.push(body);
    const current = rRevisions.get(body.profile_id) || 1;
    if (body.expect_revision !== current) {
      return {
        status: 409,
        body: { error: "The remote management link changed elsewhere.", code: "revision_changed" },
      };
    }
    const next = current + 1;
    rRevisions.set(body.profile_id, next);
    return {
      status: 200,
      body: {
        access: {
          profile_id: body.profile_id,
          ssh_connection_id: body.ssh_connection_id,
          ssh_name: "Galera Host 1",
          unit: body.unit,
          revision: next,
          valid: true,
        },
      },
    };
  },
  "/api/remote/check": (body) => {
    assert.deepEqual(Object.keys(body).sort(), ["profile_id"]);
    rCalls.check.push(body);
    return { status: 200, body: makeCheckReport(body.profile_id) };
  },
  "/api/remote/action/plan": (body) => {
    assert.deepEqual(Object.keys(body).sort(), ["action", "connection", "options", "profile_id"]);
    rCalls.plan.push(body);
    if (planRefusalNext) {
      const refusal = planRefusalNext;
      planRefusalNext = null;
      return { status: 400, body: refusal };
    }
    return { status: 200, body: makeRemotePlan(body) };
  },
  "/api/remote/action/run": (body) => {
    assert.deepEqual(Object.keys(body).sort(), ["action", "connection", "options", "profile_id", "progress_id", "review_token", "typed"]);
    rCalls.run.push(body);
    const afterReport = makeCheckReport(body.profile_id);
    afterReport.service.main_pid = 918;
    return {
      status: 200,
      body: {
        schema: "remote-action-result-1.0",
        action: body.action,
        status: "done",
        outcome: "ok",
        message: "Restarted mariadb.service and re-proved.",
        audit_id: "hub-audit-1",
        progress_id: body.progress_id,
        steps: [
          {
            profile_id: body.profile_id,
            unit: "mariadb.service",
            command: "sudo -n -- systemctl restart mariadb.service",
            exit_code: 0,
            outcome: "ok",
            output: "",
            truncated: false,
            reason: null,
            verification: {
              state: "verified",
              active_state: "active",
              sub_state: "running",
              main_pid: 918,
              started_at: "2026-12-08T21:11:00+00:00",
              sql_answered: true,
              proof_status: "proved",
            },
          },
        ],
        after_report: afterReport,
      },
    };
  },
  "/api/remote/action/cancel": () => ({ status: 200, body: { cancelled: true } }),
  "/api/remote/action/acknowledge": () => ({ status: 200, body: { acknowledged: true, audit_id: "ack-1" } }),
  "/api/review/revoke": (body) => {
    rCalls.revoke.push(body);
    return { status: 200, body: { revoked: true } };
  },
  "/api/live/action/progress": () => ({ status: 200, body: { phase: "sending", states: ["sent"], elapsed_s: 1 } }),
};

// Select a server connection via Stack's HostPlate and wait for its inspector.
const selectServer3 = async (page, id, name) => {
  await showDetails(page, `.connections .cstack [data-ckey='server:${id}']`);
  await page.waitForFunction((n) => (document.querySelector(".connections-inspector")?.textContent || "").includes(n), {}, name);
  await page.waitForSelector('[data-testid="conn-inspector-service-actions"]');
};
const h3 = await open("/api/unused-connections-hub-remote", "connections-hub-remote", remoteExtra, {
  seed: remoteSeed,
  connectionsView: null,
});
try {
  const { page } = h3;
  rIds = h3.seeded;
  await page.reload({ waitUntil: "networkidle0" });
  await page.waitForSelector(".connections .cgrid [data-ckey]");
  await fs.mkdir(RMUICN_SHOTS_DIR, { recursive: true });

  const pick3 = async (label) => {
    const value = await page.$$eval(".connections-filter select option", (os, l) => os.find((o) => o.textContent.startsWith(l + " ("))?.value, label);
    assert.ok(value, `scope option ${label}`);
    await page.select(".connections-filter select", value);
  };

  // 10a. Metadata-only on open and selection: select topologies and servers, assert zero check/plan/run/connect calls.
  await pick3("GaleraProd");
  await page.waitForSelector(".connections .cgrid [data-ckey='topology:GaleraProd']");
  await showDetails(page, ".connections .cgrid [data-ckey='topology:GaleraProd']");
  await page.waitForSelector('[data-testid="conn-inspector-cluster-actions"]');
  await selectServerFromGrid(page, rIds.g1, "Galera 1");
  await page.waitForSelector('[data-testid="conn-inspector-service-actions"]');
  await pause(120);
  assert.equal(rCalls.check.length, 0, "zero /api/remote/check on open and selection");
  assert.equal(rCalls.plan.length, 0, "zero /api/remote/action/plan on open and selection");
  assert.equal(rCalls.run.length, 0, "zero /api/remote/action/run on open and selection");
  assert.equal(rCalls.connect.length, 0, "zero /api/connect on open and selection");

  // 10b. ServerInspector gating: stale, missing, and Read-only profiles disable buttons with WhyDisabled on click.
  await page.locator('.connections-view-switch button[data-value="stack"]').click();
  await page.waitForSelector(".connections .cstack");
  await pick3("Not in a topology");
  await page.waitForSelector(`.connections .cstack [data-ckey='server:${rIds.stale}']`);
  await selectServer3(page, rIds.stale, "Stale DB");
  const staleButtons = await page.$$eval('[data-testid="conn-inspector-service-actions"] .review-actions button', (els) =>
    els.map((e) => ({ text: e.textContent.trim(), disabled: e.disabled, ariaDisabled: e.getAttribute("aria-disabled") })));
  assert.deepEqual(staleButtons, [
    { text: "Check service", disabled: false, ariaDisabled: "true" },
    { text: "Restart…", disabled: false, ariaDisabled: "true" },
    { text: "Stop…", disabled: false, ariaDisabled: "true" },
    { text: "Start…", disabled: false, ariaDisabled: "true" },
  ]);
  await page.locator('[data-testid="conn-inspector-service-actions"] button ::-p-text(Restart…)').click();
  await page.waitForSelector(".why-disabled:popover-open", { visible: true });
  assert.match(await page.$eval(".why-disabled:popover-open", (e) => e.textContent), /stale/i);
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector(".why-disabled:popover-open"));

  await selectServer3(page, rIds.miss, "Missing SSH DB");
  await page.locator('[data-testid="conn-inspector-service-actions"] button ::-p-text(Check service)').click();
  await page.waitForSelector(".why-disabled:popover-open", { visible: true });
  assert.match(await page.$eval(".why-disabled:popover-open", (e) => e.textContent), /deleted/i);
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector(".why-disabled:popover-open"));

  await pick3("IcProd");
  await page.waitForSelector(`.connections .cstack [data-ckey='server:${rIds.ic2}']`);
  await selectServer3(page, rIds.ic2, "IC Secondary");
  const roButtons = await page.$$eval('[data-testid="conn-inspector-service-actions"] .review-actions button', (els) =>
    els.map((e) => ({ text: e.textContent.trim(), ariaDisabled: e.getAttribute("aria-disabled") })));
  assert.deepEqual(roButtons, [
    { text: "Check service", ariaDisabled: "false" },
    { text: "Restart…", ariaDisabled: "true" },
    { text: "Stop…", ariaDisabled: "true" },
    { text: "Start…", ariaDisabled: "true" },
  ]);
  await page.locator('[data-testid="conn-inspector-service-actions"] button ::-p-text(Restart…)').click();
  await page.waitForSelector(".why-disabled:popover-open", { visible: true });
  assert.match(await page.$eval(".why-disabled:popover-open", (e) => e.textContent), /Read-only/);
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector(".why-disabled:popover-open"));
  assert.equal(rCalls.check.length, 0, "clicking disabled buttons sent no check");
  assert.equal(rCalls.plan.length, 0, "clicking disabled buttons sent no plan");

  // 10c. ServerInspector valid writable link: Check service, refusal with sudoers_line, and Restart… sheet + revision bump.
  await pick3("GaleraProd");
  await page.waitForSelector(`.connections .cstack [data-ckey='server:${rIds.g1}']`);
  await selectServer3(page, rIds.g1, "Galera 1");

  await page.locator('[data-testid="conn-inspector-service-actions"] button ::-p-text(Check service)').click();
  await page.waitForSelector('[data-testid="conn-inspector-check-result"][data-check-state="ready"]', { visible: true });
  assert.equal(rCalls.check.length, 1);
  assert.equal(rCalls.check[0].profile_id, rIds.g1);
  assert.equal(
    await page.$eval('[data-testid="conn-inspector-service-actions"]', (e) => e.getAttribute("data-remote-revision")),
    "2",
    "Check service updates stored revision from response",
  );
  assert.equal((await page.$eval(".connections-inspector", (e) => e.textContent)).includes("\u2014"), false, "no em dashes in ServerInspector");

  // Capture ServerInspector screenshots at 1440 and 720 px, light and dark.
  await layoutMatrix(page, RMUICN_SHOTS_DIR, "connections-server-inspector", { frame: ".connections-inspector" });
  await page.setViewport({ width: 1440, height: 1000 });
  await page.evaluate(() => { document.documentElement.dataset.theme = "light"; });

  // Refusal on Stop… shows error + fix + copyable sudoers_line inline.
  planRefusalNext = {
    error: "ops cannot run systemctl stop mariadb.service through sudo without a password on this host.",
    code: "sudo_denied",
    fix: "Add this sudoers entry on g1.example and retry.",
    sudoers_line: "ops ALL=(root) NOPASSWD: /usr/bin/systemctl stop mariadb.service",
  };
  await page.locator('[data-testid="conn-inspector-service-actions"] button ::-p-text(Stop…)').click();
  await page.waitForSelector('[data-testid="conn-inspector-refusal"][data-error-code="sudo_denied"]', { visible: true });
  assert.match(await page.$eval('[data-testid="conn-inspector-refusal"] .ops-pre code', (e) => e.textContent), /systemctl stop mariadb\.service/);

  // Cancel in RemoteActionSheet revokes the unused review token and sends no run.
  await page.locator('[data-testid="conn-inspector-service-actions"] button ::-p-text(Start…)').click();
  const sheetSel = "dialog.remote-action-sheet[open]";
  await page.waitForSelector(sheetSel, { visible: true });
  assert.equal(rCalls.plan.at(-1).action, "service_start");
  const cancelToken = `tok-hub-${rCalls.plan.length}`;
  const runsBeforeHubCancel = rCalls.run.length;
  await page.locator(`${sheetSel} .sheet-buttons button ::-p-text(Cancel)`).click();
  await page.waitForFunction((s) => !document.querySelector(s), {}, sheetSel);
  for (let i = 0; i < 50 && !rCalls.revoke.some((b) => b.review_token === cancelToken); i += 1) await pause(20);
  assert.ok(rCalls.revoke.some((b) => b.review_token === cancelToken), "Cancel in ServerInspector sheet revokes the unused review token");
  assert.equal(rCalls.run.length, runsBeforeHubCancel, "Cancel in ServerInspector sheet sends no run");

  // Plan + execute Restart… through shared RemoteActionSheet; after_report bumps revision to 3.
  await page.locator('[data-testid="conn-inspector-service-actions"] button ::-p-text(Restart…)').click();
  await page.waitForSelector(sheetSel, { visible: true });
  assert.equal(rCalls.plan.at(-1).action, "service_restart");
  assert.equal(rCalls.plan.at(-1).profile_id, rIds.g1);
  await page.type(`${sheetSel} .action-typed input`, "Galera 1");
  await page.click(`${sheetSel} .sheet-buttons button.danger-solid`);
  await page.waitForSelector(`${sheetSel} .action-outcome[data-status="done"]`, { visible: true });
  await page.locator(`${sheetSel} .sheet-buttons button ::-p-text(Close)`).click();
  await page.waitForFunction((s) => !document.querySelector(s), {}, sheetSel);
  await page.waitForSelector('[data-testid="conn-inspector-outcome"][data-action-status="done"]', { visible: true });
  assert.equal(
    await page.$eval('[data-testid="conn-inspector-service-actions"]', (e) => e.getAttribute("data-remote-revision")),
    "3",
    "action completion updates stored revision from after_report",
  );

  // 10d. TopologyInspector (Galera): shows Open Cluster actions button and hint, sends zero check/plan/run;
  // clicking on a topology not in use opens the group and lands on Topology > Cluster actions;
  // clicking again while already in use opens the tab with no new group open request.
  await page.locator('.connections-view-switch button[data-value="grid"]').click();
  await page.waitForSelector(".connections .cgrid [data-ckey='topology:GaleraProd']");
  // Use topology (an explicit open on Home) sends the plain open: only Cluster
  // actions asks to open a topology whose members do not answer.
  // The Grid scope is GaleraProd here: show IcProd for this step, then
  // restore the scope 10d expects.
  await pick3("IcProd");
  const icGroupSel = '.connections .cgrid section.cgrid-group[aria-label="Topology IcProd"]';
  await page.waitForSelector(icGroupSel, { visible: true });
  const connectsBeforeUse = rCalls.connect.length;
  await page.locator(`${icGroupSel} .cgrid-group-actions button::-p-text(Use topology)`).click();
  for (let i = 0; i < 100 && rCalls.connect.length === connectsBeforeUse; i += 1) await pause(20);
  assert.equal(rCalls.connect.length, connectsBeforeUse + 1, "Use topology sends one group open request");
  assert.deepEqual(rCalls.connect.at(-1), { group_name: "IcProd", probe_members: true }, "Use topology never sends allow_unreachable");
  await page.waitForSelector(`${icGroupSel}.is-topology-in-use`);
  await pick3("All connections");
  await page.waitForSelector(".connections .cgrid [data-ckey='topology:GaleraProd']", { visible: true });
  await assertInUseBarScrolls(page);
  await pick3("GaleraProd");
  await page.waitForSelector(".connections .cgrid [data-ckey='topology:GaleraProd']", { visible: true });
  const checksBefore10d = rCalls.check.length;
  const plansBefore10d = rCalls.plan.length;
  const runsBefore10d = rCalls.run.length;
  const connectsBefore10d = rCalls.connect.length;

  await showDetails(page, ".connections .cgrid [data-ckey='topology:GaleraProd']");
  await page.waitForSelector('[data-testid="conn-inspector-cluster-actions"]');
  assert.equal(await page.$(".connections-inspector .review-actions"), null, "TopologyInspector lists no inline command buttons");
  assert.equal(await page.$(".connections-inspector [data-member-actions]"), null, "TopologyInspector lists no per-member command buttons");
  assert.equal(
    await page.$eval('[data-testid="conn-inspector-cluster-actions"] [data-action="topology-cluster-actions"]', (b) => b.textContent.trim()),
    "Open Cluster actions",
  );
  const galHintNotActive = await page.$eval('[data-testid="conn-inspector-cluster-actions"] .hint', (e) => e.textContent.trim());
  assert.match(galHintNotActive, /Service commands, rolling restarts and recovery run from the Topology place.*This uses the topology first\./);
  assert.equal((await page.$eval(".connections-inspector", (e) => e.textContent)).includes("\u2014"), false, "no em dashes in Galera TopologyInspector");

  await layoutMatrix(page, RMUICN_SHOTS_DIR, "connections-topology-galera", { frame: ".connections-inspector" });
  await page.setViewport({ width: 1440, height: 1000 });
  await page.evaluate(() => { document.documentElement.dataset.theme = "light"; });

  assert.equal(rCalls.check.length, checksBefore10d, "selecting Galera topology sends no check");
  assert.equal(rCalls.plan.length, plansBefore10d, "selecting Galera topology sends no plan");
  assert.equal(rCalls.run.length, runsBefore10d, "selecting Galera topology sends no run");

  // Click Open Cluster actions when GaleraProd is not in use -> sends POST /api/connect and opens Topology > Cluster actions.
  await page.locator('[data-testid="conn-inspector-cluster-actions"] [data-action="topology-cluster-actions"]').click();
  await page.waitForSelector('.topology-place [data-testid="topology-cluster-actions"]', { visible: true });
  assert.equal(
    await page.$eval('.topology-place .segmented[aria-label="Topology sections"] button[data-value="actions"]', (b) => b.getAttribute("aria-pressed")),
    "true",
    "Topology place lands with Cluster actions tab selected",
  );
  assert.equal(rCalls.connect.length, connectsBefore10d + 1, "not-in-use topology sends one group open request");
  assert.deepEqual(rCalls.connect.at(-1), { group_name: "GaleraProd", probe_members: true, allow_unreachable: true });
  assert.equal(rCalls.check.length, checksBefore10d, "opening Cluster actions sends no check");
  assert.equal(rCalls.plan.length, plansBefore10d, "opening Cluster actions sends no plan");
  assert.equal(rCalls.run.length, runsBefore10d, "opening Cluster actions sends no run");

  // Return to Home: GaleraProd is now already in use -> hint drops "uses the topology first" and clicking sends no new /api/connect.
  await page.click('.main-nav button[data-place="home"]');
  await page.waitForSelector(".connections .cgrid [data-ckey='topology:GaleraProd']", { visible: true });
  await showDetails(page, ".connections .cgrid [data-ckey='topology:GaleraProd']");
  await page.waitForSelector('[data-testid="conn-inspector-cluster-actions"]', { visible: true });
  const galHintActive = await page.$eval('[data-testid="conn-inspector-cluster-actions"] .hint', (e) => e.textContent.trim());
  assert.equal(galHintActive, "Service commands, rolling restarts and recovery run from the Topology place.");
  const connectsAlreadyInUse = rCalls.connect.length;
  await page.locator('[data-testid="conn-inspector-cluster-actions"] [data-action="topology-cluster-actions"]').click();
  await page.waitForSelector('.topology-place [data-testid="topology-cluster-actions"]', { visible: true });
  assert.equal(
    await page.$eval('.topology-place .segmented[aria-label="Topology sections"] button[data-value="actions"]', (b) => b.getAttribute("aria-pressed")),
    "true",
  );
  assert.equal(rCalls.connect.length, connectsAlreadyInUse, "already-in-use topology opens Cluster actions with no new group open request");
  assert.equal(await page.$eval('.topology-place [data-testid="topology-cluster-actions"] .tca-kind bdi', (e) => e.tagName), "BDI", "Cluster actions header: the cluster name is in a <bdi>");
  assert.equal(await page.$eval('.topology-place [data-testid="topology-cluster-actions"] .tca-kind', (e) => [...e.childNodes].filter((n) => n.nodeType === 3).some((n) => n.textContent.includes(e.querySelector("bdi").textContent))), false, "Cluster actions header: the cluster name is not a direct text child");
  assert.equal(rCalls.check.length, checksBefore10d);
  assert.equal(rCalls.plan.length, plansBefore10d);
  assert.equal(rCalls.run.length, runsBefore10d);

  // 10e. TopologyInspector (InnoDB Cluster): shows Open Cluster actions button, sends zero check/plan/run, and opens Topology > Cluster actions.
  await page.click('.main-nav button[data-place="home"]');
  await page.waitForSelector(".connections .cgrid", { visible: true });
  await pick3("IcProd");
  await page.waitForSelector(".connections .cgrid [data-ckey='topology:IcProd']", { visible: true });
  await showDetails(page, ".connections .cgrid [data-ckey='topology:IcProd']");
  await page.waitForSelector('[data-testid="conn-inspector-cluster-actions"]', { visible: true });
  assert.equal(await page.$(".connections-inspector [data-member-actions]"), null, "IC TopologyInspector lists no inline member command buttons");
  assert.equal(
    await page.$eval('[data-testid="conn-inspector-cluster-actions"] [data-action="topology-cluster-actions"]', (b) => b.textContent.trim()),
    "Open Cluster actions",
  );
  assert.match(
    await page.$eval('[data-testid="conn-inspector-cluster-actions"] .hint', (e) => e.textContent.trim()),
    /This uses the topology first\./,
  );

  await layoutMatrix(page, RMUICN_SHOTS_DIR, "connections-topology-ic", { frame: ".connections-inspector" });
  await page.setViewport({ width: 1440, height: 1000 });
  await page.evaluate(() => { document.documentElement.dataset.theme = "light"; });

  // Double-clicking "Cluster actions" for a topology not in use sends exactly one /api/connect while pending.
  connectDelay = 300;
  const connectsBeforeIc = rCalls.connect.length;
  const icHeaderBtn = '.connections .cgrid section.cgrid-group[aria-label="Topology IcProd"] [data-action="topology-cluster-actions"]';
  await page.click(icHeaderBtn);
  await page.click(icHeaderBtn);
  await page.waitForSelector('.topology-place [data-testid="topology-cluster-actions"]', { visible: true });
  connectDelay = 0;
  await pause(80);
  assert.equal(
    await page.$eval('.topology-place .segmented[aria-label="Topology sections"] button[data-value="actions"]', (b) => b.getAttribute("aria-pressed")),
    "true",
  );
  assert.equal(rCalls.connect.length, connectsBeforeIc + 1, "double click on Cluster actions for a topology not in use sends exactly one /api/connect");
  assert.deepEqual(rCalls.connect.at(-1), { group_name: "IcProd", probe_members: true, allow_unreachable: true });
  assert.equal(rCalls.check.length, checksBefore10d);
  assert.equal(rCalls.plan.length, plansBefore10d);
  assert.equal(rCalls.run.length, runsBefore10d);

  // Cluster actions on the topology in use while a Refresh of that same
  // topology is pending: the tab opens with no connect, and the Refresh still
  // lands (its reply makes IC Secondary the active member). Only a pending
  // open of another topology is superseded.
  await page.click('.main-nav button[data-place="home"]');
  await page.waitForSelector(".connections", { visible: true });
  await showHomeList(page, "topologies");
  const icRefreshSel = 'button[aria-label="Refresh topology IcProd"]';
  if (!(await page.$(icRefreshSel))) await page.select(".connections-filter select", "all");
  await page.waitForSelector(icRefreshSel, { visible: true });
  connectActiveIndex = 1;
  connectDelay = 400;
  const connectsBeforeRefresh = rCalls.connect.length;
  await page.click(icRefreshSel);
  for (let i = 0; i < 100 && rCalls.connect.length === connectsBeforeRefresh; i += 1) await pause(10);
  assert.equal(rCalls.connect.length, connectsBeforeRefresh + 1, "Refresh sends one group open request");
  await page.locator('.connections-view-switch button[data-value="grid"]').click();
  if (!(await page.$(icHeaderBtn))) await pick3("IcProd");
  await page.waitForSelector(icHeaderBtn, { visible: true });
  await page.click(icHeaderBtn);
  await page.waitForSelector('.topology-place [data-testid="topology-cluster-actions"]', { visible: true });
  // The Refresh reply arrives after the click: it still applies.
  await pause(600);
  connectDelay = 0;
  connectActiveIndex = 0;
  assert.equal(rCalls.connect.length, connectsBeforeRefresh + 1, "Cluster actions on the topology in use sends no connect");
  await page.click('.main-nav button[data-place="home"]');
  await page.waitForFunction(
    (sel) => /active member IC Secondary/.test(document.querySelector(`${sel} .cinuse-pill`)?.textContent || ""),
    { timeout: 5000 },
    '.connections .cgrid section.cgrid-group[aria-label^="Topology IcProd"]',
  );

  // 10e2. Server-reported cluster names render direction-isolated in Grid, Stack, the in-use bar and Cluster actions.
  const BIDI_CLUSTER = "Galera \u00b7 west-\u05e9\u05dc\u05d5\u05dd";
  await page.click('.main-nav button[data-place="home"]');
  await page.waitForSelector(".connections .cgrid", { visible: true });
  await page.locator('.connections-view-switch button[data-value="grid"]').click();
  await pick3("BdiKind");
  await page.waitForSelector(".connections .cgrid [data-ckey='topology:BdiKind']", { visible: true });
  await assertBdiHolds(page, ".connections .cgrid [data-ckey='topology:BdiKind'] .cgrid-group-kind", BIDI_CLUSTER, "Grid group kind (bidi name)");
  await page.locator('.connections .cgrid button[aria-label="Show BdiKind as a stack"]').click();
  await page.waitForSelector(".connections .cstack .cstack-banner small", { visible: true });
  await assertBdiHolds(page, ".connections .cstack .cstack-banner small", BIDI_CLUSTER, "Stack banner kind (bidi name)");
  await page.locator('.connections-view-switch button[data-value="grid"]').click();
  await page.waitForSelector('.connections .cgrid section.cgrid-group[aria-label^="Topology BdiKind"] [data-action="topology-cluster-actions"]', { visible: true });
  await page.click('.connections .cgrid section.cgrid-group[aria-label^="Topology BdiKind"] [data-action="topology-cluster-actions"]');
  await page.waitForSelector('.topology-place [data-testid="topology-cluster-actions"]', { visible: true });
  await page.click('.main-nav button[data-place="home"]');
  await page.waitForSelector('.connections [data-testid="connections-in-use"].is-topology .cinuse-role', { visible: true });
  await assertBdiHolds(page, '.connections [data-testid="connections-in-use"].is-topology .cinuse-role', BIDI_CLUSTER, "In-use bar cluster text (bidi name)");
  await pick3("BdiProd");
  await page.waitForSelector('.connections .cgrid section.cgrid-group[aria-label^="Topology BdiProd"] [data-action="topology-cluster-actions"]', { visible: true });
  await page.click('.connections .cgrid section.cgrid-group[aria-label^="Topology BdiProd"] [data-action="topology-cluster-actions"]');
  await page.waitForSelector('.topology-place [data-testid="topology-cluster-actions"]', { visible: true });
  await assertBdiHolds(page, '.topology-place [data-testid="topology-cluster-actions"] .tca-kind', "west-\u05e9\u05dc\u05d5\u05dd", "Cluster actions header (bidi name)");
  const tcaStates = await page.$$eval('.topology-place [data-testid="topology-cluster-actions"] .tca-ssh[data-member-state]', (els) => els.map((e) => ({
    tag: e.querySelector(":scope > bdi")?.tagName,
    bdi: e.querySelector(":scope > bdi")?.textContent,
    direct: [...e.childNodes].filter((n) => n.nodeType === 3).map((n) => n.textContent).join(""),
  })));
  assert.ok(tcaStates.length >= 1, "Cluster actions shows a member state line for the proxy member");
  for (const st of tcaStates) {
    assert.equal(st.tag, "BDI", "member state text is in a <bdi>");
    assert.ok(st.bdi && st.direct === "", `member state text is not a direct text child (${JSON.stringify(st)})`);
  }
  // 10f. RemoteSettings.tsx: Check bumps revision, immediate Save link uses bumped revision without 409.
  await page.click('.main-nav button[data-place="home"]');
  await page.waitForSelector(".connections .cgrid", { visible: true });
  await page.locator('.connections-view-switch button[data-value="stack"]').click();
  await page.waitForSelector(".connections .cstack", { visible: true });
  await pick3("GaleraProd");
  await page.waitForSelector(`.connections .cstack [data-ckey='server:${rIds.g1}']`);
  await selectServer3(page, rIds.g1, "Galera 1");
  await page.waitForSelector('.conn-inspector-actions [data-action="edit-database"]');
  await page.click('.conn-inspector-actions [data-action="edit-database"]');
  await page.waitForSelector('details[data-section="remote"]', { visible: true });
  await page.click('details[data-section="remote"] summary');
  await page.waitForSelector('details[data-section="remote"] select[aria-label="SSH connection"]', { visible: true });
  const revBeforeFormCheck = rRevisions.get(rIds.g1);
  await page.locator('details[data-section="remote"] button ::-p-text(Check)').click();
  await page.waitForSelector('details[data-section="remote"] .remote-check-result[data-check-state="ready"]', { visible: true });
  assert.equal(rRevisions.get(rIds.g1), revBeforeFormCheck + 1, "Check bumped backend revision");
  await page.locator('details[data-section="remote"] button ::-p-text(Save link)').click();
  await page.waitForFunction(() =>
    document.querySelector('details[data-section="remote"] .remote-feedback')?.textContent?.includes("Remote management link saved."));
  assert.equal(rCalls.accessSave.at(-1).expect_revision, revBeforeFormCheck + 1, "Save link right after Check sends bumped revision (no 409)");

  assert.deepEqual(h3.errors, []);
  console.log("Connections hub remote actions browser checks and screenshots passed.");
} finally {
  await h3.close();
}

// 11. Gate checks F1 (hostile cluster member saved last, hint wording, editor evidence),
// H3 (stale Remote management link clears SSH choice with Save disabled), and
// H5 (Open topology without ellipsis; Remove link confirmation warns about Galera node clearing).
const gateHtml = "<img src=x onerror=window.__clr_xss=1>";
const gateSeed = `from myflames import ssh_connections
from myflames.workspace_store import WorkspaceStore
import json, sys
s = WorkspaceStore(sys.argv[1]); ids = {}
HTML = ${JSON.stringify(gateHtml)}
def add(key, name, host, group="", identity=None, type="production"):
    p = s.save("profile", dict(name=name, host=host, port=3306, user="dba", database="shop", ssl_mode="REQUIRED", type=type, read_only=False, group=group))
    if identity:
        s.record_topology_identity(p["id"], identity)
    ids[key] = p["id"]

ic = dict(cluster_kind="innodb_cluster", cluster_id="ic-ledger", gr_group_name="60000000-0000-4000-8000-000000000001", cluster_name="ledger")
add("ic1", "Ledger 1", "l1.example", "Ledger", dict(ic, server_uuid="50000000-0000-4000-8000-000000000001", member_role="primary"))
add("ic2", "Ledger 2", "l2.example", "Ledger", dict(ic, server_uuid="50000000-0000-4000-8000-000000000002", member_role="secondary"))
# Saved last (newest first in workspace_store), with markup cluster_name.
add("evil", "Dev impostor", "evil.example", "", dict(ic, server_uuid="50000000-0000-4000-8000-000000000003", cluster_name=HTML), type="development")

add("g1", "Galera 1", "g1.example", "ShopGalera", dict(cluster_kind="galera", wsrep_cluster_uuid="60000000-0000-4000-8000-000000000002", cluster_name="shop", server_uuid="50000000-0000-4000-8000-000000000004"))
add("g2", "Galera 2", "g2.example", "ShopGalera", dict(cluster_kind="galera", wsrep_cluster_uuid="60000000-0000-4000-8000-000000000002", cluster_name="shop", server_uuid="50000000-0000-4000-8000-000000000005"))
add("g3", "Galera 3", "g3.example", "ShopGalera", dict(cluster_kind="galera", wsrep_cluster_uuid="60000000-0000-4000-8000-000000000002", cluster_name="shop", server_uuid="50000000-0000-4000-8000-000000000006"))
bastion = ssh_connections.save(s, {"connection": dict(name="Bastion", host="bastion.example", user="ops", auth="agent")})["connection"]
ghost = ssh_connections.save(s, {"connection": dict(name="Galera host", host="g1.example", user="ops", auth="agent")})["connection"]
g2_ssh = ssh_connections.save(s, {"connection": dict(name="Galera host 2", host="g2-old.example", user="ops", auth="agent")})["connection"]
g3_ssh = ssh_connections.save(s, {"connection": dict(name="Galera host 3", host="g3-old.example", user="ops", auth="agent")})["connection"]
s.save_connection_group("Ledger", [ids["ic1"], ids["ic2"]])
s.save_connection_group("ShopGalera", [ids["g1"], ids["g2"], ids["g3"]], previous_name="ShopGalera", ssh_ids=[ghost["id"], g2_ssh["id"], g3_ssh["id"]])
s.galera_node_save(ids["g1"], {"ssh_connection_id": ghost["id"], "sudo": True})
s.delete_connection_group("ShopGalera")
s.save_connection_group("ShopGalera", [ids["g1"], ids["g2"], ids["g3"]], previous_name="ShopGalera", ssh_ids=[ghost["id"], g2_ssh["id"], g3_ssh["id"]])
# g1 now has linked Remote management and stale Galera node SSH settings (from topology change).
rev_g1 = (s.remote_access_get(ids["g1"]) or {}).get("revision")
s.remote_access_save(ids["g1"], {"ssh_connection_id": ghost["id"], "unit": None}, expect_revision=rev_g1)
# g2 has both Remote management and Galera node access stale after its SSH host changed.
s.galera_node_save(ids["g2"], {"ssh_connection_id": g2_ssh["id"], "sudo": True})
ssh_connections.save(s, {"connection": dict(id=g2_ssh["id"], name="Galera host 2", host="g2-moved.example", user="ops", auth="agent")})
# g3 had its SSH host changed, then Remote management re-linked while Galera node access stays stale.
s.galera_node_save(ids["g3"], {"ssh_connection_id": g3_ssh["id"], "sudo": True})
ssh_connections.save(s, {"connection": dict(id=g3_ssh["id"], name="Galera host 3", host="g3-new.example", user="ops", auth="agent")})
g3_re = s.remote_access_get(ids["g3"])
s.remote_access_save(ids["g3"], {"ssh_connection_id": g3_ssh["id"], "unit": None}, expect_revision=g3_re["revision"])

# Moved DB has a stale Remote management link after its host changed.
add("mv", "Moved DB", "old-host.example")
s.remote_access_save(ids["mv"], {"ssh_connection_id": bastion["id"], "unit": None})
s.save("profile", dict(name="Moved DB", host="new-host.example", port=3306, user="dba", database="shop", ssl_mode="REQUIRED", type="production", read_only=False), ids["mv"])

# SSH Moved DB has a stale Remote management link after its SSH port changed.
add("ssh_mv", "SSH Moved DB", "ssh-mv.example")
moved_ssh = ssh_connections.save(s, {"connection": dict(name="Moved SSH", host="moved-ssh.example", user="ops", port=22, auth="agent")})["connection"]
s.remote_access_save(ids["ssh_mv"], {"ssh_connection_id": moved_ssh["id"], "unit": None})
ssh_connections.save(s, {"connection": dict(id=moved_ssh["id"], name="Moved SSH", host="moved-ssh.example", user="ops", port=2222, auth="agent")})
print(json.dumps(dict(ids=ids, bastion=bastion["id"], ghost=ghost["id"])))`;

const h4 = await open("/api/unused-connections-hub-gate", "connections-hub-gate", {}, { seed: gateSeed, connectionsView: null });
try {
  const { page } = h4;
  const { ids, bastion } = h4.seeded;
  await page.reload({ waitUntil: "networkidle0" });
  const pick4 = async (label) => {
    const value = await page.$$eval(".connections-filter select option", (os, l) => os.find((o) => o.textContent.startsWith(l + " ("))?.value, label);
    assert.ok(value, `scope option ${label}`);
    await page.select(".connections-filter select", value);
  };
  await page.waitForSelector(".connections .cgrid [data-ckey]");

  // F1: hostile cluster_name saved last must not name suggestion hint, Inspector hint, or editor Topology name; editor shows evidence.
  await pick4("Not in a topology");
  await page.waitForSelector('[data-testid="conn-cluster-suggestion"]');
  const gridHint = await page.$eval('[data-testid="conn-cluster-suggestion"]', (e) => e.textContent);
  assert.ok(gridHint.includes("reported the same InnoDB Cluster"), `Suggestion hint must say reported the same without hostile name: ${gridHint}`);
  assert.ok(!gridHint.includes(gateHtml), `Suggestion hint must not carry hostile cluster_name: ${gridHint}`);

  await showDetails(page, `.connections .cgrid [data-ckey='database:${ids.evil}']`);
  await page.waitForSelector('[data-testid="conn-inspector-suggestion"]');
  const inspHint = await page.$eval('[data-testid="conn-inspector-suggestion"]', (e) => e.textContent);
  assert.ok(inspHint.includes("reported the same InnoDB Cluster"), `Inspector hint must say reported the same: ${inspHint}`);
  assert.ok(!inspHint.includes(gateHtml), `Inspector hint must not carry hostile cluster_name: ${inspHint}`);

  await page.locator('.connections-inspector [data-action="create-topology-from-cluster"]').click();
  await page.waitForSelector("dialog.group-editor-sheet[open]");
  const editorName = await page.$eval('dialog.group-editor-sheet input[aria-label="Topology name"]', (e) => e.value);
  assert.equal(editorName, "InnoDB Cluster", "Disagreeing names pre-fill the kind label, not the hostile server's name");

  const evidence = await page.$eval('dialog.group-editor-sheet [data-testid="group-editor-evidence"]', (e) => e.textContent);
  assert.ok(evidence.includes("InnoDB Cluster") && evidence.includes("cluster_id") && evidence.includes("ic-ledger"), `Editor top evidence must name kind and identifier: ${evidence}`);

  const claims = await page.$$eval("dialog.group-editor-sheet .group-editor-item", (els) =>
    els.map((li) => ({ id: li.dataset.profileId, claim: li.querySelector('[data-testid="group-editor-claim"]')?.textContent || "" })));
  const claimById = Object.fromEntries(claims.map((c) => [c.id, c.claim]));
  assert.ok(claimById[ids.ic1]?.includes("ledger"), `Ledger 1 claim shows ledger: ${claimById[ids.ic1]}`);
  assert.ok(claimById[ids.ic2]?.includes("ledger"), `Ledger 2 claim shows ledger: ${claimById[ids.ic2]}`);
  assert.ok(claimById[ids.evil]?.includes(gateHtml), `Evil node claim shows its own raw claim as text: ${claimById[ids.evil]}`);
  const xssState = await page.evaluate(() => ({
    flag: window.__clr_xss ?? null,
    imgs: document.querySelectorAll('img[src="x"]').length,
    handlers: document.querySelectorAll("[onerror]").length,
  }));
  assert.deepEqual(xssState, { flag: null, imgs: 0, handlers: 0 }, "Hostile claim builds no element and runs no script");

  await page.locator('dialog.group-editor-sheet .dialog-heading [aria-label="Close"]').click();
  await page.waitForFunction(() => !document.querySelector("dialog.group-editor-sheet[open]"));

  // H3: stale Remote management link opens ServerLinkSheet with no SSH connection chosen and Save disabled.
  await page.locator('.connections-view-switch button[data-value="stack"]').click();
  await page.waitForSelector(".connections .cstack");
  await pick4("Not in a topology");
  await page.waitForSelector(`.connections .cstack [data-ckey='server:${ids.mv}']`);
  await showDetails(page, `.connections .cstack [data-ckey='server:${ids.mv}']`);
  await page.waitForSelector(".conn-inspector-warning.is-stale");
  const mvWarning = await page.$eval("p.conn-inspector-warning.is-stale", (e) => e.textContent.trim());
  assert.equal(mvWarning, "The database connection's address changed after this link was saved; link it again.");
  await page.waitForSelector('.conn-inspector-actions [data-action="link-ssh"]');
  await page.locator('.conn-inspector-actions [data-action="link-ssh"]').click();
  await page.waitForSelector(".server-link-sheet select");
  await page.waitForFunction(() => !/Reading the current link/.test(document.querySelector(".server-link-sheet")?.textContent || ""));
  const staleLinkState = await page.evaluate(() => {
    const selects = [...document.querySelectorAll(".server-link-sheet select")];
    const save = [...document.querySelectorAll(".server-link-sheet button")].find((b) => b.textContent.trim() === "Save link");
    return {
      profile: selects[0]?.value,
      ssh: selects[1]?.value,
      saveDisabled: save ? save.disabled : null,
      note: document.querySelector(".server-link-replace-note")?.textContent || "",
    };
  });
  assert.equal(staleLinkState.profile, ids.mv);
  assert.equal(staleLinkState.ssh, "", "Stale link must open with no SSH connection chosen");
  assert.equal(staleLinkState.saveDisabled, true, "Save link must be disabled until an SSH connection is chosen");
  assert.match(staleLinkState.note, /Already linked to Bastion \(address changed\)/);
  const sshSel = await page.$$(".server-link-sheet select");
  await sshSel[1].select(bastion);
  const saveAfterSelect = await page.evaluate(() => [...document.querySelectorAll(".server-link-sheet button")].find((b) => b.textContent.trim() === "Save link")?.disabled);
  assert.equal(saveAfterSelect, false, "Choosing an SSH connection enables Save link");
  await page.locator('.server-link-sheet .dialog-heading [aria-label="Close"]').click();
  await page.waitForFunction(() => !document.querySelector(".server-link-sheet"));

  // CLRG-D: stale link after SSH host/port change explains the SSH change, not a database address change.
  await showDetails(page, `.connections .cstack [data-ckey='server:${ids.ssh_mv}']`);
  await page.waitForFunction(() => document.querySelector(".conn-inspector-name")?.textContent.includes("SSH Moved DB"));
  const sshMvWarning = await page.$eval("p.conn-inspector-warning.is-stale", (e) => e.textContent.trim());
  assert.equal(sshMvWarning, "The SSH connection's host or port changed. Link it again.");
  // R4: ServerLinkSheet names the SSH change when stale_reason is set.
  await page.locator('.conn-inspector-actions [data-action="link-ssh"]').click();
  await page.waitForSelector(".server-link-sheet select");
  await page.waitForFunction(() => !/Reading the current link/.test(document.querySelector(".server-link-sheet")?.textContent || ""));
  const sshStaleSheet = await page.evaluate(() => {
    const selects = [...document.querySelectorAll(".server-link-sheet select")];
    const save = [...document.querySelectorAll(".server-link-sheet button")].find((b) => b.textContent.trim() === "Save link");
    return {
      ssh: selects[1]?.value,
      saveDisabled: save ? save.disabled : null,
      note: document.querySelector(".server-link-replace-note")?.textContent?.trim() || "",
    };
  });
  assert.equal(sshStaleSheet.ssh, "", "SSH-stale link must open with no SSH connection chosen");
  assert.equal(sshStaleSheet.saveDisabled, true, "Save link must stay disabled until an SSH connection is chosen");
  assert.equal(sshStaleSheet.note, "The SSH connection's host or port changed. Link it again.");
  await page.locator('.server-link-sheet .dialog-heading [aria-label="Close"]').click();
  await page.waitForFunction(() => !document.querySelector(".server-link-sheet"));

  // H5: Open topology has no ellipsis; Remove link confirmation warns about clearing the Galera node's SSH connection and sudo opt-in.
  await pick4("ShopGalera");
  await page.waitForSelector(`.connections .cstack [data-ckey='server:${ids.g1}']`);
  await showDetails(page, `.connections .cstack [data-ckey='server:${ids.g1}']`);
  await page.waitForSelector('[data-testid="conn-inspector-galera-note"] [data-action="fix-galera-cluster"]');
  const g1Note = await page.$eval('[data-testid="conn-inspector-galera-note"]', (e) => e.textContent);
  assert.match(g1Note, /belong to an earlier address or topology/, `Real topology/endpoint stale note kept: ${g1Note}`);
  const openTopoLabel = await page.$eval('[data-testid="conn-inspector-galera-note"] [data-action="fix-galera-cluster"]', (e) => e.textContent.trim());
  assert.equal(openTopoLabel, "Open topology ShopGalera");
  assert.ok(!openTopoLabel.includes("…"));

  // CLRG-D Galera both-stale after SSH host change: both inspector warning and Galera note cite SSH host/port change.
  await showDetails(page, `.connections .cstack [data-ckey='server:${ids.g2}']`);
  await page.waitForFunction(() => document.querySelector(".conn-inspector-name")?.textContent.includes("Galera 2"));
  const g2Warning = await page.$eval("p.conn-inspector-warning.is-stale", (e) => e.textContent.trim());
  assert.equal(g2Warning, "The SSH connection's host or port changed. Link it again.");
  const g2Note = await page.$eval('[data-testid="conn-inspector-galera-note"]', (e) => e.textContent);
  assert.ok(g2Note.includes("The SSH connection's host or port changed. Link it again."), `Both-stale SSH note: ${g2Note}`);
  assert.doesNotMatch(g2Note, /database connection's address changed|earlier address or topology|Remote management uses/, `Both-stale SSH note must not blame DB address or claim Remote management applies: ${g2Note}`);

  // CLRG-D Galera stale after SSH host change with Remote management already re-linked: Galera note cites SSH change and offers Open topology.
  await showDetails(page, `.connections .cstack [data-ckey='server:${ids.g3}']`);
  await page.waitForFunction(() => document.querySelector(".conn-inspector-name")?.textContent.includes("Galera 3"));
  const g3SshNote = await page.$eval('[data-testid="conn-inspector-galera-note"]', (e) => e.textContent);
  assert.ok(g3SshNote.includes("The SSH connection's host or port changed. Link it again."), `Galera-only stale SSH note: ${g3SshNote}`);
  assert.doesNotMatch(g3SshNote, /earlier address or topology/, `Galera-only stale SSH note must not blame DB address/topology: ${g3SshNote}`);
  assert.ok(await page.$('[data-testid="conn-inspector-galera-note"] [data-action="fix-galera-cluster"]'), "Galera-only stale SSH note offers Open topology");

  await showDetails(page, `.connections .cstack [data-ckey='server:${ids.g1}']`);
  await page.waitForFunction(() => document.querySelector(".conn-inspector-name")?.textContent.includes("Galera 1"));
  await page.locator('.conn-inspector-actions [data-action="remove-link"]').click();
  await page.waitForSelector("dialog.confirm-sheet[open]");
  const removeDesc = await page.$eval("dialog.confirm-sheet .sheet-lead", (e) => e.textContent);
  assert.match(removeDesc, /clears.*node.*SSH connection.*sudo opt-in/i, `Remove link confirmation must explain node clearing: ${removeDesc}`);
  await page.locator("dialog.confirm-sheet button ::-p-text(Cancel)").click();
  await page.waitForFunction(() => !document.querySelector("dialog.confirm-sheet[open]"));

  assert.deepEqual(h4.errors, []);
  console.log("Connections hub gate checks (F1, H3, H5) passed.");
} finally {
  await h4.close();
}
