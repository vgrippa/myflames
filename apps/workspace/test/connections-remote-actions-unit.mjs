// Unit tests for Connections area remote service and cluster actions:
// 1. Metadata-only gating for ServerInspector and TopologyInspector (link states,
//    Read-only profiles, Galera-only node SSH, Galera/PXC vs InnoDB Cluster,
//    zero em dashes).
// 2. Metadata-only no-request-on-open and no-request-on-selection contract in
//    ConnectionsInspector, click-to-check/plan wiring, refusal + sudoers_line
//    inline display, late plan token revocation, and revision refresh.
// 3. Revision refresh in RemoteSettings.tsx: Check bumping remote_access.revision
//    updates stored revision so an immediate Save link uses the new revision
//    (and a 409 revision_changed conflict reloads and reports the conflict).
// Run from apps/workspace:
//   node test/connections-remote-actions-unit.mjs
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import vm from "node:vm";
import ts from "typescript";
import { transformWithEsbuild } from "vite";

const modelSrc = await fs.readFile(new URL("../src/connectionsModel.ts", import.meta.url), "utf8");
const identitySrc = await fs.readFile(new URL("../src/connectionsIdentity.ts", import.meta.url), "utf8");
const remoteApiSrc = await fs.readFile(new URL("../src/remoteApi.ts", import.meta.url), "utf8");
const inspectorSrc = await fs.readFile(new URL("../src/ConnectionsInspector.tsx", import.meta.url), "utf8");
const remoteSettingsSrc = await fs.readFile(new URL("../src/RemoteSettings.tsx", import.meta.url), "utf8");

class ApiError extends Error {
  constructor(message, status, data = {}) {
    super(message);
    this.status = status;
    this.code = typeof data.code === "string" ? data.code : "";
    this.data = data;
  }
}

function compileTs(source, filename, mocks = {}) {
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: {
      target: ts.ScriptTarget.ES2020,
      module: ts.ModuleKind.CommonJS,
      jsx: ts.JsxEmit.React,
    },
    fileName: filename,
  });
  const mod = { exports: {} };
  const fn = new Function("exports", "require", "module", outputText);
  fn(
    mod.exports,
    (id) => {
      if (id in mocks) return mocks[id];
      throw new Error(`Unexpected require(${id}) in ${filename}`);
    },
    mod,
  );
  return mod.exports;
}

const model = compileTs(modelSrc, "connectionsModel.ts");
const identity = compileTs(identitySrc, "connectionsIdentity.ts");
const remoteApiMod = compileTs(remoteApiSrc, "remoteApi.ts", {
  "./api": { ApiError, api: async () => ({}) },
});

function assertNoEmDashes(entries, ctx) {
  for (const e of entries) {
    for (const field of [e.label, e.description, e.why_not, e.fix]) {
      if (typeof field === "string") {
        assert.equal(field.includes("\u2014"), false, `${ctx} (${e.id}): no em dash in "${field}"`);
      }
    }
  }
}

// ---- 1. Pure metadata-only gating in connectionsModel.ts --------------------

const dbWritable = { id: "p1", name: "db1", target: "dba@db1:3306", type: "production", read_only: false, topology: "GaleraTopo" };
const dbReadOnly = { id: "p2", name: "db2-ro", target: "dba@db2:3306", type: "production", read_only: true, topology: "GaleraTopo" };
const dbLinked2 = { id: "p3", name: "db3", target: "dba@db3:3306", type: "production", read_only: false, topology: "GaleraTopo" };
const ssh1 = { id: "s1", name: "host1", target: "ops@db1:22", auth: "agent", topology: "GaleraTopo" };
const ssh2 = { id: "s2", name: "host2", target: "ops@db2:22", auth: "agent", topology: "GaleraTopo" };

const srvLinked = { profile_id: "p1", ssh_connection_id: "s1", unit: "mariadb.service", state: "linked", source: "remote" };
const srvStale = { profile_id: "p1", ssh_connection_id: "s1", unit: "mariadb.service", state: "stale", source: "remote" };
const srvMissing = { profile_id: "p1", ssh_connection_id: "s-gone", unit: "mariadb.service", state: "missing", source: "remote" };
const srvGaleraOnly = { profile_id: "p1", ssh_connection_id: "s1", unit: null, state: "linked", source: "galera" };

// 1a. ServerInspector actions: valid writable link enables all 4.
{
  const actions = model.serverServiceActions(srvLinked, dbWritable, ssh1);
  assert.deepEqual(actions.map((a) => a.id), ["check_service", "service_restart", "service_stop", "service_start"]);
  assert.deepEqual(actions.map((a) => a.label), ["Check service", "Restart…", "Stop…", "Start…"]);
  assert.equal(actions.every((a) => a.enabled), true, "valid writable link enables all 4 actions");
  assertNoEmDashes(actions, "server valid writable");
}

// 1b. ServerInspector actions: Read-only profile allows Check service, disables Restart/Stop/Start with reason.
{
  const srvRo = { ...srvLinked, profile_id: "p2", ssh_connection_id: "s2" };
  const actions = model.serverServiceActions(srvRo, dbReadOnly, ssh2);
  assert.equal(actions[0].enabled, true, "Check service stays enabled on Read-only profile with valid link");
  for (const a of actions.slice(1)) {
    assert.equal(a.enabled, false, `${a.id} disabled on Read-only profile`);
    assert.match(a.why_not, /Read-only/);
    assert.match(a.fix, /Turn off Read-only/);
  }
  assertNoEmDashes(actions, "server read-only");
}

// 1c. ServerInspector actions: stale, missing, Galera-only, and deleted SSH disable all 4 with clear reasons.
for (const [label, srv, db, ssh, pattern] of [
  ["stale link", srvStale, dbWritable, ssh1, /stale/i],
  ["missing link", srvMissing, dbWritable, undefined, /deleted/i],
  ["galera-only node SSH", srvGaleraOnly, dbWritable, ssh1, /Galera node SSH/],
  ["linked state with deleted SSH record", srvLinked, dbWritable, undefined, /deleted/i],
  ["missing database", srvLinked, undefined, ssh1, /database connection is not available/i],
]) {
  const actions = model.serverServiceActions(srv, db, ssh);
  assert.equal(actions.length, 4, `${label}: all 4 buttons stay visible`);
  for (const a of actions) {
    assert.equal(a.enabled, false, `${label}: ${a.id} disabled`);
    assert.match(a.why_not, pattern, `${label}: ${a.id} why_not`);
    assert.ok(a.fix && a.fix.length > 0, `${label}: ${a.id} fix`);
  }
  assertNoEmDashes(actions, label);
}

// 1d. TopologyInspector cluster actions: Galera / PXC vs InnoDB Cluster / Replication / unknown.
{
  const topo = { name: "GaleraTopo", type: "production", read_only: false, profile_ids: ["p1", "p3"], ssh_ids: ["s1", "s2"] };
  const servers = new Map([
    ["p1", srvLinked],
    ["p3", { profile_id: "p3", ssh_connection_id: "s2", unit: "mariadb.service", state: "linked", source: "remote" }],
  ]);
  const sshs = new Map([["s1", ssh1], ["s2", ssh2]]);

  for (const kind of ["galera", "pxc"]) {
    const actions = model.topologyRemoteActions(topo, kind, [dbWritable, dbLinked2], servers, sshs);
    assert.deepEqual(actions.map((a) => a.id), ["galera_rolling_restart", "galera_bootstrap"]);
    assert.deepEqual(actions.map((a) => a.label), ["Rolling restart…", "Bootstrap Primary…"]);
    assert.equal(actions.every((a) => a.enabled), true, `${kind}: both cluster actions enabled`);
    assertNoEmDashes(actions, `topology ${kind} ready`);
  }

  // Missing or stale member link disables both cluster actions and names the member.
  const partialServers = new Map([["p1", srvLinked], ["p3", { ...srvStale, profile_id: "p3" }]]);
  const gatedByStale = model.topologyRemoteActions(topo, "galera", [dbWritable, dbLinked2], partialServers, sshs);
  assert.equal(gatedByStale.every((a) => !a.enabled), true);
  assert.match(gatedByStale[0].why_not, /db3 \(stale link\)/);
  assert.match(gatedByStale[1].why_not, /db3 \(stale link\)/);

  // One Read-only member disables Rolling restart (runs on every member); Bootstrap can still target writable member.
  const mixedRoServers = new Map([["p1", srvLinked], ["p2", { ...srvLinked, profile_id: "p2", ssh_connection_id: "s2" }]]);
  const mixedRo = model.topologyRemoteActions(
    { ...topo, profile_ids: ["p1", "p2"], read_only: false },
    "galera",
    [dbWritable, dbReadOnly],
    mixedRoServers,
    sshs,
  );
  assert.equal(mixedRo[0].enabled, false, "rolling restart disabled with any Read-only member");
  assert.match(mixedRo[0].why_not, /db2-ro/);
  assert.equal(mixedRo[1].enabled, true, "bootstrap still targets writable member when topology is not all Read-only");

  // All Read-only topology disables both.
  const allRo = model.topologyRemoteActions(
    { ...topo, profile_ids: ["p2"], read_only: true },
    "galera",
    [dbReadOnly],
    new Map([["p2", { ...srvLinked, profile_id: "p2", ssh_connection_id: "s2" }]]),
    sshs,
  );
  assert.equal(allRo.every((a) => !a.enabled), true);
  assert.match(allRo[0].why_not, /Read-only/);
  assert.match(allRo[1].why_not, /Read-only/);

  // Non-Galera topologies return no Galera cluster-wide actions.
  for (const kind of ["innodb_cluster", "group_replication", "clusterset", "replication", null]) {
    assert.deepEqual(model.topologyRemoteActions(topo, kind, [dbWritable, dbLinked2], servers, sshs), []);
  }
}

// 1e. TopologyInspector per-member actions.
{
  const galeraMember = model.topologyMemberActions("galera", dbWritable, srvLinked, ssh1);
  assert.deepEqual(galeraMember.map((a) => [a.id, a.label, a.enabled]), [
    ["service_restart", "Restart…", true],
    ["service_stop", "Stop…", true],
    ["galera_rejoin", "Start / Rejoin…", true],
  ]);
  assertNoEmDashes(galeraMember, "galera member");

  const icMember = model.topologyMemberActions("innodb_cluster", dbWritable, srvLinked, ssh1);
  assert.deepEqual(icMember.map((a) => [a.id, a.label, a.enabled]), [
    ["ic_restart_member", "Restart…", true],
    ["service_stop", "Stop…", true],
    ["service_start", "Start…", true],
  ]);
  assertNoEmDashes(icMember, "ic member");

  const icUnlinked = model.topologyMemberActions("innodb_cluster", dbWritable, undefined, undefined);
  assert.equal(icUnlinked.every((a) => !a.enabled), true);
  assert.match(icUnlinked[0].why_not, /No SSH connection is linked/);

  const icReadOnly = model.topologyMemberActions("innodb_cluster", dbReadOnly, { ...srvLinked, profile_id: "p2" }, ssh1);
  assert.equal(icReadOnly.every((a) => !a.enabled), true);
  assert.match(icReadOnly[0].why_not, /Read-only/);

  assert.deepEqual(model.topologyMemberActions("replication", dbWritable, srvLinked, ssh1), []);
  assert.deepEqual(model.topologyMemberActions(null, dbWritable, srvLinked, ssh1), []);
}

// 1f. Revision refresh helper (monotonic merge).
assert.equal(model.applyRemoteRevision(1, { profile_id: "p1", revision: 2 }, "p1"), 2);
assert.equal(model.applyRemoteRevision(3, { profile_id: "p1", revision: 1 }, "p1"), 3, "never regresses revision");
assert.equal(model.applyRemoteRevision(1, { profile_id: "p-other", revision: 5 }, "p1"), 1, "ignores other profile");
assert.equal(model.applyRemoteRevision(1, { profile_id: "p1", revision: null }, "p1"), 1);
assert.equal(model.applyRemoteRevision(null, { profile_id: "p1", revision: 4 }, "p1"), 4);

// ---- 2. Interactive ConnectionsInspector harness (zero requests on open/select) ----

async function mountComponentHarness(source, filename, exportName, extraMocks) {
  const jsxSource = (
    await transformWithEsbuild(source, filename, {
      loader: "tsx",
      format: "cjs",
      target: "es2020",
      jsx: "transform",
      jsxFactory: "jsx",
      jsxFragment: "Fragment",
      tsconfigRaw: { compilerOptions: { jsx: "react" } },
    })
  ).code;

  const slots = [];
  const effects = [];
  let cursor = 0;

  const ctx = {
    module: { exports: {} },
    exports: {},
    AbortController,
    window: { setTimeout: () => 1, clearTimeout: () => {} },
    document: {},
    jsx: (type, props, ...children) => ({ type, props: { ...props, children } }),
    Fragment: "fragment",
    require(id) {
      if (id === "react") {
        return {
          useState(initial) {
            const i = cursor++;
            if (!(i in slots)) slots[i] = typeof initial === "function" ? initial() : initial;
            return [
              slots[i],
              (val) => {
                slots[i] = typeof val === "function" ? val(slots[i]) : val;
              },
            ];
          },
          useRef(initial) {
            const i = cursor++;
            if (!(i in slots)) slots[i] = { current: initial };
            return slots[i];
          },
          useId() {
            const i = cursor++;
            if (!(i in slots)) slots[i] = `uid-${i}`;
            return slots[i];
          },
          useEffect(effect, deps) {
            const i = cursor++;
            const prev = slots[i];
            const changed = !prev || !deps || deps.some((v, idx) => v !== prev.deps[idx]);
            if (changed) {
              slots[i] = { deps: deps || [], cleanup: prev?.cleanup };
              effects.push(() => {
                prev?.cleanup?.();
                slots[i].cleanup = effect();
              });
            }
          },
        };
      }
      if (id in extraMocks) return extraMocks[id];
      throw new Error(`Unexpected require(${id}) in ${filename}`);
    },
  };
  vm.runInNewContext(jsxSource, ctx);
  const Component = ctx.module.exports[exportName];

  function render(props) {
    cursor = 0;
    const tree = Component(props);
    while (effects.length) effects.shift()();
    return tree;
  }
  function unmount() {
    for (const slot of slots) {
      if (slot && typeof slot.cleanup === "function") slot.cleanup();
    }
  }
  function expand(node) {
    if (!node || typeof node !== "object") return node;
    if (Array.isArray(node)) return node.map(expand);
    if (typeof node.type === "function") {
      return expand(node.type(node.props || {}));
    }
    if (node.props?.children) {
      return { ...node, props: { ...node.props, children: expand(node.props.children) } };
    }
    return node;
  }
  function findAll(node, pred, out = []) {
    if (!node || typeof node !== "object") return out;
    if (Array.isArray(node)) {
      for (const item of node) findAll(item, pred, out);
      return out;
    }
    if (pred(node)) out.push(node);
    if (node.props?.children) findAll(node.props.children, pred, out);
    return out;
  }
  return { render, unmount, expand, findAll, exports: ctx.module.exports };
}

{
  const networkCalls = { check: [], plan: [], ack: [], revoke: [] };
  const recordedRevs = [];
  let planImpl = async (params) => ({
    schema: "remote-action-plan-1.0",
    action: params.action,
    label: "Planned",
    danger: true,
    profile_id: params.profile_id,
    profile_name: params.profile_id,
    unit: "mariadb.service",
    ssh_target: "ops@db1:22",
    host_key_fingerprint: "SHA256:test",
    runs_as: "root via sudo -n",
    commands: [{ profile_id: params.profile_id, profile_name: params.profile_id, unit: "mariadb.service", argv: [], command: "sudo -n -- systemctl restart mariadb.service" }],
    proof: { mode: "live", status: "proved" },
    sudo: { status: "ok", verb: "restart" },
    cluster_impact: null,
    warnings: [],
    typed_guard: params.profile_id,
    progress_id: "a".repeat(32),
    review_token: `tok-${networkCalls.plan.length}`,
    expires_in: 300,
    policy: { action: "confirm", kind: "risky", connection_type: "production", read_only: false },
  });
  let checkImpl = async (profileId) => ({
    schema: "remote-service-1.1",
    profile_id: profileId,
    revision: 4,
    read_at: "2026-12-08T21:00:00Z",
    ssh: { id: "s1", name: "host1", target: "ops@db1:22", host_key: "trusted" },
    unit: "mariadb.service",
    units: [{ unit: "mariadb.service", load_state: "loaded", active_state: "active" }],
    service: { unit: "mariadb.service", load_state: "loaded", active_state: "active", sub_state: "running", main_pid: 412, started_at: null, restarts: 0, fragment_path: null, timeout_stop_s: 90, timeout_start_s: 90 },
    proof: { status: "proved", detail: "Matched PID.", checks: [] },
    sudo: { status: "ok", detail: "Sudo ok.", sudoers_line: null },
    systemd: true,
    state: "ready",
    reason: null,
    notes: [],
  });

  const remoteCtx = {
    buildConnection: (profileId, groupName) => ({
      name: profileId,
      host: `${profileId}.example`,
      port: 3306,
      user: "dba",
      database: "shop",
      ssl_mode: "REQUIRED",
      profile_id: profileId,
      type: "production",
      read_only: false,
      ...(groupName ? { group_name: groupName } : {}),
    }),
    revisions: {},
    recordRevision: (pid, rev) => {
      recordedRevs.push([pid, rev]);
      remoteCtx.revisions[pid] = Math.max(remoteCtx.revisions[pid] || 0, rev);
    },
    setRevision: (pid, rev) => { remoteCtx.revisions[pid] = rev; },
    clearRevision: (pid) => { delete remoteCtx.revisions[pid]; },
    reloadHub: () => {},
  };

  const inspMocks = {
    "./api": {
      revokeReview: (tok) => networkCalls.revoke.push(tok),
    },
    "./CatalogActions": {
      ActionGroup: "ActionGroup",
    },
    "./Commands": { Commands: "Commands" },
    "./Connections": {
      SafetyTags: "SafetyTags",
      TypeDot: "TypeDot",
      useConnectionsRemote: () => remoteCtx,
    },
    "./components": { Icon: "Icon" },
    "./connectionsModel": model,
    "./connectionsIdentity": identity,
    "./kit": {
      Fields: "Fields",
      InspectorSection: "InspectorSection",
      StatusPill: "StatusPill",
    },
    "./lazy": {
      lazyComponent: () => "RemoteActionSheet",
    },
    "./remoteApi": {
      ...remoteApiMod,
      remoteCheck: async (pid, signal) => {
        networkCalls.check.push({ pid, signal });
        return checkImpl(pid, signal);
      },
      remoteActionPlan: async (params, signal) => {
        networkCalls.plan.push({ params, signal });
        return planImpl(params, signal);
      },
      remoteActionAcknowledge: async (params) => {
        networkCalls.ack.push(params);
        return { acknowledged: true, audit_id: "ack-1" };
      },
    },
  };

  const data = {
    databases: [
      { ...dbWritable, identity: { server_uuid: "u1", cluster_kind: "galera", wsrep_cluster_uuid: "w1", cluster_name: "shop" } },
      { ...dbLinked2, identity: { server_uuid: "u3", cluster_kind: "galera", wsrep_cluster_uuid: "w1", cluster_name: "shop" } },
      { id: "ic1", name: "IC 1", target: "dba@ic1:3306", type: "production", read_only: false, topology: "IcTopo", identity: { server_uuid: "uic1", cluster_kind: "innodb_cluster", cluster_id: "ic-id", gr_group_name: "gr1", cluster_name: "ic", member_role: "primary" } },
    ],
    ssh: [ssh1, ssh2],
    servers: [
      srvLinked,
      { profile_id: "p3", ssh_connection_id: "s2", unit: "mariadb.service", state: "linked", source: "remote" },
      { profile_id: "ic1", ssh_connection_id: "s1", unit: "mysql.service", state: "linked", source: "remote" },
    ],
    topologies: [
      { name: "GaleraTopo", type: "production", read_only: false, profile_ids: ["p1", "p3"], ssh_ids: ["s1", "s2"] },
      { name: "IcTopo", type: "production", read_only: false, profile_ids: ["ic1"], ssh_ids: ["s1"] },
    ],
  };

  const noopActions = Object.fromEntries(
    [
      "onUse", "onEditDatabase", "onLinkSsh", "onEditSsh", "onOpenFiles",
      "onDeleteDatabase", "onDeleteSsh", "onRemoveLink", "onOpenTopology",
      "onEditTopology", "onNewTopology", "onDeleteTopology",
      "onCreateTopologyFrom", "onSelect",
    ].map((k) => [k, () => {}]),
  );

  // 2a. Zero requests on open and across selecting ServerInspector and TopologyInspector.
  const hSrv = await mountComponentHarness(inspectorSrc, "ConnectionsInspector.tsx", "default", inspMocks);
  let srvTree = hSrv.render({
    item: { kind: "server", profile_id: "p1" },
    data,
    activeProfileId: null,
    activeTopology: null,
    actions: noopActions,
  });
  // Unwrap ServerInspector element directly to inspect its rendered children.
  // Because ConnectionsInspector renders <ServerInspector ... />, render ServerInspector via expand.
  // Note: mountComponentHarness runs hooks for one component at a time; test ServerInspector and TopologyInspector cleanly.
  assert.equal(networkCalls.check.length, 0, "no /api/remote/check on opening ConnectionsInspector");
  assert.equal(networkCalls.plan.length, 0, "no /api/remote/action/plan on opening ConnectionsInspector");
  assert.equal(networkCalls.ack.length, 0);
  hSrv.unmount();

  // Extract ServerInspector and TopologyInspector by inspecting ConnectionsInspector's child element.
  const srvChild = Array.isArray(srvTree.props.children) ? srvTree.props.children[0] : srvTree.props.children;
  const ServerInspectorFn = srvChild.type;
  assert.equal(typeof ServerInspectorFn, "function");

  // Mount ServerInspector directly in a hook harness to exercise Check service, plan, refusal, late token revoke, and revision refresh.
  async function runDirect(fn, initialProps) {
    const slots = [];
    const effects = [];
    let cursor = 0;
    const origRequire = inspMocks;
    // Recompile ConnectionsInspector so ServerInspector uses our isolated React hooks!
    const h = await mountComponentHarness(
      inspectorSrc + "\nexport { ServerInspector, TopologyInspector };",
      "ConnectionsInspector.tsx",
      fn,
      origRequire,
    );
    return {
      ...h,
      tree: h.render(initialProps),
    };
  }

  // 2b. ServerInspector: zero requests on mount & selection switch; Check service records revision; Restart plans & opens sheet; refusal shows sudoers_line; late plan revokes token.
  {
    const h = await runDirect("ServerInspector", {
      server: srvLinked,
      data,
      isActive: false,
      busy: false,
      actions: noopActions,
    });
    assert.equal(networkCalls.check.length, 0, "ServerInspector makes zero check calls on mount");
    assert.equal(networkCalls.plan.length, 0, "ServerInspector makes zero plan calls on mount");

    let ag = h.findAll(h.tree, (n) => n.type === "ActionGroup")[0];
    assert.ok(ag, "ServerInspector renders Service actions ActionGroup");
    assert.deepEqual(ag.props.list.map((a) => a.id), ["check_service", "service_restart", "service_stop", "service_start"]);

    // Click Check service -> fires remoteCheck and records bumped revision 4.
    ag.props.onStart(ag.props.list[0]);
    await new Promise(setImmediate);
    let tree = h.render({ server: srvLinked, data, isActive: false, busy: false, actions: noopActions });
    assert.equal(networkCalls.check.length, 1);
    assert.equal(networkCalls.check[0].pid, "p1");
    assert.deepEqual(recordedRevs.at(-1), ["p1", 4], "Check service records bumped revision");
    const section = h.findAll(tree, (n) => n.props?.["data-testid"] === "conn-inspector-service-actions")[0];
    assert.equal(section.props["data-remote-revision"], "4");

    // Click Restart… -> calls remoteActionPlan and mounts RemoteActionSheet.
    ag = h.findAll(tree, (n) => n.type === "ActionGroup")[0];
    ag.props.onStart(ag.props.list[1]);
    await new Promise(setImmediate);
    tree = h.render({ server: srvLinked, data, isActive: false, busy: false, actions: noopActions });
    assert.equal(networkCalls.plan.length, 1);
    assert.equal(networkCalls.plan[0].params.action, "service_restart");
    assert.equal(networkCalls.plan[0].params.profile_id, "p1");
    assert.equal(networkCalls.plan[0].params.connection.group_name, undefined, "ServerInspector plans standalone connection");
    const sheet = h.findAll(tree, (n) => n.type === "RemoteActionSheet")[0];
    assert.ok(sheet, "RemoteActionSheet opens on successful plan");

    // onDone with after_report.revision bumps stored revision to 5.
    sheet.props.onDone({
      schema: "remote-action-result-1.0",
      action: "service_restart",
      status: "done",
      outcome: "ok",
      message: "Restarted.",
      audit_id: 10,
      progress_id: "a".repeat(32),
      steps: [],
      after_report: {
        ...(await checkImpl("p1")),
        revision: 5,
      },
    });
    sheet.props.onClose();
    tree = h.render({ server: srvLinked, data, isActive: false, busy: false, actions: noopActions });
    assert.deepEqual(recordedRevs.at(-1), ["p1", 5], "action onDone records after_report revision");

    // Refusal with sudoers_line renders inline refusal with Commands.
    planImpl = async () => {
      throw new ApiError("Sudo denied for stop.", 400, {
        code: "sudo_denied",
        fix: "Add sudoers rule.",
        sudoers_line: "ops ALL=(root) NOPASSWD: /usr/bin/systemctl stop mariadb.service",
      });
    };
    ag = h.findAll(tree, (n) => n.type === "ActionGroup")[0];
    ag.props.onStart(ag.props.list[2]);
    await new Promise(setImmediate);
    tree = h.render({ server: srvLinked, data, isActive: false, busy: false, actions: noopActions });
    const expanded = h.expand(tree);
    const refusal = h.findAll(expanded, (n) => n.props?.["data-testid"] === "conn-inspector-refusal")[0];
    assert.ok(refusal, "refusal renders inline");
    const cmd = h.findAll(refusal, (n) => n.type === "Commands")[0];
    assert.ok(cmd && /systemctl stop mariadb\.service/.test(cmd.props.text), "refusal includes copyable sudoers_line");

    // Late-arriving plan after switching server revokes review_token immediately.
    let resolveLatePlan;
    planImpl = () => new Promise((res) => { resolveLatePlan = res; });
    ag = h.findAll(tree, (n) => n.type === "ActionGroup")[0];
    ag.props.onStart(ag.props.list[1]);
    tree = h.render({ server: data.servers[1], data, isActive: false, busy: false, actions: noopActions });
    resolveLatePlan({
      schema: "remote-action-plan-1.0",
      action: "service_restart",
      label: "Restart",
      danger: true,
      profile_id: "p1",
      profile_name: "db1",
      unit: "mariadb.service",
      ssh_target: "ops@db1:22",
      host_key_fingerprint: "SHA256:test",
      runs_as: "root via sudo -n",
      commands: [],
      proof: { mode: "live", status: "proved" },
      sudo: { status: "ok", verb: "restart" },
      cluster_impact: null,
      warnings: [],
      typed_guard: "db1",
      progress_id: "b".repeat(32),
      review_token: "tok-late-1",
      expires_in: 300,
      policy: { action: "confirm", kind: "risky", connection_type: "production", read_only: false },
    });
    await new Promise(setImmediate);
    assert.deepEqual(networkCalls.revoke, ["tok-late-1"], "late plan token revoked on selection switch");
    h.unmount();
  }

  // 2c. TopologyInspector: zero requests on open; Galera Rolling restart & Bootstrap Primary (options: {}); IC member Restart uses ic_restart_member.
  {
    const plansBefore = networkCalls.plan.length;
    planImpl = async (params) => ({
      schema: "remote-action-plan-1.0",
      action: params.action,
      label: params.action,
      danger: true,
      profile_id: params.profile_id,
      profile_name: params.profile_id,
      unit: "mariadb.service",
      ssh_target: "ops@db1:22",
      host_key_fingerprint: "SHA256:test",
      runs_as: "root via sudo -n",
      commands: [],
      proof: { mode: "live", status: "proved" },
      sudo: { status: "ok", verb: "restart" },
      cluster_impact: null,
      warnings: [],
      typed_guard: null,
      progress_id: "c".repeat(32),
      review_token: `tok-topo-${networkCalls.plan.length}`,
      expires_in: 300,
      policy: { action: "confirm", kind: "risky", connection_type: "production", read_only: false },
    });

    const hGal = await runDirect("TopologyInspector", {
      topology: data.topologies[0],
      data,
      isActive: false,
      busy: false,
      actions: noopActions,
    });
    assert.equal(networkCalls.plan.length, plansBefore, "TopologyInspector makes zero plan calls on mount");
    const ags = hGal.findAll(hGal.tree, (n) => n.type === "ActionGroup");
    assert.equal(ags.length, 3, "Galera topology has 1 overview ActionGroup + 2 member ActionGroups");
    assert.deepEqual(ags[0].props.list.map((a) => a.id), ["galera_rolling_restart", "galera_bootstrap"]);
    assert.deepEqual(ags[1].props.list.map((a) => a.id), ["service_restart", "service_stop", "galera_rejoin"]);

    // Click Bootstrap Primary… -> plans galera_bootstrap with options: {} (no ack at plan!) and group_name set.
    ags[0].props.onStart(ags[0].props.list[1]);
    await new Promise(setImmediate);
    const bootCall = networkCalls.plan.at(-1).params;
    assert.equal(bootCall.action, "galera_bootstrap");
    assert.equal(bootCall.connection.group_name, "GaleraTopo");
    assert.deepEqual(
      JSON.parse(JSON.stringify(bootCall.options)),
      {},
      "galera_bootstrap sends empty options at plan (ack is run-only)",
    );
    hGal.unmount();

    // InnoDB Cluster topology: no overview Galera buttons; member uses ic_restart_member.
    const hIc = await runDirect("TopologyInspector", {
      topology: data.topologies[1],
      data,
      isActive: false,
      busy: false,
      actions: noopActions,
    });
    const icAgs = hIc.findAll(hIc.tree, (n) => n.type === "ActionGroup");
    assert.equal(icAgs.length, 1, "IC topology has only member ActionGroups (no Galera overview actions)");
    assert.deepEqual(icAgs[0].props.list.map((a) => a.id), ["ic_restart_member", "service_stop", "service_start"]);
    icAgs[0].props.onStart(icAgs[0].props.list[0]);
    await new Promise(setImmediate);
    const icCall = networkCalls.plan.at(-1).params;
    assert.equal(icCall.action, "ic_restart_member");
    assert.equal(icCall.profile_id, "ic1");
    assert.equal(icCall.connection.group_name, "IcTopo");
    hIc.unmount();
  }
}

// ---- 3. RemoteSettings.tsx revision refresh after Check and 409 conflict ----

{
  let serverRevision = 1;
  let forceConflict = false;
  const getCalls = [];
  const saveCalls = [];
  const checkCalls = [];

  const settingsMocks = {
    "./Connections": {
      useConnectionsRemote: () => null,
    },
    "./connectionsModel": model,
    "./connectionsIdentity": identity,
    "./kit": {
      ActionButton: "ActionButton",
      Select: "Select",
      StatusPill: "StatusPill",
    },
    "./filesApi": {
      sshConnections: async () => ({
        connections: [{ id: "s1", name: "host1", host: "db1.example", port: 22, user: "ops", auth: "agent" }],
        known_hosts_file: "",
      }),
    },
    "./remoteApi": {
      ...remoteApiMod,
      remoteAccessGet: async (pid) => {
        getCalls.push(pid);
        return {
          access: {
            profile_id: pid,
            ssh_connection_id: "s1",
            ssh_name: "host1",
            unit: "mysql.service",
            revision: serverRevision,
            valid: true,
          },
          suggestions: [],
        };
      },
      remoteCheck: async (pid) => {
        checkCalls.push(pid);
        // Simulates backend recording last_proved and bumping remote_access.revision.
        serverRevision += 1;
        return {
          schema: "remote-service-1.1",
          profile_id: pid,
          revision: serverRevision,
          read_at: "2026-12-08T21:05:00Z",
          ssh: { id: "s1", name: "host1", target: "ops@db1.example", host_key: "trusted" },
          unit: "mysql.service",
          units: [{ unit: "mysql.service", load_state: "loaded", active_state: "active" }],
          service: { unit: "mysql.service", load_state: "loaded", active_state: "active", sub_state: "running", main_pid: 104, started_at: null, restarts: 0, fragment_path: null, timeout_stop_s: 90, timeout_start_s: 90 },
          proof: { status: "proved", detail: "Matched.", checks: [] },
          sudo: { status: "ok", detail: "ok", sudoers_line: null },
          systemd: true,
          state: "ready",
          reason: null,
          notes: [],
        };
      },
      remoteAccessSave: async (params) => {
        saveCalls.push(params);
        if (forceConflict || params.expect_revision !== serverRevision) {
          forceConflict = false;
          serverRevision += 1;
          throw new ApiError("The remote management link changed elsewhere.", 409, {
            code: "revision_changed",
          });
        }
        serverRevision += 1;
        return {
          access: {
            profile_id: params.profile_id,
            ssh_connection_id: params.ssh_connection_id,
            ssh_name: "host1",
            unit: params.unit,
            revision: serverRevision,
            valid: true,
          },
        };
      },
      remoteAccessDelete: async () => ({ deleted: true }),
    },
  };

  const h = await mountComponentHarness(remoteSettingsSrc, "RemoteSettings.tsx", "RemoteSettingsBody", settingsMocks);
  const props = { profileId: "p1", formKey: 1, saveRev: 0, open: true, onSummary: () => {} };

  // Pure helper checks on applyReportRevision.
  const baseAccess = { profile_id: "p1", ssh_connection_id: "s1", ssh_name: "host1", unit: null, revision: 1, valid: true };
  assert.equal(h.exports.applyReportRevision(baseAccess, { profile_id: "p1", revision: 2 }).revision, 2);
  assert.equal(h.exports.applyReportRevision({ ...baseAccess, revision: 3 }, { profile_id: "p1", revision: 1 }).revision, 3);
  assert.equal(h.exports.applyReportRevision(null, { profile_id: "p1", revision: 2 }), null);

  // Initial load reads revision 1.
  let tree = h.render(props);
  await new Promise(setImmediate);
  tree = h.render(props);
  assert.equal(getCalls.length, 1);

  // Click Check -> backend bumps revision to 2 -> RemoteSettings updates stored revision.
  const findActionBtn = (t, label) =>
    h.findAll(t, (n) => n.type === "ActionButton" && String(n.props.children).includes(label))[0];
  findActionBtn(tree, "Check").props.onClick();
  await new Promise(setImmediate);
  tree = h.render(props);
  assert.equal(checkCalls.length, 1);
  assert.equal(serverRevision, 2);

  // Immediate Save link sends expect_revision: 2 and succeeds without hitting revision_changed!
  findActionBtn(tree, "Save link").props.onClick();
  await new Promise(setImmediate);
  tree = h.render(props);
  assert.equal(saveCalls.length, 1);
  assert.equal(saveCalls[0].expect_revision, 2, "Save link right after Check uses bumped revision 2");
  assert.equal(serverRevision, 3);

  // Genuine 409 revision_changed conflict reloads settings and shows conflict message.
  forceConflict = true;
  const getsBefore = getCalls.length;
  findActionBtn(tree, "Save link").props.onClick();
  await new Promise(setImmediate);
  await new Promise(setImmediate);
  tree = h.render(props);
  assert.ok(getCalls.length > getsBefore, "409 revision_changed reloads via remoteAccessGet");
  const errorEl = h.findAll(tree, (n) => n.props?.className?.includes("form-error") && n.props?.role === "alert")[0];
  assert.ok(errorEl, "conflict alert is shown");
  assert.match(String(errorEl.props.children), /changed elsewhere.*Reloaded/);

  h.unmount();
}

console.log("connections-remote-actions-unit: ok");
