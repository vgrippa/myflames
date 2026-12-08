// Connections area wiring (ConnectionsHub.tsx, Connections.tsx): the Map is the
// default view and the choice is remembered; the Map shows one topology at a
// time and never offers "All connections"; the List's scope starts at "All
// connections"; the last scope per view is remembered; one search narrows every
// area and Clear search restores it; the List has the four areas in order; a
// selected item opens the inspector; deleting an SSH connection confirms first;
// a failed server-connection read says so with Retry; the topology editor lists
// database and SSH connections apart and sends ssh_ids.
// Saved metadata only: no database or SSH session is opened. Run after
// npm run build: node test/connections-hub.mjs
import assert from "node:assert/strict";
import { open } from "./perf-harness.mjs";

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
const extra = {
  "/api/ssh/connections/list": () => ({ status: 200, body: { connections: ssh, known_hosts_file: "" } }),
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
  const cards = () => page.$$eval(".connections .cmap [data-ckey]", (els) => els.map((e) => e.getAttribute("data-ckey")));
  const kinds = async (kind) => (await cards()).filter((c) => c.startsWith(kind + ":")).map((c) => c.slice(kind.length + 1));
  const pick = async (label) => {
    const value = await page.$$eval('.connections-filter select option', (os, l) => os.find((o) => o.textContent.startsWith(l + " ("))?.value, label);
    assert.ok(value, `scope option ${label}`);
    await page.select(".connections-filter select", value);
  };
  const options = () => page.$$eval(".connections-filter select option", (os) => os.map((o) => o.textContent.split(" (")[0]));

  // 1. Map by default, four areas, nothing stored yet; first topology by name is shown.
  await page.waitForSelector(".connections .cmap [data-ckey]");
  assert.equal(await page.evaluate(() => localStorage.getItem("myflames.connections.view")), null);
  const areas = await page.$$eval(".connections .cmap section h3", (els) => els.map((e) => e.textContent.trim()));
  assert.deepEqual(areas, ["Topologies", "Server connections", "Database connections", "SSH connections"]);
  assert.equal(await page.$("#connections-table"), null, "the Map does not draw the table");
  assert.deepEqual(await options(), ["Lab", "Prod", "Not in a topology"], "the Map never offers All connections");
  assert.deepEqual(await kinds("topology"), ["Lab"], "the Map shows one topology");
  assert.equal((await kinds("database")).length, 1);
  assert.equal(await page.$(".connections-header-actions .pane-action"), null, "no Add buttons in the pane header");

  // 2. Picking a topology shows only its cards; the choice is remembered per view.
  await pick("Prod");
  await page.waitForFunction(() => document.querySelectorAll(".connections .cmap [data-ckey^='database:']").length === 2);
  assert.deepEqual(await kinds("topology"), ["Prod"]);
  assert.deepEqual((await kinds("ssh")).sort(), ["ssh-1"]);
  assert.equal((await kinds("server")).length, 1, "the server connection of a shown database connection");
  assert.deepEqual(JSON.parse(await page.evaluate(() => localStorage.getItem("myflames.connections.scope.map"))), { kind: "topology", name: "Prod" });
  await pick("Not in a topology");
  await page.waitForFunction(() => !document.querySelector(".connections .cmap [data-ckey^='topology:']"));
  assert.deepEqual(await kinds("ssh"), ["ssh-2"]);
  await pick("Prod");

  // 3. Search narrows every area; Clear search restores it.
  await page.type('.connections-filter input[type="search"]', "bastion");
  await page.waitForFunction(() => document.querySelectorAll(".connections .cmap [data-ckey^='ssh:']").length === 1 && !document.querySelector(".connections .cmap [data-ckey^='database:']"));
  assert.deepEqual(await kinds("topology"), ["Prod"], "a topology with a shown member stays");
  assert.deepEqual(
    await page.$eval(".connections .cmap [data-ckey='topology:Prod']", (e) => [
      e.querySelector(".cluster-meta")?.textContent.trim(),
      e.getAttribute("aria-label"),
    ]),
    ["2 database · 1 SSH", "Topology Prod, 2 database connections, 1 SSH connection"],
    "Z7: topology card keeps real member counts when search hides its database connections",
  );
  assert.equal((await kinds("server")).length, 1, "a server connection shows when its SSH connection matches");
  // N1: the server card shows through its SSH side only and still names both sides.
  assert.equal(await page.$eval(".connections .cmap [data-ckey^='server:']", (e) => e.textContent.includes("Conn 1 · Bastion")), true, "both real names on the card");
  assert.equal(await page.$eval(".connections .cmap [data-ckey^='server:']", (e) => /deleted/i.test(e.textContent)), false);
  await page.click('.connections-filter input[type="search"]', { count: 3 });
  await page.keyboard.type("zzz-no-match");
  // Z5: a search that matches nothing keeps the scope's topology card; "N of M" counts inside the scope.
  await page.waitForFunction(() => !document.querySelector(".connections .cmap [data-ckey^='database:']") && !document.querySelector(".connections .cmap [data-ckey^='ssh:']"));
  assert.deepEqual(await kinds("topology"), ["Prod"], "the scope's topology card stays when the search matches nothing");
  assert.equal(await page.$eval(".connections .cmap [data-ckey^='topology:']", (e) => e.closest("section").querySelector(".cmap-count").textContent.trim()), "1");
  assert.equal(await page.$$eval(".connections .cmap section", (els) => els.find((e) => e.querySelector("h3")?.textContent.trim() === "Database connections").querySelector(".cmap-count").textContent.trim()), "0 of 2", "M is the Prod scope's 2 database connections, not every saved one");

  // 4. Selecting a card shows the inspector beside the Map, which stays.
  await page.click('.connections-filter input[type="search"]', { count: 3 });
  await page.keyboard.press("Backspace");
  await page.waitForSelector(".connections .cmap [data-ckey^='ssh:']").catch(async (e) => { console.log("DBG", await page.$eval('.connections-filter input[type="search"]', (i) => i.value), await page.$eval(".connections .cmap", (m) => m.textContent.slice(0, 200))); throw e; });
  await page.locator(".connections .cmap [data-ckey='ssh:ssh-1']").click();
  await page.waitForSelector('.conn-inspector-actions');
  assert.ok(await page.$(".connections .cmap"), "the Map stays beside the inspector");

  // 4b. N2: adding an SSH connection under a topology scope switches to the scope that holds it.
  await page.locator(".connections .cmap button ::-p-text(Add SSH connection…)").click();
  await page.waitForSelector("#ssh-conn-name");
  await page.type("#ssh-conn-name", "Fresh box");
  await page.type("#ssh-conn-host", "fresh.example");
  await page.click(".ssh-save-button");
  await page.waitForSelector(".connections .cmap [data-ckey='ssh:ssh-new']");
  assert.match(await page.$eval('[data-testid="connections-scope-note"]', (e) => e.textContent), /^Showing Not in a topology to include Fresh box\./);
  assert.equal(await page.$eval(".connections-filter select", (e) => e.selectedOptions[0].textContent.startsWith("Not in a topology")), true);
  assert.equal(await page.$eval(".connections .cmap [data-ckey='ssh:ssh-new']", (e) => e.getAttribute("aria-pressed") === "true" || e.classList.contains("is-selected")), true, "the new card is selected");
  await pick("Prod");
  await page.waitForSelector(".connections .cmap [data-ckey='ssh:ssh-1']");
  await page.locator(".connections .cmap [data-ckey='ssh:ssh-1']").click();
  await page.waitForSelector('.conn-inspector-actions');

  // 5. Deleting an SSH connection asks first and sends nothing until confirmed.
  await page.locator('.conn-inspector-actions button ::-p-text(Delete…)').click();
  await page.waitForSelector("dialog.confirm-sheet[open]");
  assert.equal(calls.delete.length, 0);
  assert.match(await page.$eval('[data-testid="delete-ssh-links"]', (e) => e.textContent),
    /^Deleting Bastion also removes its link from 1 database connection: Conn 1\. Their server connections disappear; the database connections stay\.$/);
  await page.locator("dialog.confirm-sheet button ::-p-text(Cancel)").click();
  await page.waitForFunction(() => !document.querySelector("dialog.confirm-sheet[open]"));
  assert.equal(calls.delete.length, 0);
  await page.locator('.conn-inspector-actions button ::-p-text(Delete…)').click();
  await page.locator("dialog.confirm-sheet button ::-p-text(Delete SSH connection)").click();
  await page.waitForFunction(() => !document.querySelector("dialog.confirm-sheet[open]"));
  assert.deepEqual(calls.delete.map((b) => b.id), ["ssh-1"]);

  // The next confirmation does not show the previous result.
  await page.locator(".connections .cmap [data-ckey='ssh:ssh-1']").click();
  await page.locator(".conn-inspector-actions button ::-p-text(Delete…)").click();
  await page.waitForSelector("dialog.confirm-sheet[open]");
  assert.doesNotMatch(await page.$eval("dialog.confirm-sheet", (e) => e.textContent), /deleted\./, "a fresh confirmation carries no old notice");
  await page.locator("dialog.confirm-sheet button ::-p-text(Cancel)").click();
  await page.waitForFunction(() => !document.querySelector("dialog.confirm-sheet[open]"));

  // 6. List: scope starts at All connections, the four areas in order, remembered across a reload.
  await page.locator('.connections-view-switch button[data-value="list"]').click();
  await page.waitForSelector("#connections-table");
  assert.equal(await page.evaluate(() => localStorage.getItem("myflames.connections.view")), "list");
  assert.deepEqual(await options(), ["All connections", "Lab", "Prod", "Not in a topology"]);
  assert.equal(await page.$eval(".connections-filter select", (e) => e.value), "all");
  const order = await page.$$eval(".connections .view-main section[aria-label], .connections .view-main #connections-table", (els) => els
    .map((e) => e.getAttribute("aria-label")));
  assert.deepEqual(order, ["Topologies", "Server connections", "Connections table", "SSH connections"]);
  assert.ok(await page.$$eval(".connections h3", (els) => els.some((e) => e.textContent.trim() === "Database connections")));
  assert.equal(await page.$$eval("#connections-table tbody [data-row-key]", (r) => r.filter((e) => e.dataset.rowKey !== "active").length), 4);
  assert.match(await page.$eval(".connections-table-toolbar .connections-count", (e) => e.textContent), /^4 connections$/, "saved database connections only");
  // N1: in the List a server connection shown through one side keeps both names.
  await page.type('.connections-filter input[type="search"]', "bastion");
  await page.waitForFunction(() => document.querySelectorAll('[aria-label="Server connections table"] tbody [data-row-key]').length === 1);
  const serverRow = await page.$eval('[aria-label="Server connections table"] tbody [data-row-key]', (e) => e.textContent);
  assert.ok(serverRow.includes("Conn 1") && serverRow.includes("Bastion") && !/Deleted/.test(serverRow), "list row names both sides");
  await page.click('.connections-filter input[type="search"]', { count: 3 });
  await page.keyboard.press("Backspace");
  await page.waitForFunction(() => document.querySelectorAll("#connections-table tbody [data-row-key]:not([data-row-key=active])").length === 4);
  // The List's scope and search narrow the Topologies list, the database table and the SSH table.
  await pick("Lab");
  await page.waitForFunction(() => document.querySelectorAll("#connections-table tbody [data-row-key]").length === 1);
  assert.equal(await page.$$eval(".group-connection-row", (r) => r.length), 1);
  assert.match(await page.$eval(".connections-table-toolbar .connections-count", (e) => e.textContent), /^1 connection$/, "M is the Lab scope total");
  assert.equal(await page.$$eval('[aria-label="SSH connections table"] tbody [data-row-key]', (r) => r.length), 1);
  await page.type('.connections-filter input[type="search"]', "nothing-here");
  await page.waitForFunction(() => document.querySelector(".connections-table-toolbar + * .empty-small, #connections-table .empty-small"));
  assert.match(await page.$eval("#connections-table .empty-small", (e) => e.textContent), /No matches\./);
  await page.locator("#connections-table button ::-p-text(Clear search)").click();
  await page.waitForFunction(() => document.querySelectorAll("#connections-table tbody [data-row-key]").length === 1);
  assert.deepEqual(JSON.parse(await page.evaluate(() => localStorage.getItem("myflames.connections.scope.list"))), { kind: "topology", name: "Lab" });
  await pick("All connections");
  await page.waitForFunction(() => document.querySelectorAll("#connections-table tbody [data-row-key]:not([data-row-key=active])").length === 4);

  // A Topologies row selects (click), shows the inspector, and Escape returns focus to the row.
  await page.locator('[data-group="Prod"] .group-connection-name').click();
  await page.waitForSelector(".conn-inspector-actions");
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector(".conn-inspector-actions"));
  await page.waitForFunction(() => document.activeElement?.getAttribute("data-group") === "Prod", {}, );
  // Enter on a focused row selects it too; "Show inspector" with a selection never opens the Add form.
  await page.focus('[data-group="Lab"]');
  await page.keyboard.press("Enter");
  await page.waitForSelector(".conn-inspector-actions");
  assert.equal(await page.$("#connection-form-title"), null);
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector(".conn-inspector-actions"));

  // 7. A failed server-connection read (the reload reads again) says so, and Retry reads again.
  linksFail = true;
  await page.reload({ waitUntil: "networkidle0" });
  await page.waitForSelector("#connections-table");
  await page.waitForSelector('[data-testid="connections-read-error"]');
  assert.match(await page.$eval('[data-testid="connections-read-error"]', (e) => e.textContent), /Server connections could not be read\./);
  const before = calls.links;
  linksFail = false;
  await page.locator('[data-testid="connections-read-error"] button ::-p-text(Retry)').click();
  await page.waitForFunction(() => !document.querySelector('[data-testid="connections-read-error"]'));
  assert.ok(calls.links > before);

  // Z6 F1: one denominator. In List under Lab (1 database, 1 SSH, no server connection) every area counts inside the scope.
  await pick("Lab");
  await page.waitForFunction(() => document.querySelectorAll("#connections-table tbody [data-row-key]").length === 1);
  const areaCount = (label) => page.$eval(`section[aria-label="${label}"] .connections-section-count, section[aria-label="${label}"] .connections-count`, (e) => e.textContent.trim());
  assert.equal(await areaCount("Server connections"), "0 connections", "no 'of M' against the global total");
  assert.equal(await areaCount("SSH connections"), "1 connection");
  assert.equal(await areaCount("Topologies"), "1");
  assert.match(await page.$eval(".connections-table-toolbar .connections-count", (e) => e.textContent), /^1 connection$/, "databases: scope total, not 1 of 4");
  assert.match(await page.$eval('section[aria-label="Server connections"] .connections-section-empty', (e) => e.textContent), /Nothing in this topology matches\./, "an empty scope says so, not 'No server connections yet'");

  // Z6 F5: only the search hides an item of the scope: keep the scope, clear the search.
  await pick("Prod");
  await page.type('.connections-filter input[type="search"]', "Conn 1");
  await page.waitForFunction(() => document.querySelectorAll("#connections-table tbody [data-row-key]").length === 1);
  await page.locator('[data-group="Prod"] .group-connection-name').click();
  await page.waitForSelector(".conn-inspector-actions");
  await page.locator(".conn-inspector-rel-button ::-p-text(Conn 2)").click();
  await page.waitForFunction(() => document.querySelector('.connections-filter input[type="search"]').value === "");
  assert.equal(await page.$eval(".connections-filter select", (e) => e.selectedOptions[0].textContent.startsWith("Prod")), true, "the scope stays");
  assert.equal(await page.$eval('[data-testid="connections-scope-note"]', (e) => e.textContent), "Search cleared to show Conn 2.");
  await page.keyboard.press("Escape");

  // Z6 F2: the Map keeps all four tiers, counts and Add buttons when a search matches nothing in a scope with saved items.
  await page.locator('.connections-view-switch button[data-value="map"]').click();
  await page.waitForSelector(".connections .cmap");
  await pick("Not in a topology");
  await page.type('.connections-filter input[type="search"]', "zzz-none");
  await page.waitForFunction(() => !document.querySelector(".connections .cmap [data-ckey^='database:']"));
  assert.deepEqual(await page.$$eval(".connections .cmap section h3", (els) => els.map((e) => e.textContent.trim())), ["Topologies", "Server connections", "Database connections", "SSH connections"]);
  assert.equal(await page.$$eval(".connections .cmap .cmap-add", (b) => b.length), 4, "every tier keeps its Add button");
  assert.equal(await page.$$eval(".connections .cmap section", (els) => els.find((e) => e.querySelector("h3")?.textContent.trim() === "Database connections").querySelector(".cmap-count").textContent.trim()), "0 of 1");
  assert.doesNotMatch(await page.$eval(".connections .cmap", (e) => e.textContent), /No connections match/);
  await page.click('.connections-filter input[type="search"]', { count: 3 });
  await page.keyboard.press("Backspace");
  await page.waitForSelector(".connections .cmap [data-ckey^='database:']");

  // Z6 F6: a new database connection outside the scope is revealed (scope switches, note, card selected or shown).
  await pick("Prod");
  await page.waitForSelector(".connections .cmap [data-ckey^='topology:Prod']");
  await page.locator(".connections .cmap button ::-p-text(Add connection)").click();
  await page.waitForSelector("#connection-form-title");
  await page.waitForFunction(() => document.activeElement?.closest(".connection-fields label.field")?.textContent.startsWith("Connection name"));
  await page.keyboard.type("Fresh db");
  const hostInput = await page.evaluateHandle(() => [...document.querySelectorAll(".connection-panel label.field")].find((l) => l.firstChild?.textContent?.trim() === "Host").querySelector("input"));
  await hostInput.type("fresh-db.example");
  await page.locator(".connection-panel button ::-p-text(Save connection)").click();
  await page.waitForSelector('[data-testid="connections-scope-note"]');
  assert.match(await page.$eval('[data-testid="connections-scope-note"]', (e) => e.textContent), /^Showing Not in a topology to include .*Fresh db\./);
  await page.waitForFunction(() => [...document.querySelectorAll(".connections .cmap [data-ckey^='database:']")].some((e) => e.textContent.includes("Fresh db")));

  // Z6 F3 and F4: a form chunk that fails shows a failure with Retry (not "Loading" forever); Retry loads it and the name field takes focus.
  state.failAssets = /\/ConnectionFormSections-[^/]+\.js$/;
  await page.setCacheEnabled(false);
  await page.reload({ waitUntil: "networkidle0" });
  await page.waitForSelector(".connections .cmap [data-ckey]");
  await page.locator(".connections .cmap button ::-p-text(Add connection)").click();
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

  assert.deepEqual(h.errors, []);
  console.log("Connections hub browser checks passed.");
} finally {
  await h.close();
}
