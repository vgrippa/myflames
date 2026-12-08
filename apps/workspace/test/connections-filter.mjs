// Scope and search of the Connections area (src/connectionsFilter.ts): pure
// functions, no browser. Run: node test/connections-filter.mjs
import assert from "node:assert/strict";
import {
  buildLookup, defaultScope, drawsRef, filterConnections, parseScope, scopeContaining, scopeOptions, sshTopologyName, unsavedShown,
} from "../src/connectionsFilter.ts";

const db = (id, name, topology = "") => ({ id, name, target: `dba@${id}.example:3306`, type: null, read_only: false, topology });
const sh = (id, name, topology = "") => ({ id, name, target: `ops@${id}.example`, auth: "agent", topology });
const data = {
  databases: [db("d1", "Alpha", "Prod"), db("d2", "Beta", "Prod"), db("d3", "Gamma", "Lab"), db("d4", "Delta")],
  ssh: [sh("s1", "Bastion", "Prod"), sh("s2", "Lab host", "Lab"), sh("s3", "Spare"), sh("s4", "Other box")],
  servers: [
    { profile_id: "d1", ssh_connection_id: "s1", unit: "mysqld", state: "linked" },
    { profile_id: "d3", ssh_connection_id: "s4", unit: null, state: "linked" },
    { profile_id: "d4", ssh_connection_id: "s3", unit: "mysql-b", state: "linked" },
  ],
  topologies: [
    { name: "Prod", type: null, read_only: false, profile_ids: ["d1", "d2"], ssh_ids: ["s1"] },
    { name: "Lab", type: null, read_only: false, profile_ids: ["d3"], ssh_ids: ["s2"] },
  ],
};
const ids = (r) => ({
  t: r.topologies.map((x) => x.name), d: r.databases.map((x) => x.id), s: r.servers.map((x) => x.profile_id), h: r.ssh.map((x) => x.id),
});

// Options: the Map never offers "All connections".
assert.deepEqual(scopeOptions(data, "map").map((o) => o.label), ["Lab", "Prod", "Not in a topology"]);
assert.deepEqual(scopeOptions(data, "list").map((o) => o.label), ["All connections", "Lab", "Prod", "Not in a topology"]);
assert.equal(scopeOptions(data, "map").find((o) => o.label === "Prod").detail, "2 database · 1 SSH");
assert.equal(scopeOptions(data, "map").at(-1).detail, "1 database · 2 SSH");

// Scope rules.
assert.deepEqual(ids(filterConnections(data, { kind: "all" }, "")), { t: ["Prod", "Lab"], d: ["d1", "d2", "d3", "d4"], s: ["d1", "d3", "d4"], h: ["s1", "s2", "s3", "s4"] });
assert.deepEqual(ids(filterConnections(data, { kind: "topology", name: "Prod" }, "")), { t: ["Prod"], d: ["d1", "d2"], s: ["d1"], h: ["s1"] });
// A server's SSH connection from another topology comes along.
assert.deepEqual(ids(filterConnections(data, { kind: "topology", name: "Lab" }, "")), { t: ["Lab"], d: ["d3"], s: ["d3"], h: ["s2", "s4"] });
assert.deepEqual(ids(filterConnections(data, { kind: "none" }, "")), { t: [], d: ["d4"], s: ["d4"], h: ["s3", "s4"] });
assert.deepEqual(ids(filterConnections(data, { kind: "topology", name: "Gone" }, "")), { t: [], d: [], s: [], h: [] });

// Search: name and target, case-insensitive, trimmed; empty means no filter.
assert.deepEqual(ids(filterConnections(data, { kind: "all" }, "   ")), ids(data));
assert.deepEqual(ids(filterConnections(data, { kind: "all" }, " ALPHA ")), { t: ["Prod"], d: ["d1"], s: ["d1"], h: [] });
assert.deepEqual(ids(filterConnections(data, { kind: "all" }, "d2.example")), { t: ["Prod"], d: ["d2"], s: [], h: [] });
// An SSH match keeps the server connection that uses it, not its database connection.
assert.deepEqual(ids(filterConnections(data, { kind: "all" }, "bastion")), { t: ["Prod"], d: [], s: ["d1"], h: ["s1"] });
// A unit matches its server connection only.
assert.deepEqual(ids(filterConnections(data, { kind: "all" }, "mysql-b")), { t: [], d: [], s: ["d4"], h: [] });
// A topology name matches its card; a member match keeps the card.
assert.deepEqual(ids(filterConnections(data, { kind: "all" }, "lab")), { t: ["Lab"], d: [], s: [], h: ["s2"] });
// Search stays inside the scope.
assert.deepEqual(ids(filterConnections(data, { kind: "topology", name: "Prod" }, "gamma")), { t: ["Prod"], d: [], s: [], h: [] });
assert.deepEqual(ids(filterConnections(data, { kind: "none" }, "spare")), { t: [], d: [], s: ["d4"], h: ["s3"] });

// Z5: the scope's own topology always shows, even when the search matches none of its fields.
assert.deepEqual(ids(filterConnections(data, { kind: "topology", name: "Lab" }, "zzz")).t, ["Lab"]);
assert.deepEqual(ids(filterConnections(data, { kind: "topology", name: "Prod" }, "delta")).t, ["Prod"]);
// Outside a topology scope the search rule for topology cards stays.
assert.deepEqual(ids(filterConnections(data, { kind: "all" }, "zzz")).t, []);
assert.deepEqual(ids(filterConnections(data, { kind: "none" }, "zzz")).t, []);
// Z5: totals are the scope's data before the search ("N of M": M from the empty query, N after the search).
{
  const scope = { kind: "topology", name: "Prod" };
  const total = filterConnections(data, scope, "");
  const found = filterConnections(data, scope, "nomatch");
  assert.equal(total.topologies.length, 1);
  assert.equal(total.databases.length, 2);
  assert.equal(found.topologies.length, 1);
  assert.equal(found.databases.length, 0);
  assert.equal(filterConnections(data, scope, "alpha").databases.length, 1);
  assert.equal(filterConnections(data, { kind: "all" }, "").databases.length, data.databases.length);
}

// Default scope.
assert.deepEqual(defaultScope(data, "list", null, "Prod"), { kind: "all" });
assert.deepEqual(defaultScope(data, "list", { kind: "topology", name: "Lab" }, null), { kind: "topology", name: "Lab" });
assert.deepEqual(defaultScope(data, "list", { kind: "topology", name: "Gone" }, null), { kind: "all" });
assert.deepEqual(defaultScope(data, "map", { kind: "all" }, "Prod"), { kind: "topology", name: "Prod" });
assert.deepEqual(defaultScope(data, "map", { kind: "topology", name: "Lab" }, "Prod"), { kind: "topology", name: "Lab" });
assert.deepEqual(defaultScope(data, "map", null, "Prod"), { kind: "topology", name: "Prod" });
assert.deepEqual(defaultScope(data, "map", null, null), { kind: "topology", name: "Lab" });
assert.deepEqual(defaultScope(data, "map", { kind: "topology", name: "Gone" }, "Nope"), { kind: "topology", name: "Lab" });
assert.deepEqual(defaultScope({ ...data, topologies: [] }, "map", null, null), { kind: "none" });
assert.deepEqual(defaultScope(data, "map", { kind: "none" }, "Prod"), { kind: "none" });

// N1: a server shown through one side keeps both names through the lookup built from the unfiltered data.
const lookup = buildLookup(data);
{
  const viaDb = filterConnections(data, { kind: "all" }, "ALPHA");
  assert.deepEqual(viaDb.ssh, [], "the filtered arrays lose the SSH side");
  const server = viaDb.servers[0];
  assert.equal(lookup.databases.get(server.profile_id).name, "Alpha");
  assert.equal(lookup.ssh.get(server.ssh_connection_id).name, "Bastion");
  const viaSsh = filterConnections(data, { kind: "all" }, "bastion");
  assert.deepEqual(viaSsh.databases, [], "the filtered arrays lose the database side");
  assert.equal(lookup.databases.get(viaSsh.servers[0].profile_id).target, "dba@d1.example:3306");
  assert.equal(lookup.ssh.get(viaSsh.servers[0].ssh_connection_id).target, "ops@s1.example");
}

// N4: an SSH record whose topology has no database member counts as in no topology.
assert.equal(sshTopologyName("Prod", ["Prod", "Lab"]), "Prod");
assert.equal(sshTopologyName(" Prod ", ["Prod"]), "Prod");
assert.equal(sshTopologyName("Ghost", ["Prod", "Lab"]), "");
assert.equal(sshTopologyName("", ["Prod"]), "");
assert.equal(sshTopologyName(undefined, ["Prod"]), "");
{
  const orphan = { ...data, ssh: [...data.ssh, sh("s5", "Orphan", sshTopologyName("Ghost", ["Prod", "Lab"]))] };
  assert.deepEqual(ids(filterConnections(orphan, { kind: "none" }, "orphan")).h, ["s5"]);
  assert.deepEqual(ids(filterConnections(orphan, { kind: "topology", name: "Prod" }, "orphan")).h, []);
}

// N4: the unsaved in-use row follows scope and search (never inside a topology scope).
assert.equal(unsavedShown({ kind: "all" }, "", "Scratch", "u@h:3306"), true);
assert.equal(unsavedShown({ kind: "none" }, "  ", "Scratch", "u@h:3306"), true);
assert.equal(unsavedShown({ kind: "topology", name: "Prod" }, "", "Scratch", "u@h:3306"), false);
assert.equal(unsavedShown({ kind: "all" }, "SCRAT", "Scratch", "u@h:3306"), true);
assert.equal(unsavedShown({ kind: "all" }, "3306", "Scratch", "u@h:3306"), true);
assert.equal(unsavedShown({ kind: "all" }, "zzz", "Scratch", "u@h:3306"), false);

// N2: the scope that holds an item the current scope or search hides.
assert.equal(scopeContaining(data, { kind: "ssh", id: "s1" }, "map", { kind: "topology", name: "Prod" }, ""), null);
assert.deepEqual(scopeContaining(data, { kind: "ssh", id: "s3" }, "map", { kind: "topology", name: "Prod" }, ""), { scope: { kind: "none" }, clearSearch: false });
assert.deepEqual(scopeContaining(data, { kind: "database", id: "d3" }, "map", { kind: "topology", name: "Prod" }, ""), { scope: { kind: "topology", name: "Lab" }, clearSearch: false });
assert.deepEqual(scopeContaining(data, { kind: "server", profile_id: "d4" }, "map", { kind: "topology", name: "Prod" }, "alpha"), { scope: { kind: "none" }, clearSearch: true });
assert.deepEqual(scopeContaining(data, { kind: "database", id: "d3" }, "list", { kind: "topology", name: "Prod" }, ""), { scope: { kind: "all" }, clearSearch: false });
// Z6 F5: only the search hides an item of the current scope: keep the scope, clear the search.
assert.deepEqual(scopeContaining(data, { kind: "database", id: "d2" }, "list", { kind: "topology", name: "Prod" }, "alpha"), { scope: { kind: "topology", name: "Prod" }, clearSearch: true });
assert.deepEqual(scopeContaining(data, { kind: "ssh", id: "s3" }, "map", { kind: "none" }, "bastion"), { scope: { kind: "none" }, clearSearch: true });
assert.deepEqual(scopeContaining(data, { kind: "database", id: "d3" }, "map", { kind: "topology", name: "Prod" }, "alpha"), { scope: { kind: "topology", name: "Lab" }, clearSearch: true });
assert.equal(scopeContaining(data, { kind: "ssh", id: "gone" }, "map", { kind: "none" }, ""), null);
assert.equal(drawsRef(filterConnections(data, { kind: "none" }, ""), { kind: "ssh", id: "s4" }), true);

assert.deepEqual(parseScope('{"kind":"topology","name":"A"}'), { kind: "topology", name: "A" });
assert.equal(parseScope('{"kind":"topology"}'), null);
assert.equal(parseScope("nope"), null);
console.log("Connections filter checks passed.");
