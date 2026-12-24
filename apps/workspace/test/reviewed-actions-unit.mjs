// Exercise the actual hook without a DOM or a listening socket. State and
// effects follow render order; child components remain inspectable JSX nodes.
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import vm from "node:vm";
import { webcrypto } from "node:crypto";
import { pathToFileURL } from "node:url";
import { transformWithEsbuild } from "vite";

export async function reviewedActionsUnit() {
  const source = await fs.readFile(new URL("../src/ActionReview.tsx", import.meta.url), "utf8");
  const ops = await fs.readFile(new URL("../src/opsApi.ts", import.meta.url), "utf8"), keyScope = await sourceSlice("binding.ts", "export function connectionIdentityKey(", "/** The refusal an unsent write shows");
  const scope = keyScope + ops.slice(ops.indexOf("export function useOpsScope("), ops.indexOf("/** Engine-specific data"));
  const { code } = await transformWithEsbuild(scope + source.replace(/^import[\s\S]*?;\n/gm, ""), "ActionReview.tsx", {
    loader: "tsx", format: "cjs", target: "es2020", jsx: "transform", jsxFactory: "jsx", jsxFragment: "Fragment",
    tsconfigRaw: { compilerOptions: { jsx: "react" } },
  });
  let cases = 0;
  for (const waitForPolicy of [false, true]) for (const outcome of ["done", "partial", "unknown", "refused", "error", "lost"]) {
    for (const switchTo of (waitForPolicy ? [null, "B", "ABA", "reset", "reset-back"] : [null, "B", "ABA"])) for (const leave of [false, true]) {
      cases++;
      const slots = [], effects = [];
      let cursor = 0, resolve, reject, resolvePolicy, sent = 0, refreshed = 0, followed = 0, declined = 0;
      const refusals = [];
      const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
      const policyPromise = new Promise((yes) => { resolvePolicy = yes; });
      class ApiError extends Error { constructor(message, status) { super(message); this.status = status; } }
      const context = {
        module: { exports: {} }, exports: {}, crypto: webcrypto, Date,
        // Polling is deliberately parked: the send's own response decides.
        window: { setTimeout: () => 0 },
        jsx: (type, props, ...children) => ({ type, props: { ...props, children } }), Fragment: "fragment",
        useState(initial) {
          const i = cursor++;
          if (!(i in slots)) slots[i] = typeof initial === "function" ? initial() : initial;
          return [slots[i], (value) => { slots[i] = typeof value === "function" ? value(slots[i]) : value; }];
        },
        useRef(initial) { const i = cursor++; return slots[i] || (slots[i] = { current: initial }); },
        useEffect(effect, deps) {
          const i = cursor++;
          if (!slots[i] || deps.some((v, n) => v !== slots[i].deps[n])) {
            const previous = slots[i];
            slots[i] = { deps };
            effects.push(() => { previous?.cleanup?.(); slots[i].cleanup = effect(); });
          }
        },
        connectionKey: (c) => c.host, connectionLabel: (c) => c.host,
        ActionStatus: "ActionStatus", useWritePolicy: () => waitForPolicy ? { check: () => policyPromise } : null,
        recordDeclined: async () => { declined++; }, api: async (path, body) => { refusals.push({ path, body }); return {}; }, ApiError,
      };
      vm.runInNewContext(code, context);
      const hook = context.module.exports.useReviewedActions;
      let connection = { host: "A" };
      let resetKey = "";
      function render() {
        cursor = 0;
        const result = hook({ connection, operation: "proxysql_action", resetKey,
          send: () => { sent++; return promise; }, onSent: () => { refreshed++; }, onNext: () => { followed++; } });
        while (effects.length) effects.shift()();
        return result;
      }
      const reviewSheet = (value) => value.sheet.props.children.find((n) => n?.type?.name === "ReviewSheet");
      let value = render();
      const plan = { title: "Change?", action: "servers_save", statements: ["SAVE MYSQL SERVERS TO DISK"], typed_guard: null,
        review_token: "review-for-A" };
      await value.review("save", async () => plan);
      value = render();
      reviewSheet(value).props.onConfirm();
      value = render();
      assert.equal(sent, waitForPolicy ? 0 : 1, "policy must finish before the action is sent");
      if (leave) {
        reviewSheet(value).props.onLeave();
        value = render();
        assert.equal(reviewSheet(value), undefined, "Close hides only the sheet");
        assert.equal(value.busy, true, "the send is still pending");
        const status = value.sheet.props.children.find((n) => n?.type === "ActionStatus");
        assert.equal(status.props.state.phase, "pending");
        await value.review("again", async () => plan);
        assert.equal(reviewSheet(render()), undefined, "no second review while the send waits");
        assert.equal(declined, 0, "Close is not a declined write");
      }
      if (switchTo === "reset") { resetKey = "stale-review"; render(); }
      // Away and back restores the same key string while the policy refresh is
      // still pending: the monotonic revision must still refuse the old review.
      else if (switchTo === "reset-back") { resetKey = "stale-review"; render(); resetKey = ""; render(); }
      else if (switchTo) {
        connection = { host: "B" }; render();
        if (switchTo === "ABA") { connection = { host: "A" }; render(); }
      }
      if (waitForPolicy) {
        resolvePolicy({ host: "A" });
        await new Promise(setImmediate);
        value = render();
        if (switchTo) {
          assert.equal(sent, 0, `${switchTo}: a stale unsent review must never reach send`);
          assert.equal(refreshed, 0, "a refused review never refreshes the replacement view");
          assert.equal(value.busy, false, "local refusal releases the flow");
          assert.equal(reviewSheet(value), undefined, "refusal does not reopen a closed sheet");
          assert.equal(value.result, null, "no old result is applied to the current view");
          assert.deepEqual(JSON.parse(JSON.stringify(refusals.map(({ path, body }) => [path, body.reason, body.review_token, body.connection.host]))),
            [["audit/declined", "policy_changed", "review-for-A", "A"]], "the original review is returned for revocation exactly once");
          const notice = value.sheet.props.children.find((n) => n?.props?.className === "reviewed-action-refusal");
          assert.match(notice.props.state.message, /Nothing was sent to A:.*changed before sending/);
          notice.props.onDismiss();
          assert.equal(render().sheet.props.children.some((n) => n?.props?.className === "reviewed-action-refusal"), false);
          continue;
        }
        assert.equal(sent, 1, "an unchanged review sends once after policy refresh");
      }
      if (outcome === "error") reject(new ApiError("Nothing was sent.", 400));
      else if (outcome === "lost") reject(new Error("Reply lost"));
      else resolve({ status: outcome, next: { action: "servers_save" } });
      await new Promise(setImmediate);
      value = render();
      const sheet = reviewSheet(value);
      if (switchTo) {
        assert.equal(sheet, undefined, `${outcome}/${switchTo}: old send must close after completion`);
        assert.equal(value.result, null, `${outcome}/${switchTo}: no old result or follow-up on this connection`);
        assert.equal(value.error, "");
        assert.equal(refreshed, 0, "no refresh using the replacement connection");
        assert.equal(value.busy, false, "a stale completed send must release the review flow");
      } else if (leave) {
        assert.equal(sheet, undefined, "a late reply never reopens the sheet");
        assert.equal(value.busy, false, "the answered send releases the review flow");
        assert.equal(value.result.value.status, outcome === "lost" ? "unknown" : outcome === "error" ? "refused" : outcome);
      } else {
        assert.ok(sheet?.props.run.result, `${outcome}: current connection keeps its answered sheet`);
        assert.equal(!!sheet.props.onNext, outcome === "done");
      }
      assert.equal(followed, 0);
      assert.equal(sent, 1, "no retry");
    }
  }
  console.log(`reviewed action hook: ${cases} outcome/scope/Close/pending-policy cases passed`);
}

// ---- Sibling review flows: a scope change while the policy check waits ----
// Config's VariableSheet, the Kill send of Locks and Sessions (sendKill),
// MassKillDialog and Import CSV each wait for policy.check before sending.
// A member switch (A -> B, A -> B -> A) or an unmount meanwhile must send
// nothing and give the unused review back once; an unchanged scope sends once.
const ESBUILD = { loader: "tsx", format: "cjs", target: "es2020", jsx: "transform", jsxFactory: "jsx", jsxFragment: "Fragment",
  tsconfigRaw: { compilerOptions: { jsx: "react" } } };
export async function sourceSlice(file, from, to) {
  const text = await fs.readFile(new URL(`../src/${file}`, import.meta.url), "utf8");
  const start = text.indexOf(from), end = to ? text.indexOf(to, start + from.length) : text.length;
  assert.ok(start >= 0 && end > start, `${file}: ${from} not found`);
  return text.slice(start, end);
}
/** Hook storage in render order; effects run after render, cleanups on unmount. */
function hookRuntime() {
  const slots = [], effects = [];
  let cursor = 0;
  const changed = (i, deps) => !deps || !slots[i] || deps.some((v, n) => !Object.is(v, slots[i].deps?.[n]));
  return {
    useState(initial) {
      const i = cursor++;
      if (!(i in slots)) slots[i] = { value: typeof initial === "function" ? initial() : initial };
      return [slots[i].value, (v) => { slots[i].value = typeof v === "function" ? v(slots[i].value) : v; }];
    },
    useRef(initial) { const i = cursor++; return (slots[i] ||= { ref: { current: initial } }).ref; },
    useMemo(fn, deps) { const i = cursor++; if (changed(i, deps)) slots[i] = { deps, value: fn() }; return slots[i].value; },
    useCallback(fn, deps) { const i = cursor++; if (changed(i, deps)) slots[i] = { deps, value: fn }; return slots[i].value; },
    useEffect(effect, deps) {
      const i = cursor++;
      if (changed(i, deps)) {
        const cleanup = slots[i]?.cleanup;
        slots[i] = { deps };
        effects.push(() => { cleanup?.(); slots[i].cleanup = effect(); });
      }
    },
    render(fn) { cursor = 0; const value = fn(); while (effects.length) effects.shift()(); return value; },
    unmount() { for (const s of slots) s?.cleanup?.(); },
  };
}
async function loadSource(text, filename, context) {
  const { code } = await transformWithEsbuild(text, filename, ESBUILD);
  const sandbox = { module: { exports: {} }, exports: {}, Date, Set, Map, Promise, AbortController, console, ...context };
  sandbox.useLayoutEffect ||= sandbox.useEffect;
  vm.runInNewContext(code, sandbox);
  return sandbox.module.exports;
}
const keyScopeSource = () => sourceSlice("binding.ts", "export function connectionIdentityKey(", "/**\n * Reads of one view");
const SCOPE_CHANGES = [null, "B", "ABA", "unmount", "type", "read_only", "type-unmount", "read_only-unmount", "B-type", "ABA-read_only"];
const SHEET_SCOPE_CHANGES = [...SCOPE_CHANGES, "close", "type-close", "read_only-close", "close-B", "close-ABA", "close-B-type", "close-B-read_only"];
// Use the product's policy-sensitive keys, including its optional policy pair.
const { connectionKey: policyConnectionKey } = await loadSource(
  await sourceSlice("binding.ts", "const BLANK =", "/** The endpoint part"), "binding.ts", {});
const hasChange = (change, part) => change?.split("-").includes(part);
const policyChange = (change) => hasChange(change, "type") || hasChange(change, "read_only");
const movedScope = (change) => hasChange(change, "B") || hasChange(change, "ABA");
const closedScope = (change) => hasChange(change, "close") || hasChange(change, "unmount");
const unmountedScope = (change) => hasChange(change, "unmount");
const checkedConnection = (change) => ({ host: "A", ...(hasChange(change, "type") ? { type: "development" }
  : hasChange(change, "read_only") ? { read_only: true } : {}) });
/** Change the scope the way the finding names, while the check is pending. */
function changeScope(change, rerender, unmount, close) {
  if (change?.startsWith("close-")) close();
  if (movedScope(change)) rerender({ ...checkedConnection(change), host: "B" });
  if (hasChange(change, "ABA") || (!movedScope(change) && policyChange(change))) rerender(checkedConnection(change));
  if (unmountedScope(change)) unmount();
  if (change?.endsWith("close")) close();
}
const deferred = () => { let resolve, reject; const promise = new Promise((y, n) => { resolve = y; reject = n; }); return { promise, resolve, reject }; };
const settle = () => new Promise(setImmediate);

export async function connectionIdentityUnit() {
  const identity = (await loadSource(await keyScopeSource(), "binding.ts", {})).connectionIdentityKey;
  for (const extra of [{}, { ssh_host: "bastion", ssh_user: "ssh", ssh_port: 22 }, { group_name: "cluster" },
    { group_name: "cluster", ssh_host: "bastion" }]) {
    const original = { host: "A", port: 3306, user: "app", profile_id: "saved-A", ...extra };
    const key = identity(policyConnectionKey(original));
    for (const type of [undefined, "production", "development"]) for (const read_only of [false, true])
      assert.equal(identity(policyConnectionKey({ ...original, type, read_only })), key, "policy is excluded even with SSH and groups");
    for (const changed of [{ host: "B" }, { profile_id: "saved-B" }, { group_name: "other" }, { ssh_host: "other" },
      ...(extra.ssh_host ? [{ ssh_user: "other" }, { ssh_port: 2222 }] : []),
      { port: 3307 }, { user: "other" }, { ssl_mode: "VERIFY_IDENTITY" }, { ssl_ca: "/other/ca.pem" }])
      assert.notEqual(identity(policyConnectionKey({ ...original, ...changed })), key, "connection identity remains bound");
  }
  for (const key of ["not a JSON key", '{"host":"A"}', '  ["unexpected", false]  ',
    JSON.stringify(["saved-A", "A", 3306, "app", "", "", "unexpected", false]),
    JSON.stringify(["saved-A", "A", 3306, "app", "", "", ["other", "bastion"], "development", false])])
    assert.equal(identity(key), key, "unexpected key layouts are returned untouched");
  console.log("connection identity: policy, SSH user/port, groups and malformed-key cases passed");
}

export async function pendingConnectionLabelsUnit() {
  const { connectionIdentityKey } = await loadSource(await keyScopeSource(), "binding.ts", {});
  let cases = 0;
  for (const file of ["Locks.tsx", "Sessions.tsx", "Config.tsx"]) {
    const source = await fs.readFile(new URL(`../src/${file}`, import.meta.url), "utf8");
    const lines = source.split("\n").filter(line => line.includes("message: `Waiting for the repl"));
    assert.equal(lines.length, file === "Config.tsx" ? 2 : 1, `${file}: actual pending connection labels`);
    const via = { key: policyConnectionKey({ host: "A" }), label: "A" };
    for (const line of lines) for (const change of [{ type: "development" }, { read_only: true }, { host: "B" }]) {
      const expression = line.slice(line.indexOf("`"), line.lastIndexOf("`") + 1);
      const mod = await loadSource(`export const message = ${expression};`, file, {
        connectionIdentityKey, reads: { key: policyConnectionKey({ host: "A", ...change }) },
        killLeft: { ...via, id: 7 }, change: { name: "max_connections", via }, batch: { via },
      });
      if (change.host) assert.match(mod.message, / on A\./, `${file}: a move names the reviewed connection`);
      else assert.doesNotMatch(mod.message, / on A/, `${file}: policy edits keep the same connection label`);
      cases++;
    }
  }
  console.log(`pending connection labels: ${cases} identity comparisons passed`);
}

export async function sendKillScopeUnit(changes = SHEET_SCOPE_CHANGES) {
  const source = (await keyScopeSource()) + await sourceSlice("Locks.tsx", "export async function sendKill(", "export type TransactionEvidence");
  let cases = 0;
  for (const owner of ["Locks.tsx", "Sessions.tsx"]) for (const change of changes) for (const policyFails of [false, true]) {
    cases++;
    const rt = hookRuntime(), sent = [], revoked = [];
    // Execute the owner's actual hook call, so passing Close as a scope change
    // cannot be hidden by a hand-written useKeyScope stub in this harness.
    const ownerSource = await fs.readFile(new URL(`../src/${owner}`, import.meta.url), "utf8");
    const hook = ownerSource.match(/const captureScope = (useKeyScope\(reads\.key[^;]*);/);
    assert.ok(hook, `${owner}: the Kill owner's scope`);
    const mod = await loadSource(source + `\nexport function ownerScope(reads, killLeft) { return ${hook[1]}; }`, owner, { ...rt,
      connectionKey: policyConnectionKey, connectionLabel: (c) => c.host,
      revokeReview: (token) => { if (token) revoked.push(token); },
      killLockSession: async (connection, id, mode, expect, token) => { sent.push({ host: connection.host, id, token }); return { status: "killed", message: "Done." }; },
      writeFailure: (e) => ({ phase: "failed", message: e.message }),
    });
    let key = policyConnectionKey({ host: "A" });
    let closed = false;
    const scope = () => rt.render(() => mod.ownerScope({ key }, closed ? {} : null));
    const capture = scope();
    const check = deferred();
    const target = { connection_id: 7, user: "app", host: "h", via: { key, label: "A", connection: { host: "A" } },
      server_identity: { server_uuid: "uuid-a" } };
    const answer = mod.sendKill({ host: "A" }, target, "query", { check: () => check.promise }, "kill-review-A", capture());
    assert.equal(sent.length, 0, "the policy check comes before the KILL");
    changeScope(change, (next) => { key = policyConnectionKey(next); scope(); }, () => rt.unmount(), () => { closed = true; scope(); });
    if (policyFails) check.reject(new Error("store busy")); else check.resolve(checkedConnection(change));
    const note = await answer;
    await settle();
    if (movedScope(change) || (unmountedScope(change) && !policyChange(change) && !policyFails)) {
      assert.equal(sent.length, 0, `${change}: a stale Kill is never sent`);
      assert.deepEqual(revoked, ["kill-review-A"], `${change}: the unused review goes back once`);
      assert.equal(note.status, "refused");
      assert.match(note.message, /^Nothing was sent to A:.*changed before sending/);
    } else if (policyFails) {
      assert.equal(sent.length, 0);
      assert.deepEqual(revoked, ["kill-review-A"], "a settings read failure gives the review back");
      assert.equal(note.status, "error");
      assert.match(note.message, /Could not read.*nothing was sent: store busy/);
    } else if (policyChange(change)) {
      assert.equal(sent.length, 0);
      assert.deepEqual(revoked, ["kill-review-A"]);
      assert.equal(note.status, "refused");
      assert.match(note.message, /type or read-only setting changed after this dialog opened/);
    } else {
      assert.deepEqual(sent, [{ host: "A", id: 7, token: "kill-review-A" }], "an unchanged scope sends once");
      assert.deepEqual(revoked, [], "a sent review is consumed, not revoked");
    }
    if (!sent.length) assert.equal(note.sent, false, "an unsent Kill is labelled Reviewed on");
  }
  console.log(`sendKill: ${cases} scope/pending-policy cases passed`);
}

/** A whole component file without its imports: every imported name is a stub
 * unless *context* supplies it; JSX stays inspectable nodes. */
async function loadComponent(file, context, locals = []) {
  const text = await fs.readFile(new URL(`../src/${file}`, import.meta.url), "utf8");
  const stubs = {};
  for (const m of text.matchAll(/^import\s+(?:type\s+)?([\s\S]*?)\s+from\s+["'][^"']+["'];$/gm)) {
    const names = m[1].replace(/[{}]/g, "").split(",").map((n) => n.trim()).filter((n) => n && !n.startsWith("type "));
    for (const n of names) stubs[n.split(/\s+as\s+/).pop()] = () => undefined;
  }
  // Module-private components the test drives are exposed after the file.
  const body = (await keyScopeSource()) + text.replace(/^import[\s\S]*?;$/gm, "") + `\nObject.assign(module.exports, { ${locals.join(", ")} });`;
  return loadSource(body, file, { ...stubs, jsx: (type, props, ...children) => ({ type, props: { ...props, children } }), Fragment: "fragment",
    window: { setTimeout: () => 0, clearTimeout: () => undefined, cancelAnimationFrame: () => undefined, requestAnimationFrame: () => 0 }, document: { querySelector: () => null }, ...context });
}
/** The first JSX node with a function prop whose source names *name*. */
function findHandler(node, prop, name) {
  if (!node || typeof node !== "object") return null;
  if (Array.isArray(node)) { for (const n of node) { const hit = findHandler(n, prop, name); if (hit) return hit; } return null; }
  if (typeof node.props?.[prop] === "function" && String(node.props[prop]).includes(name)) return node.props[prop];
  return findHandler(node.props?.children, prop, name);
}
function jsxText(node) {
  if (node == null || typeof node === "boolean") return "";
  if (Array.isArray(node)) return node.map(jsxText).join("");
  return typeof node === "object" ? jsxText(node.props?.children) : String(node);
}

export async function massKillScopeUnit(changes = SHEET_SCOPE_CHANGES) {
  let cases = 0;
  for (const change of changes) for (const policyFails of [false, true]) {
    cases++;
    const rt = hookRuntime(), sent = [], revoked = [], declined = [], delivered = [];
    const parent = hookRuntime();
    const binding = await loadSource(await keyScopeSource(), "binding.ts", { ...parent });
    const check = deferred();
    const mod = await loadComponent("MassKillDialog.tsx", { ...rt,
      useWritePolicy: () => ({ check: () => check.promise }),
      connectionKey: policyConnectionKey, killVia: (c) => ({ connection: c, key: policyConnectionKey(c), label: c.host }),
      prepareBulkKill: async (connection, targets) => ({ mode: "query", statements: targets.map((t) => `KILL QUERY ${t.connection_id}`), review_token: "bulk-review-A" }),
      killBulkSessions: async (connection, targets, token) => { sent.push({ host: connection.host, token }); return { killed: targets.length, errors: 0, denied: 0, message: "Done." }; },
      revokeReview: (token) => { if (token) revoked.push(token); },
      recordDeclined: async (...a) => { declined.push(a); },
      writeFailure: (e) => ({ phase: "failed", message: e.message }), errorText: (e) => e.message,
    });
    let connection = { host: "A" };
    let mounted = true;
    // SessionsView removes the dialog on Close. React batches that removal
    // until the handler returns, after sendBulk's finally clears sending.
    const unmount = () => {
      if (!mounted) return;
      mounted = false;
      queueMicrotask(() => rt.unmount());
    };
    const sessions = [{ id: 11, user: "app", host: "h", db: "d", command: "Query", time_s: 120, thread_kind: "client", flags: [], state: "executing", info: "SELECT SLEEP(500)" }];
    const render = () => {
      const captureConnectionScope = parent.render(() => binding.useKeyScope(policyConnectionKey(connection)));
      return mounted ? rt.render(() => mod.MassKillDialog({ sessions, connection, serverIdentity: { server_uuid: "uuid-a" },
        captureConnectionScope, onClose: unmount, onSuccess: (note) => { delivered.push(note); } })) : null;
    };
    render();
    let tree = render();
    const prepare = findHandler(tree, "onClick", "handleConfirm");
    assert.ok(prepare, "MassKillDialog: the review button");
    await prepare();
    await settle();
    tree = render();
    const confirm = findHandler(tree, "onConfirm", "sendBulk");
    assert.ok(confirm, "MassKillDialog: the reviewed statements sheet");
    confirm();
    await settle();
    assert.equal(sent.length, 0, "the policy check comes before the KILLs");
    changeScope(change, (next) => { connection = next; render(); }, unmount, () => {
      const leave = findHandler(tree, "onLeave", "leave");
      assert.ok(leave, "MassKillDialog: Close while checking policy");
      leave();
    });
    if (policyFails) check.reject(new Error("store busy")); else check.resolve(checkedConnection(change));
    await settle(); await settle();
    if (movedScope(change) || (closedScope(change) && !policyChange(change) && !policyFails)) {
      assert.equal(sent.length, 0, `${change}: a stale bulk Kill is never sent`);
      assert.deepEqual(revoked, ["bulk-review-A"], `${change}: the unused review goes back once`);
      assert.equal(declined.length, 0, "a refusal is not a user decline");
      const note = delivered.at(-1);
      assert.equal(note?.status, "refused");
      assert.match(note.message, /^Nothing was sent to A:.*changed before sending/);
      assert.equal(note.sent, false);
    } else if (policyFails) {
      assert.equal(sent.length, 0);
      assert.deepEqual(revoked, ["bulk-review-A"], "a policy read failure gives the review back");
      if (closedScope(change)) {
        assert.equal(delivered.at(-1)?.status, "error");
        assert.match(delivered.at(-1).message, /Could not check.*store busy Nothing was sent\./);
        assert.equal(delivered.at(-1).sent, false);
      } else assert.match(jsxText(render()), /Could not check.*store busy Nothing was sent\./);
    } else if (policyChange(change)) {
      assert.equal(sent.length, 0);
      assert.deepEqual(revoked, ["bulk-review-A"]);
      if (closedScope(change)) {
        assert.equal(delivered.at(-1)?.status, "refused");
        assert.match(delivered.at(-1).message, /type or read-only setting changed after this review/);
        assert.equal(delivered.at(-1).sent, false);
      } else assert.match(jsxText(render()), /type or read-only setting changed after this review/);
    } else {
      assert.deepEqual(sent, [{ host: "A", token: "bulk-review-A" }], "an unchanged scope sends once");
      assert.deepEqual(revoked, [], "a sent review is consumed, not revoked");
    }
    unmount(); await settle(); parent.unmount();
    assert.deepEqual(revoked, sent.length ? [] : ["bulk-review-A"], `${change}: cleanup never revokes a consumed or returned token again`);
  }
  console.log(`MassKillDialog: ${cases} scope/pending-policy cases passed`);
}

export async function variableSheetScopeUnit(changes = SHEET_SCOPE_CHANGES) {
  let cases = 0;
  for (const change of changes) for (const policyFails of [false, true]) {
    cases++;
    const rt = hookRuntime(), sent = [], revoked = [], done = [];
    const check = deferred();
    const info = { name: "max_connections", type: "integer", exists: true, sensitive: false, nullable: false,
      modes: { global: { available: true, recommended: true } }, global_value: "151", session_value: null, min: 1, max: 100000, persisted: { supported: false } };
    const mod = await loadComponent("Config.tsx", { ...rt,
      window: { setTimeout: (fn) => { fn(); return 0; }, clearTimeout: () => undefined },
      useWritePolicy: () => ({ check: () => check.promise }),
      usePrivilege: () => ({}), privilegeResult: () => ({ disabledReason: "" }), connectionKey: policyConnectionKey,
      revokeReview: (token) => { if (token) revoked.push(token); },
      writeFailure: (e) => ({ phase: "failed", message: e.message }),
      api: async (path, body) => {
        if (path === "live/variable") return info;
        if (path === "live/variable/plan") return { mode: body.mode, requested: body.value, value: body.value, display: body.value, status: "ready",
          statement: `SET GLOBAL max_connections = ${body.value}`, expect: { review_token: "var-review-A" }, variable: info,
          before: { global: "151", session: null, persisted: null } };
        if (path === "live/variable/apply") { sent.push({ host: body.connection.host, confirmed: body.confirmed, declined: body.declined }); return { status: "changed", message: "Changed." }; }
        throw new Error(`unexpected ${path}`);
      },
    }, ["VariableSheet"]);
    const request = { name: "max_connections", mode: "global", draft: "200", via: { connection: { host: "A" }, key: policyConnectionKey({ host: "A" }), label: "A" } };
    let activeKey = request.via.key;
    let left = false;
    const render = () => rt.render(() => mod.VariableSheet({ request, activeKey, left, onLeave: () => { left = true; },
      onClose: () => undefined, onDone: (note) => { done.push(note); }, onOpenSql: undefined }));
    render(); await settle();
    render(); await settle();
    render(); await settle();
    const sheet = render();
    assert.equal(sheet.props.confirmDisabled, false, "VariableSheet: the reviewed change can be sent");
    sheet.props.onConfirm();
    await settle();
    assert.equal(sent.length, 0, "the policy check comes before the change");
    changeScope(change, (next) => { activeKey = policyConnectionKey(next); render(); }, () => rt.unmount(), () => { sheet.props.onLeave(); render(); });
    if (policyFails) check.reject(new Error("store busy")); else check.resolve(checkedConnection(change));
    await settle(); await settle();
    if (movedScope(change) || (unmountedScope(change) && !policyChange(change) && !policyFails)) {
      assert.equal(sent.length, 0, `${change}: a stale change is never sent`);
      assert.deepEqual(revoked, ["var-review-A"], `${change}: the unused review goes back once`);
      assert.equal(done.at(-1)?.status, "refused");
      assert.match(done.at(-1).message, /^Nothing was sent to A:.*changed before sending/);
    } else if (policyFails) {
      assert.equal(sent.length, 0);
      assert.deepEqual(revoked, ["var-review-A"], "a settings read failure gives the review back");
      assert.equal(done.at(-1)?.status, "error");
      assert.match(done.at(-1).message, /Could not read.*nothing was sent: store busy/);
    } else if (policyChange(change)) {
      assert.equal(sent.length, 0);
      assert.deepEqual(revoked, ["var-review-A"]);
      assert.equal(done.at(-1)?.status, "refused");
      assert.match(done.at(-1).message, /settings changed after this sheet opened, so nothing was sent/);
    } else {
      assert.deepEqual(sent, [{ host: "A", confirmed: true, declined: undefined }], "an unchanged scope sends once");
      assert.deepEqual(revoked, [], "a sent review is consumed, not revoked");
    }
    if (!sent.length) assert.equal(done.at(-1).sent, false, "an unsent parameter change is labelled Reviewed on");
  }
  console.log(`VariableSheet: ${cases} scope/pending-policy cases passed`);
}

export async function parameterBatchScopeUnit(changes = SHEET_SCOPE_CHANGES) {
  let cases = 0;
  for (const change of changes) for (const policyFails of [false, true]) {
    cases++;
    const rt = hookRuntime(), sent = [], revoked = [], done = [];
    const check = deferred();
    const mod = await loadComponent("Config.tsx", { ...rt,
      useWritePolicy: () => ({ check: () => check.promise }), connectionKey: policyConnectionKey,
      privilegeResult: () => ({ disabledReason: "" }), targetPrivilege: () => ({ disabledReason: "" }),
      revokeReview: token => { if (token) revoked.push(token); },
      writeFailure: e => ({ phase: "failed", message: e.message }),
      api: async (path, body) => {
        if (path === "live/variable/plan") return { name: body.name, mode: body.mode, requested: body.value, status: "ready",
          statement: `SET PERSIST ${body.name} = ${body.value}`, expect: { review_token: "batch-review-A" },
          before: { global: "151" }, problems: [], undo: [], caveats: [] };
        if (path === "live/variable/apply") {
          sent.push({ host: body.connection.host, confirmed: body.confirmed, token: body.expect.review_token });
          return { status: "changed", message: "Changed." };
        }
        throw new Error(`unexpected ${path}`);
      },
    }, ["ParameterBatchSheet"]);
    const request = { rows: [{ parameter: { name: "max_connections", type: "integer", value: "151", modifiable: "now" }, value: "200" }],
      via: { connection: { host: "A" }, key: policyConnectionKey({ host: "A" }), label: "A" }, engine: "mysql", serverVersion: "8.4.0" };
    let activeKey = request.via.key, left = false;
    const render = () => rt.render(() => mod.ParameterBatchSheet({ request, activeKey, left,
      onLeave: () => { left = true; }, onClose: () => undefined, onRemove: () => undefined, onDone: results => { done.push(results); } }));
    render(); await settle(); render(); await settle();
    const sheet = render();
    assert.equal(sheet.props.confirmDisabled, false, "the batch's exact statements are ready");
    sheet.props.onConfirm();
    sheet.props.onConfirm();
    await settle();
    assert.equal(sent.length, 0, "the policy check comes before the batch");
    changeScope(change, next => { activeKey = policyConnectionKey(next); render(); }, () => rt.unmount(), () => { sheet.props.onLeave(); render(); });
    if (policyFails) check.reject(new Error("store busy")); else check.resolve(checkedConnection(change));
    await settle(); await settle();
    assert.equal(done.length, 1, "one outcome for the confirmed batch");
    const results = done[0];
    if (movedScope(change) || (unmountedScope(change) && !policyChange(change) && !policyFails)) {
      assert.equal(sent.length, 0, `${change}: an invalidated batch is never sent`);
      assert.match(results[0].message, /^Nothing was sent to A:.*changed before sending/);
    } else if (policyFails) {
      assert.equal(sent.length, 0);
      assert.match(results[0].message, /Could not confirm the connection's settings; nothing was sent\. store busy/);
    } else if (policyChange(change)) {
      assert.equal(sent.length, 0);
      assert.match(results[0].message, /settings changed after this sheet opened/);
    } else {
      assert.deepEqual(sent, [{ host: "A", confirmed: true, token: "batch-review-A" }], "an unchanged batch sends its reviewed statement once, including after Close");
      assert.equal(results[0].status, "changed");
    }
    if (!sent.length) {
      assert.equal(results[0].status, "not_sent", "refusals render as Not sent");
      assert.equal(results[0].sent, false, "a refusal never claims a send");
    }
    assert.deepEqual(revoked, sent.length ? [] : ["batch-review-A"], "only unused batch reviews are revoked, once");
    rt.unmount(); await settle();
    assert.deepEqual(revoked, sent.length ? [] : ["batch-review-A"], "batch cleanup cannot revoke twice");
  }
  console.log(`ParameterBatchSheet: ${cases} scope/pending-policy/Close cases passed`);
}

/** ImportCsv with its server calls recorded: plans come back at once ("auto") with
 * tokens csv-review-1, csv-review-2, ..., or wait in *pending* until the test answers. */
async function csvWizard({ auto = true } = {}) {
  const rt = hookRuntime(), sent = [], refused = [], declined = [], discarded = [], pending = [];
  let policyChecks = 0, planCalls = 0, check = deferred();
  const planOf = (token) => ({ token, ready: true, blockers: [], privileges: [], problems: [], warnings: [], policy: null, rows: { valid: 1, invalid: 0, total: 1 },
    statements: { create: "CREATE TABLE `app`.`people` (`name` TEXT)", data_summary: "INSERT INTO `app`.`people` ... 1 row" },
    method: { chosen: "insert", load_data_available: true }, transaction: { mode: "all", commits: 1, every: 0 }, batches: 1, target: { rows_estimate: 0 } });
  const mod = await loadComponent("ImportCsv.tsx", { ...rt,
    window: { setTimeout: (fn, ms) => { if (ms === 250) fn(); return 0; }, clearTimeout: () => undefined },
    createPortal: (node) => node, useId: () => "csv", connectionKey: (c) => c.host, connectionLabel: (c) => c.host,
    useWritePolicy: () => ({ check: () => { policyChecks++; return check.promise; } }),
    IDLE_ACTION: { phase: "idle", message: "", startedAt: null, endedAt: null }, ENCODINGS: [], QUOTES: [], TYPE_CHOICES: [],
    SEPARATORS: [{ value: ",", label: "Comma" }], useSchemaCatalog: () => ({ catalog: { schemas: [{ name: "app" }] } }),
    useElapsed: () => 0, progressId: () => "csv-progress", errorText: (e) => e.message, writeFailure: (e) => ({ phase: "failed", message: e.message }),
    tableNameFromFile: () => "people", nameProblem: () => "", typeProblem: () => "", columnNames: (names) => names,
    chooseCsvFile: async () => ({ file_id: "file-1", name: "people.csv", size: 12 }),
    inspectCsv: async () => ({ format: { separator: ",", quote: "\"", header: true, encoding: "utf-8" },
      columns: [{ header: "name", name: "name", inferred: { sql_type: "TEXT", nullable: true } }], rows: [["Ana"]] }),
    planCsvImport: () => {
      const n = ++planCalls;
      if (auto) return Promise.resolve(planOf(`csv-review-${n}`));
      const d = deferred(); pending.push(d); return d.promise;
    },
    applyCsvImport: async (connection, token) => { sent.push({ host: connection.host, token }); return { status: "done" }; },
    csvImportProgress: () => new Promise(() => undefined), stopCsvImport: async () => ({}),
    declineCsvImport: async (token) => { discarded.push(token); return { discarded: true }; },
    api: async (path, body) => {
      if (path === "audit/declined") { refused.push({ reason: body.reason, host: body.connection.host }); return { audit_id: "a1" }; }
      if (path === "live/catalog") return { tables: [] };
      throw new Error(`unexpected ${path}`);
    },
    recordDeclined: async (...a) => { declined.push(a); },
  });
  const session = { id: 1, connection: { host: "A" }, target: { mode: "new", schema: "app", table: "" } };
  const currentKey = "A";
  const ended = [];
  const render = () => rt.render(() => mod.ImportCsv({ session, currentKey, show: 0, onRunning: () => undefined, onEnd: () => { ended.push(true); } }));
  const button = (label) => (function find(n) {
    if (!n || typeof n !== "object") return null;
    if (Array.isArray(n)) { for (const x of n) { const hit = find(x); if (hit) return hit; } return null; }
    if (n.type === "button" && n.props?.children?.includes?.(label) && n.props.onClick) return n;
    return find(n.props?.children);
  })(render());
  const step = async (name) => {
    render(); await settle(); render(); await settle();
    const handler = findHandler(render(), "onClick", name);
    assert.ok(handler, `ImportCsv: ${name}`);
    await handler(); await settle();
  };
  const refresh = async () => { render(); await settle(); render(); await settle(); };
  return { rt, sent, refused, declined, discarded, pending, ended, check: () => check, policyChecks: () => policyChecks, planCalls: () => planCalls,
    planOf, render, button, step, refresh };
}

/** Reviews abandoned outside step 4 and a second entry into Import. */
async function importCsvAbandonedUnit() {
  // Back from step 4, then Cancel: the review is discarded once, with no Audit row.
  {
    const w = await csvWizard();
    await w.step("chooseFile"); await w.step("go(step + 1)"); await w.step("go(step + 1)"); await w.step("go(step + 1)");
    w.render(); await settle();
    assert.equal(w.planCalls(), 1);
    const back = w.button("Back");
    assert.ok(back, "ImportCsv: Back on step 4");
    back.props.onClick(); await w.refresh();
    assert.deepEqual(w.discarded, [], "going back does not discard the review");
    w.button("Cancel").props.onClick(); await settle();
    assert.deepEqual(w.discarded, ["csv-review-1"], "Back then Cancel declines the token once");
    assert.deepEqual(w.declined, [], "a review left outside step 4 writes no Audit row");
    assert.equal(w.ended.length, 1);
    w.rt.unmount(); await settle();
    assert.deepEqual(w.discarded, ["csv-review-1"], "unmounting afterwards does not decline it again");
    assert.equal(w.sent.length, 0);
  }
  // Cancel on step 3 after a plan was issued, and unmount on step 3.
  for (const how of ["cancel", "unmount"]) {
    const w = await csvWizard();
    await w.step("chooseFile"); await w.step("go(step + 1)"); await w.step("go(step + 1)");
    await w.refresh();
    assert.equal(w.planCalls(), 1);
    assert.deepEqual(w.discarded, []);
    if (how === "cancel") w.button("Cancel").props.onClick(); else w.rt.unmount();
    await settle();
    assert.deepEqual(w.discarded, ["csv-review-1"], `${how} on step 3 declines the issued token once`);
    assert.deepEqual(w.declined, []);
    w.rt.unmount(); await settle();
    assert.deepEqual(w.discarded, ["csv-review-1"]);
  }
  // A second plan replaces the first: the first is declined, the second stays live.
  {
    const w = await csvWizard();
    await w.step("chooseFile"); await w.step("go(step + 1)"); await w.step("go(step + 1)");
    await w.refresh();
    assert.equal(w.planCalls(), 1);
    const change = findHandler(w.render(), "onChange", "setOnError");
    assert.ok(change, "ImportCsv: Bad rows");
    change("skip"); await w.refresh();
    assert.equal(w.planCalls(), 2, "a changed choice checks again");
    assert.deepEqual(w.discarded, ["csv-review-1"], "the replaced review is declined once");
    assert.deepEqual(w.declined, []);
    w.rt.unmount(); await settle();
    assert.deepEqual(w.discarded, ["csv-review-1", "csv-review-2"], "the live review goes when the wizard ends");
  }
  // A plan reply dropped as stale is declined; the newer one is kept.
  {
    const w = await csvWizard({ auto: false });
    await w.step("chooseFile"); await w.step("go(step + 1)"); await w.step("go(step + 1)");
    w.render(); await settle();
    assert.equal(w.pending.length, 1, "the first check is in flight");
    const change = findHandler(w.render(), "onChange", "setOnError");
    change("skip"); await w.refresh();
    assert.equal(w.pending.length, 2, "the changed choice starts a second check");
    w.pending[1].resolve(w.planOf("csv-review-new")); await settle();
    w.pending[0].resolve(w.planOf("csv-review-old")); await settle();
    assert.deepEqual(w.discarded, ["csv-review-old"], "the stale reply's token is declined once");
    w.rt.unmount(); await settle();
    assert.deepEqual(w.discarded, ["csv-review-old", "csv-review-new"]);
    assert.deepEqual(w.declined, []);
  }
  // Import entered twice before the policy check answers: one check, one apply.
  for (const change of [null, "B"]) {
    const w = await csvWizard();
    await w.step("chooseFile"); await w.step("go(step + 1)"); await w.step("go(step + 1)"); await w.step("go(step + 1)");
    w.render(); await settle();
    const start = findHandler(w.render(), "onClick", "startImport");
    assert.ok(start, "ImportCsv: Import");
    const first = start(), second = start();
    await settle();
    assert.equal(w.policyChecks(), 1, "a second click on Import does not start a second policy check");
    if (change) w.rt.unmount();
    w.check().resolve({ host: "A" });
    await first; await second; await settle(); await settle();
    if (change) {
      assert.equal(w.sent.length, 0);
      assert.equal(w.refused.length, 1, "one refusal is recorded");
      assert.deepEqual(w.discarded, ["csv-review-1"], "the refused review is declined once");
    } else {
      assert.deepEqual(w.sent, [{ host: "A", token: "csv-review-1" }], "one apply");
      assert.equal(w.refused.length, 0);
      assert.deepEqual(w.discarded, [], "a sent review is not declined");
    }
    assert.equal(w.policyChecks(), 1);
  }
}

export async function importCsvScopeUnit() {
  let cases = 0;
  for (const change of SCOPE_CHANGES) for (const policyFails of [false, true]) for (const cancelWhilePending of [false, true]) {
    cases++;
    const rt = hookRuntime(), sent = [], refused = [], declined = [], discarded = [];
    const check = deferred();
    const mod = await loadComponent("ImportCsv.tsx", { ...rt,
      // Debounces (250 ms) run at once; progress polling stays parked.
      window: { setTimeout: (fn, ms) => { if (ms === 250) fn(); return 0; }, clearTimeout: () => undefined },
      createPortal: (node) => node, useId: () => "csv", connectionKey: policyConnectionKey, connectionLabel: (c) => c.host,
      useWritePolicy: () => ({ check: () => check.promise }),
      IDLE_ACTION: { phase: "idle", message: "", startedAt: null, endedAt: null }, ENCODINGS: [], QUOTES: [], TYPE_CHOICES: [],
      SEPARATORS: [{ value: ",", label: "Comma" }], useSchemaCatalog: () => ({ catalog: { schemas: [{ name: "app" }] } }),
      useElapsed: () => 0, progressId: () => "csv-progress", errorText: (e) => e.message, writeFailure: (e) => ({ phase: "failed", message: e.message }),
      tableNameFromFile: () => "people", nameProblem: () => "", typeProblem: () => "", columnNames: (names) => names,
      chooseCsvFile: async () => ({ file_id: "file-1", name: "people.csv", size: 12 }),
      inspectCsv: async () => ({ format: { separator: ",", quote: "\"", header: true, encoding: "utf-8" },
        columns: [{ header: "name", name: "name", inferred: { sql_type: "TEXT", nullable: true } }], rows: [["Ana"]] }),
      planCsvImport: async () => ({ token: "csv-review-A", ready: true, blockers: [], privileges: [], problems: [], warnings: [], policy: null, rows: { valid: 1, invalid: 0, total: 1 },
        statements: { create: "CREATE TABLE `app`.`people` (`name` TEXT)", data_summary: "INSERT INTO `app`.`people` ... 1 row" },
        method: { chosen: "insert", load_data_available: true }, transaction: { mode: "all", commits: 1, every: 0 }, batches: 1, target: { rows_estimate: 0 } }),
      applyCsvImport: async (connection, token) => { sent.push({ host: connection.host, token }); return { status: "done" }; },
      csvImportProgress: () => new Promise(() => undefined), stopCsvImport: async () => ({}),
      declineCsvImport: async (token) => { discarded.push(token); return { discarded: true }; },
      api: async (path, body) => {
        if (path === "audit/declined") { refused.push({ reason: body.reason, host: body.connection.host }); return { audit_id: "a1" }; }
        if (path === "live/catalog") return { tables: [] };
        throw new Error(`unexpected ${path}`);
      },
      recordDeclined: async (...a) => { declined.push(a); },
    });
    const session = { id: 1, connection: { host: "A" }, target: { mode: "new", schema: "app", table: "" } };
    let currentKey = policyConnectionKey(session.connection);
    const render = () => rt.render(() => mod.ImportCsv({ session, currentKey, show: 0, onRunning: () => undefined, onEnd: () => undefined }));
    const step = async (name) => {
      render(); await settle(); render(); await settle();
      const handler = findHandler(render(), "onClick", name);
      assert.ok(handler, `ImportCsv: ${name}`);
      await handler(); await settle();
    };
    await step("chooseFile");
    await step("go(step + 1)");
    await step("go(step + 1)");
    await step("go(step + 1)");
    render(); await settle();
    const start = findHandler(render(), "onClick", "startImport");
    assert.ok(start, "ImportCsv: Import");
    start();
    await settle();
    const tree = render();
    assert.equal(sent.length, 0, "the policy check comes before the import");
    const cancelButton = (function find(n) {
      if (!n || typeof n !== "object") return null;
      if (Array.isArray(n)) { for (const x of n) { const hit = find(x); if (hit) return hit; } return null; }
      if (n.type === "button" && n.props?.children?.includes?.("Cancel") && n.props.onClick) return n;
      return find(n.props?.children);
    })(tree);
    assert.equal(cancelButton?.props.disabled, true, "Cancel waits while Import checks the write policy");
    if (cancelWhilePending) { cancelButton.props.onClick(); render(); }
    changeScope(change, (next) => { currentKey = policyConnectionKey(next); render(); }, () => rt.unmount());
    if (policyFails) check.reject(new Error("store busy")); else check.resolve(checkedConnection(change));
    await settle(); await settle();
    assert.equal(declined.length, 0, "a pending Import is not recorded as a user decline");
    if (change || policyFails) {
      assert.equal(sent.length, 0, `${change}: a stale import is never sent`);
      assert.deepEqual(refused, [{ reason: !movedScope(change) && policyFails ? "policy_unknown" : "policy_changed", host: "A" }], `${change}: the refusal is recorded once`);
      assert.deepEqual(discarded, ["csv-review-A"], `${change}: the refused review is discarded on the server once`);
      const message = jsxText(render());
      if (movedScope(change) || (change === "unmount" && !policyFails))
        assert.match(message, /Nothing was sent to A:.*changed before sending/);
      else if (policyFails) assert.match(message, /saved connections could not be read \(store busy\)\. Nothing was sent\./);
      else assert.match(message, /connection or its write policy changed\. Nothing was sent\./);
    } else {
      assert.deepEqual(sent, [{ host: "A", token: "csv-review-A" }], "an unchanged scope sends once");
      assert.deepEqual(refused, []);
      assert.deepEqual(discarded, [], "a sent review is not discarded");
    }
  }
  await importCsvAbandonedUnit();
  console.log(`ImportCsv: ${cases} scope/pending-policy/Cancel cases and the abandoned-review cases passed`);
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  await reviewedActionsUnit();
  await connectionIdentityUnit();
  await pendingConnectionLabelsUnit();
  await sendKillScopeUnit();
  await massKillScopeUnit();
  await variableSheetScopeUnit();
  await parameterBatchScopeUnit();
  await importCsvScopeUnit();
}
