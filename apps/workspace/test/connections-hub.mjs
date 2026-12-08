// Connections area wiring (ConnectionsHub.tsx, Connections.tsx): the Map is the
// default view and the choice is remembered; the List view has the four areas
// in order; a selected item opens the inspector; deleting an SSH connection
// confirms first; a failed server-connection read says so with Retry; the
// topology editor lists database and SSH connections apart and sends ssh_ids.
// The presentational views are replaced by other lanes: this suite uses only
// their contract (rows that can be clicked, the inspector, the sheets).
// Saved metadata only: no database or SSH session is opened. Run after
// npm run build: node test/connections-hub.mjs
import assert from "node:assert/strict";
import { open } from "./perf-harness.mjs";

const seed = `from myflames.workspace_store import WorkspaceStore
import json,sys
s=WorkspaceStore(sys.argv[1]); out=[]
for i,(g,t) in enumerate([("Prod","production"),("Prod","development"),("","production")],1):
 p=s.save('profile', dict(name='Conn %d'%i,host='db%d.example'%i,port=3306,user='dba',database='shop',ssl_mode='REQUIRED',type=t,read_only=False,group=g))
 out.append(p['id'])
print(json.dumps(out))`;
const ssh = [
  { id: "ssh-1", name: "Bastion", host: "bastion.example", port: 22, user: "ops", auth: "agent", key_path: "", has_secret: false, remote_dir: "", local_dir: "", updated: "2026-12-01T00:00:00Z", group: "Prod" },
  { id: "ssh-2", name: "Spare", host: "spare.example", port: null, user: "", auth: "agent", key_path: "", has_secret: false, remote_dir: "", local_dir: "", updated: "2026-12-01T00:00:00Z", group: "" },
];
const calls = { delete: [], groupSave: [], links: 0 };
let linksFail = false;
const extra = {
  "/api/ssh/connections/list": () => ({ status: 200, body: { connections: ssh, known_hosts_file: "" } }),
  "/api/ssh/connections/delete": (body) => { calls.delete.push(body); return { status: 200, body: { deleted: true } }; },
  "/api/remote/access/list": () => { calls.links++; return linksFail ? { status: 500, body: { error: "Synthetic read failure" } } : { status: 200, body: { links: [] } }; },
  "/api/profiles/groups/save": (body) => { calls.groupSave.push(body); return { status: 200, body: { group: body.name, name: body.name, profile_ids: body.profile_ids, updated: [], groups: [], profiles: [] } }; },
};
const h = await open("/api/unused-connections-hub", "connections-hub", extra, { seed, connectionsView: null });
const { page } = h;
try {
  // 1. Map by default, four areas, nothing stored yet.
  await page.waitForSelector(".connections .connections-map");
  assert.equal(await page.evaluate(() => localStorage.getItem("myflames.connections.view")), null);
  const areas = await page.$$eval(".connections .connections-map section", (els) => els.map((e) => e.getAttribute("aria-label")));
  assert.deepEqual(areas, ["Topologies", "Server connections", "Database connections", "SSH connections"]);
  assert.equal(await page.$("#connections-table"), null, "the Map does not draw the table");

  // 2. Selecting a card shows the inspector beside the Map, which stays.
  await page.locator('.connections-map [data-conn-kind="ssh"]').click();
  await page.waitForSelector('[data-testid="connections-inspector"]');
  assert.ok(await page.$(".connections .connections-map"), "the Map stays beside the inspector");

  // 3. Deleting an SSH connection asks first and sends nothing until confirmed.
  await page.locator('[data-testid="connections-inspector"] button ::-p-text(Delete…)').click();
  await page.waitForSelector("dialog.confirm-sheet[open]");
  assert.equal(calls.delete.length, 0);
  await page.locator("dialog.confirm-sheet button ::-p-text(Cancel)").click();
  await page.waitForFunction(() => !document.querySelector("dialog.confirm-sheet[open]"));
  assert.equal(calls.delete.length, 0);
  await page.locator('[data-testid="connections-inspector"] button ::-p-text(Delete…)').click();
  await page.locator("dialog.confirm-sheet button ::-p-text(Delete SSH connection)").click();
  await page.waitForFunction(() => !document.querySelector("dialog.confirm-sheet[open]"));
  assert.deepEqual(calls.delete.map((b) => b.id), ["ssh-1"]);

  // 4. List: the four areas in order, remembered across a reload.
  await page.locator('.connections-view-switch button[data-value="list"]').click();
  await page.waitForSelector("#connections-table");
  assert.equal(await page.evaluate(() => localStorage.getItem("myflames.connections.view")), "list");
  const order = await page.$$eval(".connections .view-main [aria-label]", (els) => els
    .map((e) => e.getAttribute("aria-label")).filter((l) => ["Topologies", "Server connections", "Connections table", "SSH connections"].includes(l)));
  assert.deepEqual(order, ["Topologies", "Server connections", "Connections table", "SSH connections"]);
  assert.ok(await page.$$eval(".connections h3", (els) => els.some((e) => e.textContent.trim() === "Database connections")));
  // 5. A failed server-connection read (the reload reads again) says so, and Retry reads again.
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

  // 6. The topology editor: two lists with their own headings; ssh_ids are sent.
  await page.locator('[data-action="edit-group"]').click();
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
