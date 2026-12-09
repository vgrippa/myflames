// Unit tests for Remote management phases 2-3 client API and RemoteActionSheet:
// 1. Exact request shapes for /api/remote/action/{plan,run,cancel,acknowledge}.
// 2. Typed guard and Galera bootstrap acknowledgement checkbox gating.
// 3. Cancel behavior (pre-run token revocation via /api/review/revoke vs in-flight /cancel).
// 4. Outcome text (done, joining, partial, refused, failed, unknown: may have run)
//    and before/after verification table generation, plus ServiceView block precedence.
// Run from apps/workspace:
//   node test/remote-service-actions-unit.mjs
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import vm from "node:vm";
import ts from "typescript";
import { transformWithEsbuild } from "vite";

const remoteApiSrc = await fs.readFile(new URL("../src/remoteApi.ts", import.meta.url), "utf8");
const sheetSrc = await fs.readFile(new URL("../src/RemoteActionSheet.tsx", import.meta.url), "utf8");
const serviceViewSrc = await fs.readFile(new URL("../src/ServiceView.tsx", import.meta.url), "utf8");

class ApiError extends Error {
  constructor(message, status, data = {}) {
    super(message);
    this.status = status;
    this.code = typeof data.code === "string" ? data.code : "";
    this.data = data;
  }
}

function compileModule(source, filename, mocks) {
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: {
      target: ts.ScriptTarget.ES2020,
      module: ts.ModuleKind.CommonJS,
      jsx: ts.JsxEmit.React,
    },
    fileName: filename,
  });
  const mod = { exports: {} };
  const fn = new Function(
    "exports",
    "require",
    "module",
    "window",
    "document",
    outputText,
  );
  const customRequire = (id) => {
    if (id in mocks) return mocks[id];
    throw new Error(`Unexpected require(${id}) in ${filename}`);
  };
  fn(mod.exports, customRequire, mod, mocks.__window || {}, mocks.__document || {});
  return mod.exports;
}

// ---- 1. Request shapes in remoteApi.ts --------------------------------------

const apiCalls = [];
const remoteApiMod = compileModule(remoteApiSrc, "remoteApi.ts", {
  "./api": {
    ApiError,
    api: async (path, body) => {
      apiCalls.push({ path, body });
      return { ok: true };
    },
  },
});

const conn = {
  profile_id: "p-db1",
  name: "db1-prod",
  host: "db1.example",
  port: 3306,
  user: "ops",
  type: "production",
  read_only: false,
};

await remoteApiMod.remoteActionPlan({
  connection: conn,
  profile_id: "p-db1",
  action: "service_restart",
});
assert.equal(apiCalls.at(-1).path, "remote/action/plan");
assert.deepEqual(Object.keys(apiCalls.at(-1).body).sort(), [
  "action",
  "connection",
  "options",
  "profile_id",
]);
assert.deepEqual(apiCalls.at(-1).body.options, {});

await remoteApiMod.remoteActionPlan({
  connection: conn,
  profile_id: "p-db1",
  action: "galera_bootstrap",
  options: { ack: "no_separate_bootstrap" },
});
assert.deepEqual(apiCalls.at(-1).body.options, { ack: "no_separate_bootstrap" });

await remoteApiMod.remoteActionRun({
  connection: conn,
  profile_id: "p-db1",
  action: "service_restart",
  review_token: "tok-1",
  typed: null,
  progress_id: "a".repeat(32),
});
assert.equal(apiCalls.at(-1).path, "remote/action/run");
assert.deepEqual(Object.keys(apiCalls.at(-1).body).sort(), [
  "action",
  "connection",
  "options",
  "profile_id",
  "progress_id",
  "review_token",
  "typed",
]);
assert.equal(apiCalls.at(-1).body.typed, null);
assert.deepEqual(apiCalls.at(-1).body.options, {});

await remoteApiMod.remoteActionCancel({
  connection: conn,
  profile_id: "p-db1",
  progress_id: "a".repeat(32),
});
assert.equal(apiCalls.at(-1).path, "remote/action/cancel");
assert.deepEqual(Object.keys(apiCalls.at(-1).body).sort(), [
  "connection",
  "profile_id",
  "progress_id",
]);

await remoteApiMod.remoteActionAcknowledge({
  connection: conn,
  profile_id: "p-db1",
});
assert.equal(apiCalls.at(-1).path, "remote/action/acknowledge");
assert.deepEqual(Object.keys(apiCalls.at(-1).body).sort(), ["connection", "profile_id"]);

const refusalInfo = remoteApiMod.remoteActionErrorInfo(
  new ApiError("Sudo denied", 400, {
    code: "sudo_denied",
    fix: "Grant sudoers",
    sudoers_line: "ops ALL=(root) NOPASSWD: /usr/bin/systemctl stop mysql.service",
  }),
);
assert.equal(refusalInfo.unknownOutcome, false);
assert.equal(refusalInfo.code, "sudo_denied");
assert.equal(refusalInfo.fix, "Grant sudoers");
assert.match(refusalInfo.sudoers_line, /systemctl stop/);

const unknown500Info = remoteApiMod.remoteActionErrorInfo(
  new ApiError("Post-spawn parse failure", 500, {
    status: "unknown",
    outcome: "unknown",
    audit_id: 77,
    progress_id: "p".repeat(32),
  }),
);
assert.equal(unknown500Info.unknownOutcome, true);
assert.equal(unknown500Info.audit_id, 77);

const droppedInfo = remoteApiMod.remoteActionErrorInfo(new Error("Network dropped"));
assert.equal(droppedInfo.unknownOutcome, true);

// ---- 2. Guard, checkbox gating, outcome text, before/after table -------------

function makePlan(overrides = {}) {
  return {
    schema: "remote-action-plan-1.0",
    action: "service_restart",
    label: "Restart service",
    danger: true,
    profile_id: "p-db1",
    profile_name: "db1-prod",
    unit: "mysql.service",
    ssh_target: "ops@db1.example:22",
    host_key_fingerprint: "SHA256:abc123",
    runs_as: "root via sudo -n",
    commands: [
      {
        profile_id: "p-db1",
        profile_name: "db1-prod",
        unit: "mysql.service",
        argv: ["sudo", "-n", "--", "systemctl", "restart", "mysql.service"],
        command: "sudo -n -- systemctl restart mysql.service",
      },
    ],
    proof: {
      mode: "live",
      status: "proved",
      detail: "Matched PID and start time.",
      main_pid: 104,
      started_at: "2026-12-08T19:00:00Z",
      fragment_path: "/usr/lib/systemd/system/mysql.service",
      timeout_stop_s: 90,
      timeout_start_s: 90,
      checks: [
        { id: "pid", ok: true, detail: "PID 104 matched" },
        { id: "start_time", ok: true, detail: "Start time matched" },
        { id: "hostname", ok: true, detail: "Hostname matched" },
      ],
    },
    sudo: {
      status: "ok",
      verb: "restart",
      detail: "ok",
      sudoers_line: "ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart mysql.service",
      matched_command: "/usr/bin/systemctl restart mysql.service",
    },
    cluster_impact: null,
    warnings: [],
    typed_guard: "db1-prod",
    progress_id: "a".repeat(32),
    review_token: "tok-plan-1",
    expires_in: 300,
    policy: {
      action: "confirm",
      kind: "risky",
      connection_type: "production",
      read_only: false,
      title: "Production",
      text: "Type the connection name to confirm.",
    },
    ...overrides,
  };
}

const sheetHelpers = compileModule(sheetSrc, "RemoteActionSheet.tsx", {
  react: {
    useEffect: () => {},
    useId: () => "id-1",
    useRef: (v) => ({ current: v }),
    useState: (v) => [typeof v === "function" ? v() : v, () => {}],
    default: { createElement: () => null },
  },
  "react-dom": { createPortal: (node) => node },
  "./api": { api: async () => ({}), revokeReview: () => {}, ApiError },
  "./Commands": { Commands: "Commands" },
  "./Connections": { ConnectionTypeBand: "ConnectionTypeBand", TYPE_LABEL: { production: "Production", development: "Development" } },
  "./kit": { Checkbox: "Checkbox", Disclosure: "Disclosure", Fields: "Fields", StatusPill: "StatusPill", useFocusScope: () => {} },
  "./remoteApi": remoteApiMod,
  "./service.css": {},
});

const prodPlan = makePlan();
assert.equal(sheetHelpers.requiresBootstrapAck(prodPlan), false);
assert.equal(
  sheetHelpers.canConfirmRemoteAction({ plan: prodPlan, typed: "", ackChecked: false, running: false }),
  false,
  "production plan requires exact typed guard",
);
assert.equal(
  sheetHelpers.canConfirmRemoteAction({ plan: prodPlan, typed: "db1-prod ", ackChecked: false, running: false }),
  false,
);
assert.equal(
  sheetHelpers.canConfirmRemoteAction({ plan: prodPlan, typed: "db1-prod", ackChecked: false, running: false }),
  true,
);
assert.equal(
  sheetHelpers.canConfirmRemoteAction({
    plan: prodPlan,
    typed: "db1-prod",
    ackChecked: false,
    running: false,
    blocked: "Stale report",
  }),
  false,
);
assert.equal(
  sheetHelpers.canConfirmRemoteAction({ plan: prodPlan, typed: "db1-prod", ackChecked: false, running: true }),
  false,
);

const devPlan = makePlan({
  typed_guard: null,
  policy: { action: "confirm", kind: "risky", connection_type: "development", read_only: false },
});
assert.equal(
  sheetHelpers.canConfirmRemoteAction({ plan: devPlan, typed: "", ackChecked: false, running: false }),
  true,
  "development single-node plan needs no typed guard",
);

const bootDevPlan = makePlan({
  action: "galera_bootstrap",
  label: "Bootstrap Galera Primary",
  typed_guard: null,
  cluster_impact: {
    kind: "galera",
    action: "galera_bootstrap",
    flavor: "mariadb",
    seqno: 250,
    safe_to_bootstrap: true,
    quorum_before: false,
    quorum_after: true,
    requires_ack: "no_separate_bootstrap",
    acknowledgement: "Confirm no separate bootstrap.",
  },
});
assert.equal(sheetHelpers.requiresBootstrapAck(bootDevPlan), true);
assert.equal(
  sheetHelpers.canConfirmRemoteAction({ plan: bootDevPlan, typed: "", ackChecked: false, running: false }),
  false,
  "bootstrap requires acknowledgement checkbox even on development",
);
assert.equal(
  sheetHelpers.canConfirmRemoteAction({ plan: bootDevPlan, typed: "", ackChecked: true, running: false }),
  true,
);
assert.deepEqual(sheetHelpers.effectiveRemoteRunOptions(bootDevPlan, false), { ack: false });
assert.deepEqual(sheetHelpers.effectiveRemoteRunOptions(bootDevPlan, true), {
  ack: "no_separate_bootstrap",
});

const bootProdPlan = makePlan({
  ...bootDevPlan,
  typed_guard: "db1-prod",
});
assert.equal(
  sheetHelpers.canConfirmRemoteAction({ plan: bootProdPlan, typed: "db1-prod", ackChecked: false, running: false }),
  false,
);
assert.equal(
  sheetHelpers.canConfirmRemoteAction({ plan: bootProdPlan, typed: "", ackChecked: true, running: false }),
  false,
);
assert.equal(
  sheetHelpers.canConfirmRemoteAction({ plan: bootProdPlan, typed: "db1-prod", ackChecked: true, running: false }),
  true,
);

const rollingPlan = makePlan({
  action: "galera_rolling_restart",
  label: "Rolling restart Galera cluster",
  typed_guard: "prod-topo",
  commands: [
    { profile_id: "p1", profile_name: "galera-1", unit: "mariadb.service", argv: ["sudo", "-n", "--", "systemctl", "restart", "mariadb.service"], command: "sudo -n -- systemctl restart mariadb.service" },
    { profile_id: "p2", profile_name: "galera-2", unit: "mariadb.service", argv: ["sudo", "-n", "--", "systemctl", "restart", "mariadb.service"], command: "sudo -n -- systemctl restart mariadb.service" },
  ],
  proof: {
    mode: "live",
    status: "proved",
    detail: "All 2 Galera members passed live same-machine proof.",
    nodes: [
      { profile_id: "p1", profile_name: "galera-1", proof: { mode: "live", status: "proved", main_pid: 101 } },
      { profile_id: "p2", profile_name: "galera-2", proof: { mode: "live", status: "proved", main_pid: 202 } },
    ],
  },
  cluster_impact: {
    kind: "galera",
    action: "galera_rolling_restart",
    topology: "prod-topo",
    cluster_size: 2,
    weight_before: 3,
    weight_after: 2,
    quorum_before: true,
    quorum_after: true,
    order: ["p1", "p2"],
    nodes: [],
  },
});
assert.deepEqual(
  sheetHelpers.effectiveRemoteRunOptions(rollingPlan, false, { order: ["p1", "p2"] }),
  { order: ["p1", "p2"] },
);
assert.equal(
  sheetHelpers.canConfirmRemoteAction({ plan: rollingPlan, typed: "db1-prod", ackChecked: false, running: false }),
  false,
);
assert.equal(
  sheetHelpers.canConfirmRemoteAction({ plan: rollingPlan, typed: "prod-topo", ackChecked: false, running: false }),
  true,
);

// Outcome text checks (and zero em dashes).
for (const [label, result, expectTone, expectLabel, expectFragment] of [
  [
    "done",
    {
      schema: "remote-action-result-1.0",
      action: "service_restart",
      status: "done",
      outcome: "ok",
      message: "Service restarted and proved.",
      audit_id: 1,
      progress_id: "a".repeat(32),
      steps: [{ profile_id: "p-db1", unit: "mysql.service", command: "cmd", exit_code: 0, outcome: "ok", output: "", truncated: false, reason: null, verification: { state: "verified", main_pid: 208, sql_answered: true, proof_status: "proved" } }],
      after_report: null,
    },
    "ok",
    "Done",
    /restarted and proved/,
  ],
  [
    "joining",
    {
      schema: "remote-action-result-1.0",
      action: "galera_rejoin",
      status: "done",
      outcome: "ok",
      message: "Still receiving SST.",
      audit_id: 2,
      progress_id: "a".repeat(32),
      steps: [{ profile_id: "p-db1", unit: "mariadb.service", command: "cmd", exit_code: 0, outcome: "ok", output: "", truncated: false, reason: null, verification: { state: "joining", detail: "Still joining" } }],
      after_report: null,
    },
    "watch",
    "Done (still syncing)",
    /Still receiving SST/,
  ],
  [
    "partial",
    {
      schema: "remote-action-result-1.0",
      action: "galera_rolling_restart",
      status: "partial",
      outcome: "timeout",
      message: "Stopped after node 1 failed verification.",
      audit_id: 3,
      progress_id: "a".repeat(32),
      steps: [],
      after_report: null,
    },
    "problem",
    "Partial",
    /Stopped after node 1/,
  ],
  [
    "refused",
    {
      schema: "remote-action-result-1.0",
      action: "service_stop",
      status: "refused",
      outcome: "galera_quorum_loss",
      message: "Refused; nothing was run.",
      audit_id: 4,
      progress_id: "a".repeat(32),
      steps: [],
      after_report: null,
    },
    "unknown",
    "Nothing sent",
    /Refused/,
  ],
  [
    "unknown",
    {
      schema: "remote-action-result-1.0",
      action: "service_restart",
      status: "unknown",
      outcome: "unknown",
      message: "SSH connection dropped after start.",
      audit_id: 5,
      progress_id: "a".repeat(32),
      steps: [],
      after_report: null,
    },
    "watch",
    "Outcome unknown",
    /may have run/i,
  ],
]) {
  const s = sheetHelpers.remoteOutcomeSummary(result);
  assert.equal(s.tone, expectTone, `${label}: tone`);
  assert.equal(s.label, expectLabel, `${label}: label`);
  assert.match(s.detail, expectFragment, `${label}: detail`);
  assert.equal(s.detail.includes("\u2014"), false, `${label}: no em dash`);
}

// Before/after table checks.
const restartRows = sheetHelpers.buildBeforeAfterRows(prodPlan, {
  schema: "remote-action-result-1.0",
  action: "service_restart",
  status: "done",
  outcome: "ok",
  message: "Restarted.",
  audit_id: 1,
  progress_id: "a".repeat(32),
  steps: [
    {
      profile_id: "p-db1",
      unit: "mysql.service",
      command: prodPlan.commands[0].command,
      exit_code: 0,
      outcome: "ok",
      output: "",
      truncated: false,
      reason: null,
      verification: {
        state: "verified",
        active_state: "active",
        sub_state: "running",
        main_pid: 512,
        started_at: "2026-12-08T19:05:00Z",
        sql_answered: true,
        proof_status: "proved",
      },
    },
  ],
  after_report: null,
});
assert.deepEqual(restartRows.find((r) => r.what === "Main PID"), {
  what: "Main PID",
  before: "104",
  after: "512",
});
assert.deepEqual(restartRows.find((r) => r.what === "SQL"), {
  what: "SQL",
  before: "Answering",
  after: "Answering",
});

const rollingRows = sheetHelpers.buildBeforeAfterRows(rollingPlan, {
  schema: "remote-action-result-1.0",
  action: "galera_rolling_restart",
  status: "partial",
  outcome: "error",
  message: "Stopped at node 2.",
  audit_id: 8,
  progress_id: "a".repeat(32),
  steps: [
    { profile_id: "p1", unit: "mariadb.service", command: "cmd1", exit_code: 0, outcome: "ok", output: "", truncated: false, reason: null, verification: { state: "verified", main_pid: 111, cluster_status: "Primary", local_state: 4 } },
    { profile_id: "p2", unit: "mariadb.service", command: "cmd2", exit_code: 1, outcome: "not_sent", output: "", truncated: false, reason: "Aborted", verification: null },
  ],
  after_report: null,
});
assert.equal(rollingRows.length, 2);
assert.match(rollingRows[0].after, /Primary \(Synced\) \(PID 111\)/);
assert.match(rollingRows[1].after, /Not sent \(PID 202\)/);

// ---- 3. Interactive RemoteActionSheet cancel, token revocation, unknown -----

async function mountSheetHarness({
  runImpl,
  progressImpl,
  cancelImpl,
  plan: customPlan,
  realTimers = false,
}) {
  const revoked = [];
  const posted = [];
  const doneResults = [];
  let closed = 0;

  const jsxSource = (
    await transformWithEsbuild(sheetSrc, "RemoteActionSheet.tsx", {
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
    window: {
      setInterval: realTimers ? globalThis.setInterval.bind(globalThis) : () => 1,
      clearInterval: realTimers ? globalThis.clearInterval.bind(globalThis) : () => {},
      setTimeout: realTimers ? globalThis.setTimeout.bind(globalThis) : () => 1,
      clearTimeout: realTimers ? globalThis.clearTimeout.bind(globalThis) : () => {},
      dispatchEvent: () => {},
      CustomEvent: function CustomEvent(type, init) {
        this.type = type;
        this.detail = init?.detail;
      },
    },
    document: { body: "body" },
    Date,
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
      if (id === "react-dom") return { createPortal: (node) => node };
      if (id === "./api") {
        return {
          ApiError,
          api: async (path, body) => {
            posted.push({ path, body });
            if (path === "remote/action/run") return runImpl(body);
            if (path === "live/action/progress") return progressImpl ? progressImpl(body) : {};
            if (path === "remote/action/cancel") return cancelImpl ? cancelImpl(body) : { cancelled: true };
            return {};
          },
          revokeReview: (tok) => {
            revoked.push(tok);
          },
        };
      }
      if (id === "./remoteApi") {
        return compileModule(remoteApiSrc, "remoteApi.ts", {
          "./api": {
            ApiError,
            api: async (path, body) => {
              posted.push({ path, body });
              if (path === "remote/action/run") return runImpl(body);
              if (path === "live/action/progress") return progressImpl ? progressImpl(body) : {};
              if (path === "remote/action/cancel") return cancelImpl ? cancelImpl(body) : { cancelled: true };
              return { cancelled: true };
            },
          },
        });
      }
      if (id === "./Commands") return { Commands: "Commands" };
      if (id === "./Connections") {
        return {
          ConnectionTypeBand: "ConnectionTypeBand",
          TYPE_LABEL: { production: "Production", development: "Development" },
        };
      }
      if (id === "./kit") {
        return {
          Checkbox: "Checkbox",
          Disclosure: "Disclosure",
          Fields: "Fields",
          StatusPill: "StatusPill",
          useFocusScope: () => {},
        };
      }
      if (id === "./service.css") return {};
      throw new Error(`Unexpected require(${id})`);
    },
  };
  vm.runInNewContext(jsxSource, ctx);
  const Component = ctx.module.exports.RemoteActionSheet;
  const plan = customPlan || makePlan();
  function render(overridePlan = plan) {
    cursor = 0;
    const tree = Component({
      plan: overridePlan,
      connection: conn,
      onDone: (r) => doneResults.push(r),
      onClose: () => {
        closed += 1;
      },
    });
    while (effects.length) effects.shift()();
    return tree;
  }
  function unmount() {
    for (const slot of slots) {
      if (slot && typeof slot.cleanup === "function") slot.cleanup();
    }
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
  function textOf(node) {
    if (node === null || node === undefined || typeof node === "boolean") return "";
    if (typeof node === "string" || typeof node === "number") return String(node);
    if (Array.isArray(node)) return node.map(textOf).join(" ");
    if (typeof node === "object" && node.props) {
      const parts = [];
      if (node.props.label) parts.push(String(node.props.label));
      if (node.props.children) parts.push(textOf(node.props.children));
      return parts.join(" ");
    }
    return "";
  }
  return { render, unmount, findAll, textOf, revoked, posted, doneResults, getClosed: () => closed };
}

// 3a. Cancel before confirming revokes token via /api/review/revoke and sends nothing.
{
  const h = await mountSheetHarness({ runImpl: async () => ({}) });
  const tree = h.render();
  const cancelBtn = h
    .findAll(tree, (n) => n.type === "button" && h.textOf(n).includes("Cancel"))[0];
  assert.ok(cancelBtn, "pre-run Cancel button present");
  cancelBtn.props.onClick();
  assert.deepEqual(h.revoked, ["tok-plan-1"], "Cancel before run revokes token");
  assert.equal(h.getClosed(), 1);
  assert.equal(h.posted.length, 0, "no /run or /cancel posted");
  h.unmount();
  assert.deepEqual(h.revoked, ["tok-plan-1"], "token revoked only once across unmount");
}

// 3b. In-flight Cancel calls /api/remote/action/cancel and does not revoke token.
{
  let resolveRun;
  const h = await mountSheetHarness({
    runImpl: () =>
      new Promise((res) => {
        resolveRun = res;
      }),
  });
  let tree = h.render();
  const typedInput = h.findAll(tree, (n) => n.type === "input")[0];
  typedInput.props.onChange({ target: { value: "db1-prod" } });
  tree = h.render();
  const confirmBtn = h
    .findAll(tree, (n) => n.type === "button" && h.textOf(n).includes("Restart service"))[0];
  assert.equal(confirmBtn.props.disabled, false, "typed guard enables Confirm");
  confirmBtn.props.onClick();
  tree = h.render();
  assert.equal(h.posted[0].path, "remote/action/run");
  const liveCancel = h
    .findAll(tree, (n) => n.type === "button" && h.textOf(n).includes("Cancel"))[0];
  assert.ok(liveCancel && !liveCancel.props.disabled, "live Cancel is active while running");
  liveCancel.props.onClick();
  tree = h.render();
  assert.equal(h.posted[1].path, "remote/action/cancel");
  assert.deepEqual(
    JSON.parse(JSON.stringify(h.posted[1].body)),
    JSON.parse(
      JSON.stringify({
        connection: conn,
        profile_id: "p-db1",
        progress_id: "a".repeat(32),
      }),
    ),
  );
  const cancellingBtn = h
    .findAll(tree, (n) => n.type === "button" && h.textOf(n).includes("Cancelling"))[0];
  assert.equal(cancellingBtn.props.disabled, true);
  assert.deepEqual(h.revoked, [], "consumed/running token is never revoked");

  resolveRun({
    schema: "remote-action-result-1.0",
    action: "service_restart",
    status: "refused",
    outcome: "cancelled",
    message: "Cancelled before SSH started. Nothing was run.",
    audit_id: 11,
    progress_id: "a".repeat(32),
    steps: [{ profile_id: "p-db1", unit: "mysql.service", command: "sudo -n -- systemctl restart mysql.service", exit_code: null, outcome: "not_sent", output: "", truncated: false, reason: "Cancelled before SSH started. Nothing was run.", verification: null }],
    after_report: null,
  });
  await new Promise(setImmediate);
  tree = h.render();
  assert.equal(h.doneResults.length, 1);
  assert.match(h.textOf(tree), /Nothing sent/);
  assert.match(h.textOf(tree), /Open the Audit log/);
  h.unmount();
}

// 3c. HTTP 500 RunOutcomeUnknown renders Outcome unknown + may have run (never Refused).
{
  const h = await mountSheetHarness({
    runImpl: async () => {
      throw new ApiError("Parse failed after start", 500, {
        status: "unknown",
        outcome: "unknown",
        audit_id: 99,
        progress_id: "a".repeat(32),
      });
    },
  });
  let tree = h.render();
  h.findAll(tree, (n) => n.type === "input")[0].props.onChange({ target: { value: "db1-prod" } });
  tree = h.render();
  h.findAll(tree, (n) => n.type === "button" && h.textOf(n).includes("Restart service"))[0].props.onClick();
  await new Promise(setImmediate);
  tree = h.render();
  assert.equal(h.doneResults.length, 1);
  assert.equal(h.doneResults[0].status, "unknown");
  const fullText = h.textOf(tree);
  assert.match(fullText, /Outcome unknown/);
  assert.match(fullText, /may have run/i);
  assert.doesNotMatch(fullText, /Nothing sent/);
  h.unmount();
}

// 3d. Bootstrap ack checkbox gating + { ack: "no_separate_bootstrap" } in /run.
{
  const h = await mountSheetHarness({
    runImpl: async () => ({
      schema: "remote-action-result-1.0",
      action: "galera_bootstrap",
      status: "done",
      outcome: "ok",
      message: "Bootstrapped Primary.",
      audit_id: 21,
      progress_id: "b".repeat(32),
      steps: [{ profile_id: "p-db1", unit: "mariadb.service", command: "sudo -n -- galera_new_cluster", exit_code: 0, outcome: "ok", output: "", truncated: false, reason: null, verification: { state: "verified", main_pid: 310, sql_answered: true, proof_status: "proved", cluster_status: "Primary", local_state: 4, cluster_size: 1 } }],
      after_report: null,
    }),
  });
  const bPlan = makePlan({
    action: "galera_bootstrap",
    label: "Bootstrap Galera Primary",
    unit: "mariadb.service",
    typed_guard: null,
    progress_id: "b".repeat(32),
    commands: [{ profile_id: "p-db1", profile_name: "db1-prod", unit: "mariadb.service", argv: ["sudo", "-n", "--", "galera_new_cluster"], command: "sudo -n -- galera_new_cluster" }],
    proof: { mode: "last_proved", status: "proved", detail: "Matched last_proved.", last_proved: { proved_at: "2026-12-08T10:00:00Z", unit: "mariadb.service", ssh_connection_id: "s1", host_key_fingerprint: "SHA256:abc123", hostname: "db1", valid: true } },
    cluster_impact: { kind: "galera", action: "galera_bootstrap", flavor: "mariadb", seqno: 250, safe_to_bootstrap: true, quorum_before: false, quorum_after: true, requires_ack: "no_separate_bootstrap", acknowledgement: "Confirm no separate bootstrap.", nodes: [{ profile_id: "p-db1", profile_name: "db1-prod", unit: "mariadb.service", state_uuid: "uuid-1", seqno: 250, safe_to_bootstrap: true, has_gvwstate: false }] },
  });
  let tree = h.render(bPlan);
  let confirmBtn = h.findAll(tree, (n) => n.type === "button" && h.textOf(n).includes("Bootstrap Galera Primary"))[0];
  assert.equal(confirmBtn.props.disabled, true, "bootstrap Confirm disabled until ack checkbox checked");
  const cb = h.findAll(tree, (n) => n.type === "Checkbox")[0];
  assert.ok(cb, "bootstrap ack Checkbox rendered");
  cb.props.onChange(true);
  tree = h.render(bPlan);
  confirmBtn = h.findAll(tree, (n) => n.type === "button" && h.textOf(n).includes("Bootstrap Galera Primary"))[0];
  assert.equal(confirmBtn.props.disabled, false, "bootstrap Confirm enabled after ack checked");
  confirmBtn.props.onClick();
  await new Promise(setImmediate);
  assert.deepEqual(JSON.parse(JSON.stringify(h.posted[0].body.options)), { ack: "no_separate_bootstrap" });
  h.unmount();
}

// 3e. HTTP 400 pending_audit refusal offers Acknowledge unknown outcome.
{
  const h = await mountSheetHarness({
    runImpl: async () => {
      throw new ApiError("Pending host-command audit blocks new action.", 400, {
        code: "pending_audit",
        fix: "Acknowledge abandoned claim.",
        sudoers_line: null,
      });
    },
  });
  let tree = h.render();
  h.findAll(tree, (n) => n.type === "input")[0].props.onChange({ target: { value: "db1-prod" } });
  tree = h.render();
  h.findAll(tree, (n) => n.type === "button" && h.textOf(n).includes("Restart service"))[0].props.onClick();
  await new Promise(setImmediate);
  tree = h.render();
  assert.match(h.textOf(tree), /Nothing sent/);
  const ackBtn = h.findAll(tree, (n) => n.type === "button" && h.textOf(n).includes("Acknowledge unknown outcome"))[0];
  assert.ok(ackBtn, "pending_audit refusal offers Acknowledge unknown outcome button");
  ackBtn.props.onClick();
  await new Promise(setImmediate);
  tree = h.render();
  assert.equal(h.posted.at(-1).path, "remote/action/acknowledge");
  h.unmount();
}

// 3f (R7). Verification state "failed" renders problem tone + Failed label (even if status is done).
{
  for (const [label, status, outcome] of [
    ["rejoin failed", "failed", "failed"],
    ["verification failed with done status", "done", "ok"],
  ]) {
    const s = sheetHelpers.remoteOutcomeSummary({
      schema: "remote-action-result-1.0",
      action: "galera_rejoin",
      status,
      outcome,
      message: "Galera state transfer failed (Joining: State Transfer failed).",
      audit_id: 31,
      progress_id: "a".repeat(32),
      steps: [
        {
          profile_id: "p-db1",
          unit: "mariadb.service",
          command: "sudo -n -- systemctl start --no-block mariadb.service",
          exit_code: 0,
          outcome: "ok",
          output: "",
          truncated: false,
          reason: null,
          verification: { state: "failed", detail: "Galera state transfer failed (Joining: State Transfer failed)." },
        },
      ],
      after_report: null,
    });
    assert.equal(s.tone, "problem", `${label}: tone must be problem`);
    assert.equal(s.label, "Failed", `${label}: label must be Failed`);
    assert.match(s.detail, /State Transfer failed/, `${label}: keeps detail`);
  }
  const mixed = sheetHelpers.remoteOutcomeSummary({
    schema: "remote-action-result-1.0",
    action: "galera_rolling_restart",
    status: "done",
    outcome: "ok",
    message: "Node 2 failed verification.",
    audit_id: 32,
    progress_id: "a".repeat(32),
    steps: [
      { profile_id: "p-db1", unit: "mariadb.service", command: "sudo -n -- systemctl restart mariadb.service", exit_code: 0, outcome: "ok", output: "", truncated: false, reason: null, verification: { state: "joining", detail: "Still syncing" } },
      { profile_id: "p-db2", unit: "mariadb.service", command: "sudo -n -- systemctl restart mariadb.service", exit_code: 0, outcome: "ok", output: "", truncated: false, reason: null, verification: { state: "failed", detail: "State Transfer failed" } },
    ],
    after_report: null,
  });
  assert.equal(mixed.tone, "problem", "failed verification takes precedence over joining");
  assert.equal(mixed.label, "Failed");
}

// 3g (R10). Lost /run reply while rolling restart is still active keeps polling and says "may still run".
{
  const nonFinished = sheetHelpers.unknownRemoteActionResult(
    rollingPlan,
    new Error("Socket hang up"),
    ["sent", "not_sent"],
    "sending",
  );
  assert.deepEqual(
    nonFinished.steps.map((s) => s.outcome),
    ["unknown", "unknown"],
    "non-finished progress states must not be trusted as not_sent",
  );

  let pollPhase = "sending";
  let pollStates = ["sent", "not_sent"];
  const h = await mountSheetHarness({
    plan: rollingPlan,
    realTimers: true,
    runImpl: async () => {
      throw new Error("Connection reset before /run reply arrived");
    },
    progressImpl: async () => ({
      phase: pollPhase,
      states: pollStates,
      status: pollPhase === "finished" ? "partial" : null,
    }),
  });
  let tree = h.render(rollingPlan);
  h.findAll(tree, (n) => n.type === "input")[0].props.onChange({ target: { value: "prod-topo" } });
  tree = h.render(rollingPlan);
  h.findAll(tree, (n) => n.type === "button" && h.textOf(n).includes("Rolling restart"))[0].props.onClick();
  await new Promise((r) => setTimeout(r, 30));
  tree = h.render(rollingPlan);
  assert.equal(h.doneResults.length, 0, "must keep running and polling while phase != finished");
  const liveText = h.textOf(tree);
  assert.match(liveText, /may still run/i, "shows may still run while polling after lost /run reply");
  assert.doesNotMatch(liveText, /Stopped before this node/i, "does not label nodes stopped before finished");
  assert.doesNotMatch(liveText, /Not sent/i, "does not trust not_sent before finished");
  assert.match(liveText, /Outcome unknown/i, "marks per-node live states unknown while reply lost and unfinished");

  pollPhase = "finished";
  pollStates = ["done", "not_sent"];
  await new Promise((r) => setTimeout(r, 500));
  tree = h.render(rollingPlan);
  assert.equal(h.doneResults.length, 1, "finishes once server reports phase finished");
  assert.deepEqual(
    h.doneResults[0].steps.map((s) => s.outcome),
    ["ok", "not_sent"],
    "trusts per-node states once phase is finished",
  );
  h.unmount();
}

// 3h (R11). Cancel arriving before /run registers gets {cancelled:false} and retries until cancelled.
{
  let resolveRun;
  let cancelCalls = 0;
  const h = await mountSheetHarness({
    realTimers: true,
    runImpl: () =>
      new Promise((res) => {
        resolveRun = res;
      }),
    cancelImpl: async () => {
      cancelCalls += 1;
      return { cancelled: cancelCalls >= 3 };
    },
  });
  let tree = h.render();
  h.findAll(tree, (n) => n.type === "input")[0].props.onChange({ target: { value: "db1-prod" } });
  tree = h.render();
  h.findAll(tree, (n) => n.type === "button" && h.textOf(n).includes("Restart service"))[0].props.onClick();
  tree = h.render();
  const liveCancel = h.findAll(tree, (n) => n.type === "button" && h.textOf(n).includes("Cancel"))[0];
  liveCancel.props.onClick();
  await new Promise((r) => setTimeout(r, 450));
  assert.ok(cancelCalls >= 3, `expected cancel retries until cancelled=true, got ${cancelCalls}`);
  resolveRun({
    schema: "remote-action-result-1.0",
    action: "service_restart",
    status: "refused",
    outcome: "cancelled",
    message: "Cancelled before SSH started. Nothing was run.",
    audit_id: 12,
    progress_id: "a".repeat(32),
    steps: [{ profile_id: "p-db1", unit: "mysql.service", command: "sudo -n -- systemctl restart mysql.service", exit_code: null, outcome: "not_sent", output: "", truncated: false, reason: "Cancelled before SSH started. Nothing was run.", verification: null }],
    after_report: null,
  });
  await new Promise(setImmediate);
  tree = h.render();
  assert.equal(h.doneResults.length, 1);
  h.unmount();
}

// 3i (R11). Cancel retry stops cleanly and clears Cancelling if /run resolves first.
{
  let resolveRun;
  let cancelCalls = 0;
  const h = await mountSheetHarness({
    realTimers: true,
    runImpl: () =>
      new Promise((res) => {
        resolveRun = res;
      }),
    cancelImpl: async () => {
      cancelCalls += 1;
      return { cancelled: false };
    },
  });
  let tree = h.render();
  h.findAll(tree, (n) => n.type === "input")[0].props.onChange({ target: { value: "db1-prod" } });
  tree = h.render();
  h.findAll(tree, (n) => n.type === "button" && h.textOf(n).includes("Restart service"))[0].props.onClick();
  tree = h.render();
  const liveCancel = h.findAll(tree, (n) => n.type === "button" && h.textOf(n).includes("Cancel"))[0];
  liveCancel.props.onClick();
  await new Promise((r) => setTimeout(r, 40));
  resolveRun({
    schema: "remote-action-result-1.0",
    action: "service_restart",
    status: "done",
    outcome: "ok",
    message: "Restarted.",
    audit_id: 13,
    progress_id: "a".repeat(32),
    steps: [{ profile_id: "p-db1", unit: "mysql.service", command: "sudo -n -- systemctl restart mysql.service", exit_code: 0, outcome: "ok", output: "", truncated: false, reason: null, verification: { state: "verified", main_pid: 208, sql_answered: true, proof_status: "proved" } }],
    after_report: null,
  });
  await new Promise(setImmediate);
  tree = h.render();
  const callsAtDone = cancelCalls;
  await new Promise((r) => setTimeout(r, 250));
  assert.equal(cancelCalls, callsAtDone, "cancel retries must stop once result arrives");
  assert.match(h.textOf(tree), /Done/);
  h.unmount();
}

// 3j (R11). HTTP 4xx cancel refusal resets the button from Cancelling back to Cancel.
{
  let resolveRun;
  const h = await mountSheetHarness({
    realTimers: true,
    runImpl: () =>
      new Promise((res) => {
        resolveRun = res;
      }),
    cancelImpl: async () => {
      throw new ApiError("This service action belongs to another connection or request.", 400, { code: "not_owner" });
    },
  });
  let tree = h.render();
  h.findAll(tree, (n) => n.type === "input")[0].props.onChange({ target: { value: "db1-prod" } });
  tree = h.render();
  h.findAll(tree, (n) => n.type === "button" && h.textOf(n).includes("Restart service"))[0].props.onClick();
  tree = h.render();
  const liveCancel = h.findAll(tree, (n) => n.type === "button" && h.textOf(n).includes("Cancel"))[0];
  liveCancel.props.onClick();
  await new Promise((r) => setTimeout(r, 30));
  tree = h.render();
  const cancelBtnAfter = h.findAll(tree, (n) => n.type === "button" && h.textOf(n).includes("Cancel"))[0];
  assert.equal(cancelBtnAfter.props.disabled, false, "4xx cancel refusal must clear Cancelling state");
  assert.equal(h.textOf(cancelBtnAfter), "Cancel");
  resolveRun({
    schema: "remote-action-result-1.0",
    action: "service_restart",
    status: "done",
    outcome: "ok",
    message: "Restarted.",
    audit_id: 14,
    progress_id: "a".repeat(32),
    steps: [{ profile_id: "p-db1", unit: "mysql.service", command: "sudo -n -- systemctl restart mysql.service", exit_code: 0, outcome: "ok", output: "", truncated: false, reason: null, verification: { state: "verified", main_pid: 208, sql_answered: true, proof_status: "proved" } }],
    after_report: null,
  });
  await new Promise(setImmediate);
  h.unmount();
}

// ---- 4. ServiceView client block precedence ---------------------------------

const svHelpers = compileModule(serviceViewSrc, "ServiceView.tsx", {
  react: { useEffect: () => {}, useRef: (v) => ({ current: v }), useState: (v) => [v, () => {}] },
  "./api": { revokeReview: () => {} },
  "./binding": { useConnectionReads: () => ({}) },
  "./CatalogActions": { ActionGroup: "ActionGroup" },
  "./Commands": { Commands: "Commands" },
  "./Connections": { useWritePolicy: () => null },
  "./kit": {
    Disclosure: "Disclosure",
    EmptyState: "EmptyState",
    Fields: "Fields",
    NotesButton: "NotesButton",
    StatusPill: "StatusPill",
    ViewLayout: "ViewLayout",
    ViewStatus: "ViewStatus",
  },
  "./lazy": { lazyComponent: () => "RemoteActionSheet" },
  "./remoteApi": remoteApiMod,
  "./viewOnScreen": { useOpenRead: () => {} },
  "./service.css": {},
});

assert.match(
  svHelpers.serviceActionsBlockedReason({ other: "db2", readOnly: true, policyBlocked: "loading" }),
  /db2/,
);
assert.match(
  svHelpers.serviceActionsBlockedReason({ other: null, readOnly: true, policyBlocked: "loading" }),
  /Read-only/,
);
assert.equal(
  svHelpers.serviceActionsBlockedReason({ other: null, readOnly: false, policyBlocked: "loading" }),
  "loading",
);
assert.equal(
  svHelpers.serviceActionsBlockedReason({ other: null, readOnly: false }),
  "",
);

// 4b (OPUS N3). The persistent ServiceView status mark checks a failed verification
// first: a Phase 2 result (status failed) and a done result whose verification failed
// both show Failed, never an amber "Done (not fully verified)".
{
  const step = (state) => ({
    profile_id: "p-db1",
    unit: "mysql.service",
    command: "sudo -n -- systemctl restart mysql.service",
    exit_code: 0,
    outcome: "ok",
    output: "",
    truncated: false,
    reason: null,
    verification: state ? { state, detail: `verification ${state}` } : null,
  });
  const result = (status, outcome, states) => ({
    schema: "remote-action-result-1.0",
    action: "service_restart",
    status,
    outcome,
    message: "m",
    audit_id: 41,
    progress_id: "a".repeat(32),
    steps: states.map(step),
    after_report: null,
  });
  assert.equal(typeof svHelpers.serviceOutcomeMark, "function", "ServiceView exports serviceOutcomeMark");
  for (const [label, r, tone, text] of [
    ["Phase 2 failed verification", result("failed", "failed", ["failed"]), "problem", "Failed"],
    ["done with failed verification", result("done", "ok", ["failed"]), "problem", "Failed"],
    ["failed beats joining", result("done", "ok", ["joining", "failed"]), "problem", "Failed"],
    ["joining", result("done", "ok", ["joining"]), "watch", "Done (still syncing)"],
    ["timeout", result("done", "ok", ["timeout"]), "watch", "Done (not fully verified)"],
    ["verified", result("done", "ok", ["verified"]), "ok", "Done"],
    ["unknown", result("unknown", "unknown", [null]), "watch", "Outcome unknown"],
    ["refused", result("refused", "busy", []), "unknown", "Nothing sent"],
    ["exit status", result("failed", "error", [null]), "problem", "Failed"],
    ["partial with a failed node keeps Partial, as the sheet does", result("partial", "failed", ["verified", "failed"]), "problem", "Partial"],
  ]) {
    const mark = svHelpers.serviceOutcomeMark(r);
    assert.equal(mark.tone, tone, `${label}: tone`);
    assert.equal(mark.label, text, `${label}: label`);
  }
}

// FX-D: the single-primary PRIMARY failover warning shows once. The plan keeps
// its warning (and the audit records it); the sheet shows that line under
// Cluster impact instead of adding its own note beside it, and falls back to
// its own note only when the plan carries no failover line.
{
  const failoverLine = "This member is the current Group Replication PRIMARY. Restart InnoDB Cluster member will trigger a primary failover; consider running Make primary in Cluster first.";
  const myCnfLine = "group_replication_bootstrap_group is OFF at runtime and persisted OFF in performance_schema.persisted_variables, which overrides option files at startup unless persisted_globals_load is OFF.";
  const impact = { kind: "group_replication", total_members: 3, online_before: 3, online_after: 2, quorum_before: true, quorum_after: true,
    member_role: "PRIMARY", single_primary_mode: true, primary_failover: true };
  const warningsOf = (h, node) => h.findAll(node, (n) => n.type === "p" && String(n.props?.className || "").split(" ").includes("ops-warning"));
  const failoverOf = (h, node) => warningsOf(h, node).filter((n) => /primary failover/i.test(h.textOf(n)));
  const sectionOf = (h, tree) => h.findAll(tree, (n) => n.type === "section" && n.props?.["aria-label"] === "Cluster impact")[0];
  {
    const plan = makePlan({ action: "ic_restart_member", label: "Restart InnoDB Cluster member", cluster_impact: impact, warnings: [failoverLine, myCnfLine] });
    const h = await mountSheetHarness({ runImpl: async () => ({}), plan });
    const tree = h.render();
    const once = failoverOf(h, tree);
    assert.equal(once.length, 1, "the PRIMARY failover warning appears once");
    assert.equal(h.textOf(once[0]).trim(), failoverLine, "with the plan's own wording");
    assert.equal(failoverOf(h, sectionOf(h, tree)).length, 1, "under Cluster impact, beside Member role PRIMARY");
    assert.ok(warningsOf(h, tree).some((n) => h.textOf(n).includes("group_replication_bootstrap_group is OFF")), "the plan's other warnings stay");
    assert.equal(plan.warnings.length, 2, "the plan itself is not changed");
    h.unmount();
  }
  {
    const plan = makePlan({ action: "ic_restart_member", label: "Restart InnoDB Cluster member", cluster_impact: impact, warnings: [] });
    const h = await mountSheetHarness({ runImpl: async () => ({}), plan });
    const tree = h.render();
    const once = failoverOf(h, tree);
    assert.equal(once.length, 1, "without a plan line the sheet's own note shows once");
    assert.match(h.textOf(once[0]), /^\s*Primary failover: this member is currently PRIMARY\./);
    h.unmount();
  }
}

// Check no em dashes exist in any of the three UI modules' text literals.
for (const [name, text] of [
  ["remoteApi.ts", remoteApiSrc],
  ["RemoteActionSheet.tsx", sheetSrc],
  ["ServiceView.tsx", serviceViewSrc],
]) {
  assert.equal(text.includes("\u2014"), false, `${name} contains an em dash`);
}

console.log("remote-service-actions-unit: ok");
