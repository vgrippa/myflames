// Pure layout of the Connections map: card order, links, visibility, emphasis
// and line geometry (src/connectionsMapLayout.ts). Run: node test/connections-map-layout.mjs
import assert from "node:assert/strict";
import {
  LINK_ALL_MAX, buildGraph, linkPath, orderData, refKey, relatedKeys, topologyMembers, visibleLinks,
} from "../src/connectionsMapLayout.ts";

const db = (id, name, topology = "") => ({ id, name, target: `u@${name}:3306`, type: "production", read_only: false, topology });
const ssh = (id, name, topology = "") => ({ id, name, target: `root@${name}:22`, auth: "key", topology });
const server = (profile_id, ssh_connection_id, state = "linked") => ({ profile_id, ssh_connection_id, unit: null, state });
const topo = (name, profile_ids, ssh_ids = []) => ({ name, type: "production", read_only: false, profile_ids, ssh_ids });

const data = {
  databases: [db("d3", "zeta"), db("d1", "alpha", "B"), db("d2", "beta", "B"), db("d4", "Gamma", "A")],
  ssh: [ssh("s2", "web"), ssh("s1", "host-a", "B"), ssh("s3", "host-z")],
  servers: [server("d2", "s1"), server("d4", "s2", "stale"), server("d3", "gone", "missing")],
  topologies: [topo("B", ["d1", "d2"], ["s1"]), topo("A", ["d4"])],
};

// refKey
assert.equal(refKey({ kind: "topology", name: "x" }), "topology:x");
assert.equal(refKey({ kind: "server", profile_id: "p" }), "server:p");
assert.equal(refKey({ kind: "ssh", id: "s" }), "ssh:s");
assert.equal(refKey({ kind: "database", id: "d" }), "database:d");

// Membership: lists, the connections' own field, unknown ids dropped, no duplicates.
const members = topologyMembers({ ...data, topologies: [topo("B", ["d1", "nope", "d1"], ["s1"]), topo("A", [])] });
assert.deepEqual(members.get("B"), { databases: ["d1", "d2"], ssh: ["s1"] });
assert.deepEqual(members.get("A"), { databases: ["d4"], ssh: [] });

// Order: topologies by name; servers by topology then the rest; bases follow the servers.
const ordered = orderData(data);
assert.deepEqual(ordered.topologies.map((t) => t.name), ["A", "B"]);
assert.deepEqual(ordered.servers.map((s) => s.profile_id), ["d4", "d2", "d3"]);
assert.deepEqual(ordered.databases.map((d) => d.id), ["d4", "d2", "d3", "d1"]);
assert.deepEqual(ordered.ssh.map((s) => s.id), ["s2", "s1", "s3"]);
// Input is not mutated.
assert.deepEqual(data.topologies.map((t) => t.name), ["B", "A"]);

// Links: a member with a server draws to the server card; the rest to the database card.
const graph = buildGraph(data);
const ids = graph.links.map((l) => l.id).sort();
assert.deepEqual(ids, [
  "server:d2>database:d2", "server:d2>ssh:s1", "server:d3>database:d3", "server:d4>database:d4", "server:d4>ssh:s2",
  "topology:A>server:d4", "topology:B>database:d1", "topology:B>server:d2", "topology:B>ssh:s1",
].sort());
const byId = Object.fromEntries(graph.links.map((l) => [l.id, l]));
assert.equal(byId["server:d4>ssh:s2"].state, "stale");
assert.equal(byId["server:d3>database:d3"].state, "missing");
assert.equal(byId["topology:B>ssh:s1"].state, "linked");
assert.ok(!("server:d3>ssh:gone" in byId), "no line to a deleted SSH connection");

// Relations include topology to a member's database even when the line goes to the server.
assert.deepEqual([...relatedKeys(graph, "database:d2")].sort(), ["database:d2", "server:d2", "topology:B"]);
assert.deepEqual([...relatedKeys(graph, "server:d2")].sort(), ["database:d2", "ssh:s1", "server:d2", "topology:B"].sort());
assert.equal(relatedKeys(graph, null).size, 0);

// Few links: all drawn; the focused card's links emphasized.
let drawn = visibleLinks(graph, null);
assert.equal(drawn.length, graph.links.length);
assert.ok(drawn.every((l) => !l.emphasized));
drawn = visibleLinks(graph, "topology:B");
assert.equal(drawn.length, graph.links.length);
const emph = drawn.filter((l) => l.emphasized).map((l) => l.id).sort();
assert.deepEqual(emph, ["server:d2>database:d2", "server:d2>ssh:s1", "topology:B>database:d1", "topology:B>server:d2", "topology:B>ssh:s1"]);

// Many links: only the focused card's, none without a focus.
const many = { databases: [], ssh: [], servers: [], topologies: [] };
for (let i = 0; i < 30; i++) {
  many.databases.push(db(`d${i}`, `db${i}`, i < 15 ? "T1" : "T2"));
  many.ssh.push(ssh(`s${i}`, `ssh${i}`));
  many.servers.push(server(`d${i}`, `s${i}`));
}
many.topologies.push(topo("T1", many.databases.slice(0, 15).map((d) => d.id)), topo("T2", many.databases.slice(15).map((d) => d.id)));
const big = buildGraph(many);
assert.ok(big.links.length > LINK_ALL_MAX);
assert.equal(visibleLinks(big, null).length, 0);
const one = visibleLinks(big, "server:d3");
assert.deepEqual(one.map((l) => l.id).sort(), ["server:d3>database:d3", "server:d3>ssh:s3", "topology:T1>server:d3"]);
assert.ok(one.every((l) => l.emphasized));
const topoFocus = visibleLinks(big, "topology:T1");
assert.ok(topoFocus.length >= 15 && topoFocus.every((l) => l.emphasized));
// At exactly the limit everything is still drawn.
const limit = { ...big, links: big.links.slice(0, LINK_ALL_MAX) };
assert.equal(visibleLinks(limit, null).length, LINK_ALL_MAX);
assert.equal(visibleLinks({ ...big, links: big.links.slice(0, LINK_ALL_MAX + 1) }, null).length, 0);

// Empty data and a server whose database is gone.
const none = buildGraph({ databases: [], ssh: [], servers: [server("x", "y")], topologies: [] });
assert.equal(none.links.length, 0);
assert.equal(orderData({ databases: [], ssh: [], servers: [], topologies: [] }).servers.length, 0);

// Geometry: bottom centre of the upper box to top centre of the lower one, either argument order.
const upper = { left: 0, top: 0, width: 100, height: 40 };
const lower = { left: 200, top: 100, width: 100, height: 40 };
assert.equal(linkPath(upper, lower), "M50 40C50 70 250 70 250 100");
assert.equal(linkPath(lower, upper), linkPath(upper, lower));
assert.match(linkPath(upper, { ...lower, top: 41 }), /^M50 40C50 52 /);

console.log("connections-map-layout: ok");
