// Pure layout of the Connections map: card order, links, visibility, emphasis
// and line geometry (src/connectionsMapLayout.ts). Run: node test/connections-map-layout.mjs
import assert from "node:assert/strict";
import {
  LANE_CLEAR, LINK_ALL_MAX, NARROW_PX, buildGraph, orderData, refKey, relatedKeys, roundedPath, routeLink, routePoints, topologyMembers, visibleLinks,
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

// Narrow map: only the focused card's links, none without a focus.
assert.equal(NARROW_PX, 600);
assert.equal(visibleLinks(graph, null, true).length, 0);
const narrowDrawn = visibleLinks(graph, "topology:B", true);
assert.ok(narrowDrawn.length > 0 && narrowDrawn.length < graph.links.length && narrowDrawn.every((l) => l.emphasized));
assert.equal(visibleLinks(graph, null, false).length, graph.links.length);

// Geometry: bottom centre of the upper box to top centre of the lower one, either argument order.
// The sideways run is in the gap under the upper card, so the line enters the lower tier
// straight down (never along the lower tier's header row).
const box = (left, top, width = 100, height = 40) => ({ left, top, width, height });
const upper = box(0, 0);
const lower = box(200, 100);
assert.deepEqual(routePoints(upper, lower), [{ x: 50, y: 40 }, { x: 50, y: 44 }, { x: 250, y: 44 }, { x: 250, y: 100 }]);
assert.equal(routeLink(lower, upper), routeLink(upper, lower));
// Straight when nothing is in the way.
assert.deepEqual(routePoints(box(0, 0), box(0, 100)), [{ x: 50, y: 40 }, { x: 50, y: 100 }]);
assert.equal(routeLink(box(0, 0), box(0, 100)), "M50 40L50 100");
// Too close to route: no stub, no crash.
assert.deepEqual(routePoints(box(0, 0), box(0, 44)), [{ x: 50, y: 40 }, { x: 50, y: 44 }]);

// Routing never crosses an obstacle: a card in the straight path pushes the line into a lane beside it.
const crossesBox = (p, q, o) => {
  const x0 = Math.min(p.x, q.x), x1 = Math.max(p.x, q.x), y0 = Math.min(p.y, q.y), y1 = Math.max(p.y, q.y);
  return x0 < o.left + o.width && x1 > o.left && y0 < o.top + o.height && y1 > o.top;
};
const crossesAny = (pts, obstacles) => pts.slice(1).some((p, i) => obstacles.some((o) => crossesBox(pts[i], p, o)));
const top = box(100, 0, 100, 40);
const bottom = box(100, 300, 100, 40);
const mid = box(100, 120, 100, 40); // a card straight between them
const head = box(0, 80, 60, 20); // a heading in the way of the far-left lane
const blocked = [top, bottom, mid, head];
const detour = routePoints(top, bottom, blocked);
assert.ok(detour.length > 2, "the straight line is blocked");
assert.ok(!crossesAny(detour, blocked), "the detour crosses nothing");
assert.deepEqual(detour[0], { x: 150, y: 40 });
assert.deepEqual(detour.at(-1), { x: 150, y: 300 });
// Every segment is axis-aligned.
assert.ok(detour.slice(1).every((p, i) => p.x === detour[i].x || p.y === detour[i].y));
// A full-width obstacle row: the outer lane is always free.
const wall = [top, bottom, box(0, 100, 300, 60)];
const around = routePoints(top, bottom, wall);
assert.ok(!crossesAny(around, wall), "a full-width card row is routed around");
assert.ok(around.some((p) => p.x < 0 || p.x > 300), "through the outer lane");
// A grid: lines pass through the gutters, never over a card in the rows between.
const grid = [];
for (let r = 0; r < 4; r++) for (let c = 0; c < 4; c++) grid.push(box(c * 112, 60 + r * 52, 100, 40));
const g1 = box(56, 0, 100, 40);
const g2 = box(280, 300, 100, 40);
const gridObs = [g1, g2, ...grid];
for (const [a, b] of [[g1, g2], [g1, box(0, 300)], [box(112, 0), box(112, 300)]]) {
  const pts = routePoints(a, b, gridObs);
  assert.ok(!crossesAny(pts, gridObs), "no line over a grid card");
}
// FX-D: a tier's header row (heading with its count, Add button) is crossed only
// with room to spare: obstacles with `clear` keep lanes at least that far away,
// and a line whose lane is over the lower card drops straight into it, never
// running along the header's lower edge. The outer lanes stay free.
{
  const up = box(180, 0, 200, 60);
  const low = box(180, 200, 200, 60);
  const heading = { ...box(0, 150, 150, 20), clear: LANE_CLEAR };
  const add = { ...box(250, 146, 80, 28), clear: LANE_CLEAR };
  const obs = [up, low, heading, add];
  const pts = routePoints(up, low, obs);
  assert.ok(!crossesAny(pts, obs), "the line crosses no card, heading or button");
  const vertical = pts.slice(1).map((p, i) => [pts[i], p]).filter(([a, b]) => a.x === b.x && Math.min(a.y, b.y) < 174 && Math.max(a.y, b.y) > 146);
  assert.equal(vertical.length, 1, `one vertical run through the header row: ${JSON.stringify(pts)}`);
  const x = vertical[0][0].x;
  assert.ok(x <= add.left - LANE_CLEAR || x >= add.left + add.width + LANE_CLEAR, `keeps ${LANE_CLEAR} px from the Add button: ${x}`);
  assert.ok(x >= heading.left + heading.width + LANE_CLEAR || x < heading.left, `keeps ${LANE_CLEAR} px from the heading: ${x}`);
  assert.deepEqual(pts.at(-1), { x, y: 200 }, "drops straight into the lower card under its lane");
  assert.equal(pts.at(-2).x, x, "no horizontal run between the header row and the lower card");
  // A gutter of 24 px between two header rows is crossed in its middle.
  const leftAdd = { ...box(100, 146, 80, 28), clear: LANE_CLEAR };
  const rightHead = { ...box(204, 150, 120, 20), clear: LANE_CLEAR };
  const gutterUp = box(150, 0, 60, 60);
  const gutterLow = box(150, 300, 60, 60);
  const gutter = routePoints(gutterUp, gutterLow, [gutterUp, gutterLow, leftAdd, rightHead]);
  assert.ok(gutter.some((p) => p.x === 192), `the gutter lane is centred: ${JSON.stringify(gutter)}`);
  // With no free interior lane, the outer lane is used (clearance does not apply to it).
  const full = [up, low, { ...box(0, 146, 400, 28), clear: LANE_CLEAR }];
  const outer = routePoints(up, low, full);
  assert.ok(!crossesAny(outer, full) && outer.some((p) => p.x < 0 || p.x > 400), `outer lane: ${JSON.stringify(outer)}`);
}

// Rounded corners keep the end points and stay a single path.
const rounded = roundedPath(detour);
assert.match(rounded, /^M150 40L/);
assert.match(rounded, /L150 300$/);
assert.ok(rounded.includes("Q"));
assert.equal(roundedPath([{ x: 0, y: 0 }, { x: 0, y: 10 }]), "M0 0L0 10");

console.log("connections-map-layout: ok");
