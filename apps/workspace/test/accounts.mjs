// Run with: node test/accounts.mjs (after npm run build). A fixture shell
// exercises provider races and account interactions; server-nav.mjs checks
// the packaged registration. --unit needs no browser or loopback server.
// No existing source or packaged asset is rewritten by this suite.
import assert from "node:assert/strict";
import { objectAuditFixture, assertObjectHistory } from "./object-changes-fixture.mjs";
import path from "node:path";
import fs from "node:fs/promises";
import { execFileSync } from "node:child_process";
import { fileURLToPath, pathToFileURL } from "node:url";
import { build, transformWithEsbuild } from "vite";
import { open, pause } from "./perf-harness.mjs";

const workspace = fileURLToPath(new URL("../", import.meta.url));
const source = name => JSON.stringify(path.join(workspace, "src", name));
// Allows meaningful executable checks when loopback servers are forbidden.
// This uses the real TS modules and mocked fetch; it does not claim UI QA.
if (process.argv.includes("--unit")) {
  const id = "\0account-unit";
  const result = await build({ root: workspace, configFile: false, publicDir: false, logLevel: "error",
    plugins: [{ name: "account-unit", resolveId(value) { if (value === id) return id; }, load(value) {
      if (value === id) return `export { compactChanges, AccountsView } from ${source("Accounts.tsx")};
        export { privilegeResult, privilegeButtonProps, targetPrivilege } from ${source("privileges.ts")};
        export { observedScopes, planAccount, applyAccount, declineAccount, planAccountGroups, applyAccountGroups, declineAccountGroups, previewAccountPlan, roleLabel } from ${source("accountsApi.ts")};`;
    } }], build: { ssr: true, write: false, rollupOptions: { input: id, output: { inlineDynamicImports: true } } } });
  const temporary = await fs.mkdtemp(path.join(workspace, ".accounts-unit-"));
  try {
    const module = path.join(temporary, "unit.mjs");
    await fs.writeFile(module, result.output.find(f => f.type === "chunk").code);
    const { compactChanges, privilegeResult, privilegeButtonProps, targetPrivilege, observedScopes, planAccount, applyAccount, declineAccount, planAccountGroups, applyAccountGroups, declineAccountGroups, previewAccountPlan, roleLabel, AccountsView } = await import(pathToFileURL(module));
    assert.equal(privilegeResult({ state: "denied", missing: [["CONNECTION_ADMIN"]], reason: "Denied", grant_sql: "GRANT CONNECTION_ADMIN ON *.* TO 'app'@'%';" }).grantSql,
      "GRANT CONNECTION_ADMIN ON *.* TO 'app'@'%';");
    assert.equal(privilegeResult({ state: "denied", missing: [["CONNECTION_ADMIN"]], reason: "Denied", grant_sql: null }).grantSql, null);
    assert.equal(privilegeResult({ state: "denied", missing: [["CONNECTION_ADMIN"]], reason: "Denied" }).grantSql, null);
    assert.equal(privilegeResult({ state: "allowed", missing: [], reason: "OK", grant_sql: "GRANT SELECT ON *.* TO 'app'@'%';" }).grantSql, null);
    // V3: targetPrivilege reuses generic.grantSql only when it grants exactly
    // the hint's need (never for a later alternative or an empty need).
    const multiAltGeneric = privilegeResult({
      state: "denied",
      missing: [["SYSTEM_VARIABLES_ADMIN"], ["SUPER"]],
      reason: "Needs SYSTEM_VARIABLES_ADMIN or SUPER.",
      grant_sql: "GRANT SYSTEM_VARIABLES_ADMIN ON *.* TO 'app'@'%';",
    });
    assert.equal(
      targetPrivilege(multiAltGeneric, { allowed: false, need: "SYSTEM_VARIABLES_ADMIN" }).grantSql,
      "GRANT SYSTEM_VARIABLES_ADMIN ON *.* TO 'app'@'%';",
      "V3: hint matching the primary alternative reuses generic.grantSql",
    );
    assert.equal(
      targetPrivilege(multiAltGeneric, { allowed: false, need: "SYSTEM_VARIABLES_ADMIN or SUPER" }).grantSql,
      "GRANT SYSTEM_VARIABLES_ADMIN ON *.* TO 'app'@'%';",
      "V3: hint matching the exact generic alternatives reuses generic.grantSql",
    );
    assert.equal(
      targetPrivilege(multiAltGeneric, { allowed: false, need: "SUPER" }).grantSql,
      null,
      "V3: hint matching a later alternative never reuses generic.grantSql for the first alternative",
    );
    assert.equal(
      targetPrivilege(multiAltGeneric, { allowed: false, need: "" }).grantSql,
      null,
      "V3: empty hint.need never reuses generic.grantSql",
    );
    assert.equal(
      targetPrivilege(multiAltGeneric, { allowed: false }).grantSql,
      null,
      "V3: omitted hint.need never reuses generic.grantSql",
    );
    assert.equal(
      targetPrivilege(multiAltGeneric, { allowed: false, need: "SYSTEM_VARIABLES_ADMIN and PERSIST_RO_VARIABLES_ADMIN" }).grantSql,
      null,
      "V3: stricter compound hint.need never reuses generic.grantSql",
    );
    assert.equal(
      targetPrivilege(multiAltGeneric, { allowed: false, need: "SUPER", grant_sql: "GRANT SUPER ON *.* TO 'app'@'%';" }).grantSql,
      "GRANT SUPER ON *.* TO 'app'@'%';",
      "V3: explicit hint.grant_sql always wins",
    );
    assert.equal(
      targetPrivilege(multiAltGeneric, { allowed: false, need: "SYSTEM_VARIABLES_ADMIN", grant_sql: null }).grantSql,
      null,
      "V3: explicit null hint.grant_sql suppresses generic.grantSql",
    );
    assert.equal(privilegeResult().state, "unknown");
    assert.equal(privilegeResult().disabledReason, "");
    const gate = privilegeResult({ state: "denied", missing: [["SUPER"], ["CONNECTION_ADMIN"]], reason: "Denied" }, "app@%");
    assert.deepEqual(gate.missing, ["SUPER", "CONNECTION_ADMIN"]); assert.match(gate.disabledReason, /app@%/);
    let clicks = 0, prevented = 0;
    const e = { preventDefault() { prevented++; }, stopPropagation() {} };
    const off = privilegeButtonProps(gate, () => clicks++, "", "missing-privilege");
    assert.equal(off["aria-describedby"], "missing-privilege"); assert.ok(!Object.hasOwn(off, "aria-description")); off.onClick(e);
    assert.equal(off["aria-disabled"], true); assert.equal(clicks, 0); assert.equal(prevented, 1);
    privilegeButtonProps(privilegeResult(), () => clicks++).onClick(e); assert.equal(clicks, 1);
    privilegeButtonProps(privilegeResult(), () => clicks++, "Stale connection").onClick(e); assert.equal(clicks, 1);
    assert.equal(privilegeResult({ ...gate, grey_out: false }).disabledReason, "");
    assert.equal(privilegeResult({ state: "denied", missing: [], reason: "Unsupported", available: false }).available, false);
    const draft = [{ operation: "grant", level: "global", privileges: ["SELECT"] }, { operation: "grant", level: "global", privileges: ["UPDATE"] },
      { operation: "revoke", level: "global", privileges: ["INSERT"] }, { operation: "grant", level: "table", database: "a", table: "b", privileges: ["SELECT"] }];
    const compact = compactChanges(draft);
    assert.equal(compact.length, 3); assert.deepEqual(compact[0].privileges, ["SELECT", "UPDATE"]); assert.deepEqual(draft[0].privileges, ["SELECT"]);
    assert.equal(compactChanges([{ operation: "revoke", privileges: ["GRANT OPTION"] }, { operation: "revoke", privileges: ["SELECT"] }]).length, 2);
    const model = { global: ["USAGE", "SELECT"], dynamic: ["SYSTEM_USER"], global_grantable: ["SELECT"], schemas: [{ database: "db", pattern: "db%", wildcard: true, privs: ["SELECT"], grantable: false }], tables: [], columns: [], routines: [], proxies: [], restrictions: [], roles: [], unparsed: [] };
    const scopes = observedScopes({ model });
    assert.deepEqual(scopes[0].cells.map(c => c.privilege), ["SELECT", "SYSTEM_USER"]); assert.equal(scopes[1].database, "db%"); assert.equal(scopes[1].pattern, true);
    const projected = [{ id: "x", cells: [{ direct: false, via: "role reader" }] }];
    assert.equal(observedScopes({ grant_scopes: projected, model }), projected);
    const requests = [];
    const connection = { host: "server", port: 3306, user: "actor", name: "test", database: "", ssl_mode: "DISABLED" };
    const target = { name: "app", host: "%" };
    let response = { before: { model, roles: [], default_roles: [], attributes: {}, grants: [] }, request: { operation: "password", user: "app", host: "%" }, plan_id: "opaque", expect: "fingerprint", statements: ["GRANT SELECT ON *.* TO `app`@`%`"], policy: { action: "confirm", text: "Confirm" }, guards: { blocked: [], typed_name: "" } };
    globalThis.fetch = async (url, options) => { if (url === "/api/auth/session") return { ok: true, json: async () => ({ token: "test-token" }) }; requests.push({ url, body: JSON.parse(options.body), token: options.headers["X-Myflames-Token"] }); return { ok: true, json: async () => response }; };
    const plan = await planAccount(connection, target, [{ operation: "password" }], "one-request-secret");
    assert.equal(requests[0].body.user, "app"); assert.equal(requests[0].body.password, "one-request-secret"); assert.equal(requests[0].token, "test-token");
    await applyAccount(connection, plan, "app@%", "reentered-secret");
    assert.equal(requests[1].body.plan_id, "opaque"); assert.equal(requests[1].body.expect, "fingerprint"); assert.equal(requests[1].body.confirmed, true);
    assert.equal(requests[1].body.password, "reentered-secret"); assert.ok(!Object.hasOwn(requests[1].body, "statements"));
    await declineAccount(connection, { ...plan, operation: "grant", name: "app", host: "%", change_set_id: "set" });
    assert.equal(requests[2].url, "/api/audit/declined"); assert.equal(requests[2].body.target.plan_id, "opaque");
    await assert.rejects(planAccount(connection, target, draft.slice(0, 2)), /one operation/);
    assert.equal(requests.length, 3, "unsupported batches never reach the endpoint");
    await applyAccount(connection, { ...plan, generates_password: true }, "");
    assert.ok(!Object.hasOwn(requests[3].body, "password"), "generated passwords are supplied only by the backend");
    const roles = [{ operation: "roles", mode: "grant", roles: [{ name: "r1", host: "%" }] }, { operation: "roles", mode: "grant", roles: [{ name: "r2", host: "%" }] }];
    assert.deepEqual(compactChanges(roles)[0].roles.map(r => r.name), ["r1", "r2"]);
    assert.equal(compactChanges([...roles, { ...roles[0], admin_option: true }]).length, 2, "mixed admin options need separate groups");
    const preview = previewAccountPlan({ ...response, request: { operation: "revoke", privileges: ["SELECT"], level: "global" } });
    assert.equal(preview[0].before, "Granted; grant option"); assert.equal(preview[0].after, "Direct privilege removed");
    assert.equal(previewAccountPlan({ ...response, request: { operation: "grant", privileges: ["INSERT"], level: "global" } })[0].before, "No direct grant read");
    assert.equal(previewAccountPlan({ ...response, request: { operation: "roles", mode: "grant", roles: roles[0].roles } })[0].after, "Granted");
    assert.equal(roleLabel({ name: "reader", host: "" }), "reader", "MariaDB roles have no host suffix");
    assert.equal(previewAccountPlan({ ...response, request: { operation: "roles", mode: "default", roles: [{ name: "reader", host: "" }] } })[0].after, "reader");
    // Exercise the real batch HTTP adapter with one-shot handles and a
    // fingerprint that changes after every applied operation.
    const batchEdits = [draft[0], draft[3], draft[2]];
    let serial = 0, fp = 0, failPlan = -1, failApply = -1, drift = "", plannedIndex = 0, appliedIndex = 0;
    let batchEvents = [], handles = new Map();
    const resetBatch = () => { serial = fp = plannedIndex = appliedIndex = 0; failPlan = failApply = -1; drift = ""; batchEvents = []; handles = new Map(); };
    globalThis.fetch = async (url, options) => {
      const body = JSON.parse(options.body); batchEvents.push({ url, body });
      if (url.endsWith("/plan")) {
        if (plannedIndex++ === failPlan) return { ok: false, status: 400, json: async () => ({ error: "Scope cannot be planned." }) };
        const p = { ...response, name: target.name, host: target.host, operation: body.operation, status: "ready",
          plan_id: `batch-${++serial}`, change_set_id: `set-${serial}`, expect: `fp-${fp}`,
          request: { ...body }, warnings: drift === "warning" ? ["New warning"] : [],
          guards: { blocked: [], typed_name: drift === "guard" ? "other@%" : "app@%" },
          statements: [`${body.operation} ${body.level} ${body.privileges.join(",")} ${drift === "sql" ? "changed" : ""}`] };
        handles.set(p.plan_id, p); return { ok: true, json: async () => p };
      }
      if (url.endsWith("/apply")) {
        assert.ok(handles.has(body.plan_id), "one-shot plan must exist"); handles.delete(body.plan_id);
        assert.equal(body.expect, `fp-${fp}`, "fingerprint must include previous applied groups");
        assert.equal(body.typed_name, "app@%");
        const status = appliedIndex++ === failApply ? "refused" : "applied";
        if (status === "applied") fp++;
        return { ok: true, json: async () => ({ status, message: status, statements: [], diff: {}, warnings: [], audit_ids: [] }) };
      }
      return { ok: true, json: async () => ({ status: "declined" }) };
    };
    const typed = { '["app","%"]': "app@%" }, check = async () => {};
    let groups = await planAccountGroups(connection, target, batchEdits);
    assert.equal(groups.length, 3);
    const reviewedHandles = groups.map(g => g.plan.plan_id);
    let outcome = await applyAccountGroups(connection, groups, typed, check);
    assert.deepEqual(outcome.map(o => o.status), ["applied", "applied", "applied"]);
    assert.deepEqual(batchEvents.map(e => e.url.split("/").at(-1)), ["plan", "plan", "plan", "plan", "apply", "plan", "apply", "plan", "apply"]);
    assert.ok(batchEvents.filter(e => e.url.endsWith("/apply")).every(e => !reviewedHandles.includes(e.body.plan_id)));
    assert.deepEqual(batchEvents.filter(e => e.url.endsWith("/apply")).map(e => e.body.expect), ["fp-0", "fp-1", "fp-2"]);
    resetBatch(); failPlan = 1;
    groups = await planAccountGroups(connection, target, batchEdits);
    assert.match(groups[1].error, /Scope cannot be planned/); assert.ok(groups[2].plan, "later groups still get a review");
    outcome = await applyAccountGroups(connection, groups, typed, check);
    assert.ok(outcome.every(o => o.status === "not_sent")); assert.equal(batchEvents.length, 3);
    await declineAccountGroups(connection, groups);
    assert.equal(batchEvents.filter(e => e.url.endsWith("/declined")).length, 2, "one decline per planned group");
    outcome = await applyAccountGroups(connection, groups.filter(g => g.plan), typed, check);
    assert.deepEqual(outcome.map(o => o.status), ["applied", "applied"]);
    resetBatch(); groups = await planAccountGroups(connection, target, batchEdits); failApply = 1;
    outcome = await applyAccountGroups(connection, groups, typed, check);
    assert.deepEqual(outcome.map(o => o.status), ["applied", "failed", "not_sent"]);
    assert.equal(batchEvents.filter(e => e.url.endsWith("/apply")).length, 2);
    for (const change of ["sql", "guard", "warning"]) {
      resetBatch(); groups = await planAccountGroups(connection, target, batchEdits); drift = change;
      outcome = await applyAccountGroups(connection, groups, typed, check);
      assert.deepEqual(outcome.map(o => o.status), ["failed", "not_sent", "not_sent"]);
      assert.equal(batchEvents.filter(e => e.url.endsWith("/apply")).length, 0, `changed ${change} requires review`);
    }
    resetBatch(); groups = await planAccountGroups(connection, target, batchEdits);
    let checks = 0;
    outcome = await applyAccountGroups(connection, groups, typed, async () => { if (++checks === 2) throw new Error("Connection switched while planning"); });
    assert.equal(outcome[0].status, "failed"); assert.match(outcome[0].message, /Connection switched/);
    assert.equal(batchEvents.filter(e => e.url.endsWith("/apply")).length, 0);
    resetBatch(); groups = await planAccountGroups(connection, target, batchEdits);
    const fetchBatch = globalThis.fetch;
    globalThis.fetch = async (url, options) => { if (url.endsWith("/apply")) throw new Error("Lost reply"); return fetchBatch(url, options); };
    outcome = await applyAccountGroups(connection, groups, typed, check);
    assert.deepEqual(outcome.map(o => o.status), ["failed", "not_sent", "not_sent"]); assert.match(outcome[0].message, /may have run/);
    globalThis.fetch = async () => ({ ok: true, json: async () => response });
    // Re-render real Python account-list reports from all five recorded
    // servers. Fixtures are credential-free backend outputs, not UI guesses.
    const reports = JSON.parse(execFileSync("python3", ["-c", `
import json, sys
sys.path.insert(0, 'test')
import _accounts_replay as replay
from myflames import accounts, privileges
out = []
for server in replay.SERVERS:
    conn, data = replay.reads(server)
    catalog = json.loads((replay.FIXTURES / ('show-privileges-' + server + '.json')).read_text())
    for call in catalog['sessions']['root']['calls']:
        conn.answers.setdefault(call['sql'], call)
    listing = accounts.list_accounts(conn)
    detail = accounts.read_account(conn, 'acct_app', '%')
    actor, _ = replay.session(server, 'acct_ops')
    out.append({'listing': listing, 'detail': detail, 'privileges': privileges.read_privileges(actor)})
print(json.dumps(out))
`], { cwd: path.resolve(workspace, "../.."), env: { ...process.env, HOME: temporary, USERPROFILE: temporary, MYFLAMES_SECRET_BACKEND: "vault", PYTHONDONTWRITEBYTECODE: "1" }, encoding: "utf8" }));
    const { createElement } = await import("react");
    const { renderToStaticMarkup } = await import("react-dom/server");
    for (const { listing, detail, privileges } of reports) {
      assert.ok(Array.isArray(listing.role_grants)); assert.equal(listing.roles, undefined);
      assert.ok(!Object.hasOwn(privileges.actions, "alter_user"));
      for (const key of ["lock_account", "unlock_account", "expire_password", "set_own_password"]) assert.ok(privileges.actions[key]);
      assert.ok(observedScopes(detail).length);
      const markup = renderToStaticMarkup(createElement(AccountsView, { connection, report: { key: "fixture", label: "fixture", report: listing }, onReport() {}, selection: { key: "", select() {} } }));
      assert.ok(markup.includes("acct_app")); assert.ok(markup.includes("Accounts read")); assert.ok(!markup.includes("No threshold"));
    }
    const unreadableReason = "Only the connected account is listed: listing users and roles needs SELECT on the mysql database.";
    const unreadable = { schema_version: "accounts-1.0", engine: "mysql", version: "8.4.0", complete: false,
      accounts: [{ name: "limited", host: "%", connected: true }], role_grants: [], default_roles: [], warnings: [unreadableReason] };
    const unreadableMarkup = renderToStaticMarkup(createElement(AccountsView, { connection,
      report: { key: "fixture", label: "fixture", report: unreadable }, onReport() {}, selection: { key: "", select() {} } }));
    assert.match(unreadableMarkup, /Not judged/);
    assert.ok(unreadableMarkup.includes(unreadableReason), "the actual unreadable-list reason is visible");
    assert.match(unreadableMarkup, /data-col="details"/);
    assert.match(unreadableMarkup, /Not readable/);
    for (const key of ["type", "locked", "expired", "risk", "plugin"]) assert.ok(!unreadableMarkup.includes(`data-col="${key}"`), `unreadable metadata omits ${key}`);
    response = { ...response, plan_id: "" };
    await assert.rejects(planAccount(connection, target, [{ operation: "lock" }]), /complete reviewable/);
    await assert.rejects(planAccount(connection, target, []), /No pending/);
    console.log("accounts unit: gate states, disabled activation, pending compaction, grant projection, exact API payloads, password re-entry, real backend list rendering batch order, fresh fingerprints, per-group failures, cancel audits and malformed-plan refusal passed");
  } finally { await fs.rm(temporary, { recursive: true, force: true }); }
  process.exit(0);
}
const entry = "\0accounts-fixture.tsx";
const built = await build({ root: workspace, configFile: false, publicDir: false, logLevel: "error",
  plugins: [{ name: "accounts-fixture", resolveId(id) { if (id === entry) return id; }, async load(id) {
    if (id !== entry) return null;
    const fixture = `
      import React, {useState} from ${JSON.stringify(path.join(workspace, "node_modules/react/index.js"))};
      import {createRoot} from ${JSON.stringify(path.join(workspace, "node_modules/react-dom/client.js"))};
      import {AccountsView, compactChanges} from ${source("Accounts.tsx")};
      import {PrivilegesProvider, PrivilegeWhyHost, PrivilegeGate, usePrivileges, privilegeResult} from ${source("privileges.ts")};
      import {InspectorContext, ColumnStoreContext, useColumnStore} from ${source("kit.tsx")};
      import {ViewOnScreenContext} from ${source("viewOnScreen.ts")};
      import {WritePolicyContext} from ${source("Connections.tsx")};
      import ${source("style.css")}; import ${source("kit.css")}; import ${source("server.css")};
      window.accountTest = { compactChanges, privilegeResult };
      function Probe() { const p = usePrivileges(); return <div className="test-probes">
        <button onClick={() => p.refresh()}>Refresh privileges</button>
        <button onClick={() => p.accountChanged()}>Account changed</button>
        <button onClick={() => p.refresh(true)}>Fresh privileges</button>
        <PrivilegeGate action="kill" onClick={() => window.killCalls = (window.killCalls || 0) + 1}>Kill probe</PrivilegeGate>
        <PrivilegeGate action="explain" write={false} onClick={() => window.explainCalls = (window.explainCalls || 0) + 1}>Explain probe</PrivilegeGate>
      </div>; }
      function Fixture() {
        const [connection, setConnection] = useState({name:"Test A", host:"127.0.0.1",port:3306,user:"operator",database:"",ssl_mode:"DISABLED",type:"production"});
        const [report,setReport] = useState(null), [selected, select] = useState("");
        const [inspector,setInspector] = useState(true), [revision,setRevision] = useState(0);
        const [width,setWidth] = useState(window.innerWidth);
        const [onScreen,setOnScreen] = useState(false), [columns,setColumns] = useState({});
        window.accountColumns = columns;
        const columnStore = useColumnStore(columns, setColumns);
        React.useEffect(() => { const f = () => setWidth(window.innerWidth); window.addEventListener("resize", f); return () => window.removeEventListener("resize", f); }, []);
        return <WritePolicyContext.Provider value={{blocked:"",check:async()=>connection}}>
          <PrivilegesProvider connection={connection} connectRevision={revision}>
            <PrivilegeWhyHost>
            <div className="test-probes"><button onClick={()=>setConnection(c=>({...c,host:c.host === "127.0.0.1" ? "127.0.0.2" : "127.0.0.1"}))}>Switch connection</button>
              <button onClick={()=>setConnection(c=>({...c,read_only:!c.read_only}))}>Toggle read-only</button>
              <button onClick={()=>setRevision(n=>n+1)}>Reconnect</button>
              <button onClick={()=>setOnScreen(v=>!v)}>Toggle Accounts visibility</button></div><Probe/>
            <InspectorContext.Provider value={{open:inspector,setOpen:setInspector,width:440,setWidth:()=>{},sheet:width<1040}}>
              <ColumnStoreContext.Provider value={columnStore}>
                <ViewOnScreenContext.Provider value={onScreen}><div hidden={!onScreen}>
                  <AccountsView connection={connection} report={report} onReport={setReport} onBack={()=>setInspector(false)}
                    selection={{key:selected,select:(key,open)=>{select(key);if(open)setInspector(true);}}}/>
                </div></ViewOnScreenContext.Provider>
              </ColumnStoreContext.Provider>
            </InspectorContext.Provider>
            </PrivilegeWhyHost>
          </PrivilegesProvider>
        </WritePolicyContext.Provider>;
      }
      createRoot(document.getElementById("root")).render(<Fixture/>);
    `;
    return (await transformWithEsbuild(fixture, path.join(workspace, "fixture.tsx"), { loader: "tsx", jsx: "automatic" })).code;
  } }], build: { write: false, target: "es2020", minify: false, rollupOptions: { input: entry, output: { format: "iife", inlineDynamicImports: true } } } });
if (process.argv.includes("--compile-only")) { console.log("accounts browser fixture compiled; interactions not run"); process.exit(0); }
const output = built.output;
const js = output.find(f => f.type === "chunk").code;
const css = output.filter(f => f.type === "asset" && f.fileName.endsWith(".css")).map(f => f.source).join("\n");
const html = '<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="stylesheet" href="/__accounts.css"></head><body><div id="root"></div><script src="/__accounts.js"></script></body></html>';
const content = (contentType, body) => (_body, request) => { void request.respond({ status: 200, contentType, body }); return null; };
const allowed = { state: "allowed", missing: [], reason: "Required privileges are present." };
const unknown = { state: "unknown", missing: ["SELECT"], reason: "Object privileges cannot be proven absent." };
const denied = {
  state: "denied",
  missing: [["CONNECTION_ADMIN"], ["SUPER"]],
  need: "CONNECTION_ADMIN or SUPER",
  reason: "Global privileges are absent.",
  grey_out: true,
  grant_sql: "GRANT CONNECTION_ADMIN ON *.* TO 'operator'@'localhost';",
};
let actions = Object.fromEntries(["create_user", "create_role", "lock_account", "unlock_account", "expire_password", "set_own_password", "rename_user", "drop_user", "drop_role", "set_password", "grant", "revoke", "grant_role", "revoke_role", "default_roles"].map(k => [k, allowed]));
let privilegeReads = 0, privilegeDelay = 0, planDelay = 0, planFailure = false, applyFailure = false;
let planFailureAt = -1, applyRefusalAt = -1, applyCount = 0;
let planCount = 0, nextTyped = "", nextWarnings = [], defaultRole = [], engine = "mysql";
const model = { global: ["SELECT", "INSERT", "UPDATE"], dynamic: ["BACKUP_ADMIN"], global_grantable: ["SELECT", "INSERT", "UPDATE", "BACKUP_ADMIN"], static_grant_option: true, schemas: [], tables: [{ database: "inventory", table: "items", privs: ["SELECT"], grantable: false }], columns: [], routines: [], proxies: [], restrictions: [], roles: [], unparsed: [] };
const target = { name: "app<probe>", host: "%" };
let fingerprint = 1;
let grants = ["GRANT SELECT ON *.* TO `app<probe>`@`%`"];
const detail = (user, host = "%") => ({ schema_version: "account-1.0", name: user, host, role: user === "reader", system: user === "mysql.sys", engine, version: engine === "mysql" ? "8.4.0" : "11.4.13-MariaDB", exists: true,
  fingerprint: `fp-${fingerprint}`, grants, attributes: { locked: user === "mysql.sys" || user === "reader", expired: false, plugin: "caching_sha2_password" }, model,
  roles: [{ name: "reader", host: "%", admin_option: false }], default_roles: defaultRole, defaults_checked: true, warnings: [],

});
const list = { schema_version: "accounts-1.0", engine: "mysql", version: "8.4.0", complete: true, warnings: [],
  accounts: [{ ...target, plugin: "caching_sha2_password", locked: false, expired: false, role: false }, { name: "reader", host: "%", role: true, locked: true }, { name: "mysql.sys", host: "localhost", locked: true }],
  role_grants: [{ role: { name: "reader", host: "%" }, grantee: target, admin_option: false }], default_roles: [] };
const grantMode = process.argv.includes("--grants");
let scopeDelay = 0, scopeFailure = false, columnFailure = false;
const granted = new Set();
const catalog = {
  global: [{name:"SELECT"}, {name:"FLUSH_TABLES", dynamic:true, grantable_here:true, description:"Flush tables."}],
  database: [{name:"CREATE ROUTINE",dynamic:false,grantable_here:true,description:"Create stored routines."}, {name:"SELECT",grantable_here:true}, {name:"GLOBAL_ONLY_TEST",grantable_here:false}],
  table: [{name:"SELECT",grantable_here:true}], column:[{name:"SELECT",grantable_here:true}],
  routine:[{name:"EXECUTE",grantable_here:true}], proxy:[{name:"PROXY",grantable_here:true,description:"Act as another account."}]
};
const baseDetail = detail;
const readDetail = (user, host = "%") => {
  const value = baseDetail(user, host);
  if (!grantMode) return value;
  return {...value, role:user === "reader", privilege_catalog:catalog, privilege_catalog_meta:{engine,version:value.version,source:"server"}, grant_scopes:[
    {id:"server:global",label:"*.*",level:"global",cells:model.global.map(privilege=>({privilege,direct:true,grantable:false}))},
    ...["shop","inventory","literal_name","mysql"].map(database=>({id:`server:${database}`,label:`${database}.*`,level:"database",database,pattern:false,system:database==="mysql",
      cells:granted.has(`${user}:${database}`)?[{privilege:"CREATE ROUTINE",direct:true,grantable:false}]:[]})),
    {id:"server:items",label:"inventory.items",level:"table",database:"inventory",table:"items",cells:[{privilege:"SELECT",direct:true,grantable:false}]}
  ]};
};
let latestPlan;
let holdApply = false, releaseApply = null;
let holdRead = false, releaseRead = null, detailOverride = null;
let h;
try {
  h = await open("/api/accounts/list", "accounts", {
    "/api/audit/object": objectAuditFixture,
    "/": content("text/html", html), "/__accounts.js": content("text/javascript", js), "/__accounts.css": content("text/css", css),
    "/api/live/privileges": () => { privilegeReads++; return { status: 200, delay: privilegeDelay, body: { schema_version: "privileges-1.0", account: "operator@localhost", actions: { kill: denied, explain: unknown, ...actions } } }; },
    "/api/accounts/read": (body, request) => {
      const base = readDetail(body.user, body.host);
      const response = { status: 200, body: detailOverride ? detailOverride(base, body) : base };
      if (holdRead) {
        releaseRead = () => {
          if (!request.isInterceptResolutionHandled()) {
            void request.respond({ status: response.status, contentType: "application/json", body: JSON.stringify(response.body) });
          }
        };
        return null;
      }
      return response;
    },
    "/api/accounts/scope-objects": body => ({status:scopeFailure ? 400 : 200, delay:scopeDelay,
      body:scopeFailure ? {error:"Object list unavailable."} : {database:body.database,tables:[{name:body.database==="shop"?"orders":"items"}],procedures:[{name:"recount"}],functions:[{name:"total"}],truncated:true,warnings:[]}}),
    "/api/live/table-columns": body => ({status:columnFailure ? 400 : 200,
      body:columnFailure ? {error:"Column list unavailable."} : {schema:body.schema,table:body.table,
        columns:[{name:"id",type:"int",nullable:false,default:null,key:"PRI",extra:"auto_increment"},{name:"status",type:"varchar(20)",nullable:false,default:null,key:"",extra:""}]}}),
    "/api/accounts/plan": body => {
      planCount++;
      if (planFailure || planCount === planFailureAt) return { status: 400, body: { error: "The account changed during review." } };
      latestPlan = { schema_version: "account-plan-1.0", plan_id: `plan-${planCount}`, change_set_id: `set-${planCount}`, name: body.user, host: body.host, role: body.role,
        operation: body.operation, account: body.user, engine, version: engine === "mysql" ? "8.4.0" : "11.4.13-MariaDB",
        request: Object.fromEntries(Object.entries(body).filter(([k]) => !["connection", "password"].includes(k))), before: structuredClone(readDetail(body.user, body.host)), generates_password: !!body.random_password, expect: `fp-${fingerprint}`, status: "ready",
        statements: body.operation === "password" || body.operation === "create" ? ["ALTER USER `app<probe>`@`%` IDENTIFIED BY '[redacted]'"]
          : body.operation === "drop" ? [`DROP ${body.role ? "ROLE" : "USER"} \`${body.user}\`@\`${body.host}\``]
          : [`${body.operation.toUpperCase()} ${(body.privileges || ["reader"]).join(", ")} ON *.* ${body.operation === "revoke" ? "FROM" : "TO"} ` + "`app<probe>`@`%`"],
        warnings: nextWarnings, guards: { blocked: [], typed_name: nextTyped }, privileges: unknown, policy: { action: "confirm", text: "Production: confirm this account change." } };
      if (grantMode && body.level === "database") latestPlan.statements = [`GRANT ${body.privileges.join(", ")} ON \`${body.database.replaceAll("_", "\\_")}\`.* TO \`${body.user}\`@\`${body.host}\``];
      return { status: 200, body: latestPlan, delay: planDelay };
    },
    "/api/accounts/apply": (body, request) => {
      applyCount++;
      assert.equal(body.confirmed, true); assert.equal(body.plan_id, latestPlan.plan_id); assert.equal(body.expect, latestPlan.expect);
      assert.equal(Object.hasOwn(body, "password"), ["create", "password"].includes(latestPlan.operation) && !latestPlan.generates_password && !latestPlan.role);
      assert.ok(!Object.hasOwn(body, "plan"));
      if (applyFailure) return { status: 500, body: { error: "Connection lost." } };
      if (applyCount === applyRefusalAt) return { status: 200, body: { schema_version: "account-change-1.0", status: "refused", message: "Account changed before sending.", statements: [], diff: {}, warnings: [], audit_ids: ["refused"] } };
      assert.equal(body.expect, `fp-${fingerprint}`);
      const before = structuredClone(detail(target.name));
      fingerprint++;
      if (grantMode && latestPlan.request.level === "database") granted.add(`${latestPlan.name}:${latestPlan.request.database}`);
      if (latestPlan.request.privileges?.includes("GRANT OPTION")) {
        model.static_grant_option = latestPlan.operation === "grant";
        model.global_grantable = [...(model.static_grant_option ? model.global : []), ...model.dynamic];
      }
      grants = ["GRANT SELECT, INSERT, UPDATE ON *.* TO `app<probe>`@`%`" + (model.static_grant_option ? " WITH GRANT OPTION" : "")];
      const response = { status: 200, body: { schema_version: "account-change-1.0", change_set_id: latestPlan.change_set_id, status: "applied", message: "Statements accepted.",
        before, after: readDetail(latestPlan.name, latestPlan.host), diff: { added: grants, removed: ["GRANT SELECT ON *.*"] },
        statements: [{ index: 0, statement: latestPlan.statements[0], status: "ok" }], warnings: [], audit_ids: ["audit-1"],
        ...(latestPlan.generates_password ? { generated_password: "shown-once-secret" } : {}) } };
      if (holdApply) {
        releaseApply = () => request.respond({ status: response.status, contentType: "application/json", body: JSON.stringify(response.body) });
        return null;
      }
      return response;
    },
    "/api/audit/declined": { status: 200, body: { status: "declined", audit_id: "declined-1" } },
  });
  const { page, state } = h;
  state.fallback = { status: 200, body: list };
  const count = endpoint => state.other.filter(r => r.path === `/api/${endpoint}`).length;
  const resultTexts = () => page.$$eval('[aria-label="Account change result"]', rows => rows.map(row => row.textContent));
  const lastResultText = async () => (await resultTexts()).at(-1) || "";
  const click = async text => {
    const handle = await page.evaluateHandle(text => [...document.querySelectorAll("button")].find(b => b.textContent.trim() === text && b.getClientRects().length), text);
    assert.ok(await handle.asElement(), `button ${text}`); await handle.asElement().click(); await handle.dispose();
  };
  const backToAccounts = async () => {
    // A DOM click on the visible Back button: a mouse click during the
    // inspector's 130 ms kit-panel-in animation failed on CI with "Node is
    // either not clickable" or landed beside the moving button.
    // The row click below races the close: the rows stay inside the hidden
    // .view-main until the close commits, and the close then returns focus to
    // the selected row, scrolling the table. Wait for the close before clicking.
    const shown = () => page.evaluate(() => [...document.querySelectorAll(".accounts-view .view-inspector.is-detail")]
      .some((e) => e.getClientRects().length > 0));
    for (let attempt = 0; attempt < 3 && await shown(); attempt++) {
      await page.evaluate(() => [...document.querySelectorAll(".accounts-view .view-inspector.is-detail .detail-back")]
        .find((b) => b.getClientRects().length > 0)?.click());
      await page.waitForFunction(() => ![...document.querySelectorAll(".accounts-view .view-inspector.is-detail")]
        .some((e) => e.getClientRects().length > 0), { timeout: 5000 }).catch(() => {});
    }
    assert.ok(!(await shown()), "the account detail closes after Back");
  };
  const inspect = async () => {
    // Wait for any in-flight list read so ViewStatus does not shift Back or
    // replace table rows while switching back to the list and opening a row.
    await h.idle(".accounts-view");
    await backToAccounts();
    // A locator re-queries on every attempt: a row replaced by a report
    // arriving between query and click (the stale handle page.click keeps)
    // is read again instead of failing as not clickable.
    await page.locator(".accounts-view tbody tr[data-row-key]").click();
    await page.waitForSelector(".account-matrix");
  };
  const tick = async privilege => {
    await page.$$eval(".account-matrix tbody tr", (rows, p) => rows.find(r => r.querySelector("th")?.textContent === p)?.querySelector("input")?.click(), privilege);
  };
  const review = async () => { await page.click(".account-inspector > .inspector-block .account-checkbox input"); await page.locator("button ::-p-text(Review changes)").click(); await page.waitForSelector(".account-review[open]"); };
  const dismiss = async () => { await page.keyboard.press("Escape"); await page.waitForFunction(() => !document.querySelector(".account-review")); };

  if (grantMode) {
    if (process.env.PERF_SHOTS) await fs.mkdir(process.env.PERF_SHOTS, {recursive:true});
    const field = (label) => `select[aria-label="${label}"]`;
    const settled = async () => page.evaluate(async () => { await Promise.all(document.getAnimations().map(a => a.finished.catch(()=>{}))); });
    const rowInput = async (name, index=0, toggle=true) => page.$$eval(".account-matrix tbody tr", (rows,{name,index,toggle})=>{
      const row=rows.find(r=>(r.querySelector(".account-privilege-name")?.textContent || r.querySelector("th")?.textContent)===name);
      const input=row?.querySelectorAll("input")[index]; if (!input) throw new Error(`Missing ${name} checkbox ${index}`);
      if(toggle) input.click(); return {checked:input.checked,disabled:input.getAttribute("aria-disabled")};
    },{name,index,toggle});
    const selectScope = async database => {
      const value=await page.$$eval(`${field("Grant scope")} option`,(options,db)=>options.find(o=>o.textContent===`${db}.*`)?.value,database);
      assert.ok(value); await page.select(field("Grant scope"),value);
    };
    await click("Toggle Accounts visibility"); await page.waitForSelector(".accounts-view tbody tr"); await inspect();
    assert.equal(
      (await page.$$eval(".account-inspector .account-note", els => els.map(e => e.textContent)))
        .some(t => /inherited grants and restrictions omitted|No privilege catalog/i.test(t)),
      false,
      "GrantMatrix hides fallback note when grant_scopes is present",
    );
    // Newly supported dynamic privilege offers its own option despite being unheld.
    await rowInput("FLUSH_TABLES"); await rowInput("FLUSH_TABLES",1);
    assert.match(await h.text(".account-pending"),/with grant option/); await click("Discard");
    actions.grant=unknown; await click("Fresh privileges");
    await page.select(field("Grant level"),"database"); await selectScope("shop");
    assert.equal((await rowInput("CREATE ROUTINE",0,false)).checked,false);
    assert.equal((await rowInput("GLOBAL_ONLY_TEST",0,false)).disabled,"true");
    await rowInput("CREATE ROUTINE"); assert.equal(count("accounts/apply"),0);
    await click("Roles"); await click("Grants");
    assert.equal(await page.$eval(field("Grant level"),e=>e.value),"database");
    assert.equal((await rowInput("CREATE ROUTINE",0,false)).checked,true);
    await settled(); await page.screenshot({path:path.join(h.shots,"grant-pending-desktop.png"),fullPage:true});
    await page.locator("button ::-p-text(Review changes)").click(); await page.waitForSelector(".account-review");
    assert.match(await h.text(".account-review"),/GRANT CREATE ROUTINE ON `shop`\.\* TO `app<probe>`@`%`/);
    await settled(); await page.screenshot({path:path.join(h.shots,"grant-review-desktop.png"),fullPage:true});
    await page.click(".account-review .danger-solid"); await page.waitForFunction(()=>!document.querySelector(".account-review"));
    await page.waitForSelector(".account-matrix"); await page.select(field("Grant level"),"database"); await selectScope("shop");
    assert.equal((await rowInput("CREATE ROUTINE",0,false)).checked,true); assert.equal(count("accounts/apply"),1);
    const change=state.other.find(r=>r.path==="/api/accounts/plan"&&r.body.database==="shop").body;
    assert.deepEqual(change.privileges,["CREATE ROUTINE"]); assert.equal(change.pattern,false);
    // Catalog and manually entered copies of a scope share one identity.
    const scopeCount=await page.$$eval(`${field("Grant scope")} option`,o=>o.length);
    await click("Add scope"); await page.select(field("Database"),"shop"); await click("Use scope");
    assert.equal(await page.$$eval(`${field("Grant scope")} option`,o=>o.length),scopeCount);
    await selectScope("literal_name"); await rowInput("CREATE ROUTINE");
    await page.locator("button ::-p-text(Review changes)").click(); await page.waitForSelector(".account-review");
    assert.equal(latestPlan.request.pattern,false); assert.equal(latestPlan.request.database,"literal_name");
    await dismiss(); await click("Discard");
    // Objects are lazy, replaceable and exact; manual names survive partial catalogs.
    await page.select(field("Grant level"),"table"); await click("Add scope");
    scopeDelay=150; await page.select(field("Database"),"shop");
    scopeDelay=0; await page.select(field("Database"),"inventory");
    await page.waitForFunction(()=>document.querySelector('select[aria-label="Table"]')?.textContent.includes("items"));
    await pause(180); assert.ok(!(await page.$eval(field("Table"),e=>e.textContent)).includes("orders"));
    await settled(); await page.screenshot({path:path.join(h.shots,"grant-object-picker.png"),fullPage:true});
    await click("Enter an exact name"); await page.type('.account-scope-form input',"archived_items"); await click("Use scope");
    await rowInput("SELECT"); await click("Roles"); await click("Grants");
    assert.match(await page.$eval(field("Grant scope"),e=>e.selectedOptions[0].textContent),/archived_items/);
    await click("Discard");
    await page.select(field("Grant level"),"routine"); await click("Add scope"); await page.select(field("Database"),"shop");
    await page.waitForFunction(()=>document.querySelector('select[aria-label="Routine"]')?.textContent.includes("recount"));
    await page.select(field("Routine kind"),"FUNCTION"); await page.select(field("Routine"),"total"); await click("Use scope");
    await rowInput("EXECUTE"); await page.locator("button ::-p-text(Review changes)").click(); await page.waitForSelector(".account-review");
    assert.equal(latestPlan.request.kind,"FUNCTION"); assert.equal(latestPlan.request.routine,"total"); await dismiss(); await click("Discard");
    // Column grants pick from the chosen table's columns, read from the server.
    await page.select(field("Grant level"),"column"); await click("Add scope"); await page.select(field("Database"),"shop");
    await page.waitForFunction(()=>document.querySelector('select[aria-label="Table"]')?.textContent.includes("orders"));
    await page.select(field("Table"),"orders");
    await page.waitForFunction(()=>document.querySelector('select[aria-label="Column"]')?.textContent.includes("status"));
    await page.select(field("Column"),"status"); await click("Use scope");
    await rowInput("SELECT"); await page.locator("button ::-p-text(Review changes)").click(); await page.waitForSelector(".account-review");
    assert.deepEqual(latestPlan.request.columns,["status"],"the picked column stages the same request as a typed one");
    await dismiss(); await click("Discard");
    // Columns that cannot be read fall back to an exact name, with the reason.
    columnFailure=true; await click("Add scope"); await page.select(field("Database"),"shop");
    await page.waitForFunction(()=>document.querySelector('select[aria-label="Table"]')?.textContent.includes("orders"));
    await page.select(field("Table"),"orders");
    await page.waitForSelector('.account-scope-form [role="alert"]');
    assert.match(await h.text('.account-scope-form'),/Enter the exact name/);
    await page.type('.account-scope-form input',"manual_col"); await click("Use scope"); columnFailure=false;
    assert.match(await page.$eval(field("Grant scope"),e=>e.selectedOptions[0].textContent),/manual_col/);
    // Proxy scopes offer the loaded accounts and hosts; free text stays.
    await page.select(field("Grant level"),"proxy"); await click("Add scope");
    const dataLists=await page.$$eval('.account-scope-form datalist',ds=>ds.map(d=>[...d.options].map(o=>o.value)));
    assert.deepEqual(dataLists,[["app<probe>","mysql.sys"],["%","localhost"]],"proxy picks come from the loaded accounts");
    const proxyInputs=await page.$$('.account-scope-form input[list]');
    assert.equal(proxyInputs.length,2,"proxied user and host keep free text");
    await proxyInputs[1].type("%"); await click("Use scope");
    assert.match(await page.$eval(field("Grant scope"),e=>e.selectedOptions[0].textContent),/\(anonymous\)@%/);
    await page.select(field("Grant level"),"routine");
    scopeFailure=true; await click("Add scope"); await page.select(field("Database"),"shop");
    await page.waitForSelector('.account-scope-form [role="alert"]');
    assert.match(await h.text('.account-scope-form'),/Enter the exact name/);
    await page.type('.account-scope-form input',"manual_routine"); await click("Use scope"); scopeFailure=false;
    await click("Add scope"); await click("Enter a database name");
    const objectsBeforeTyping=count("accounts/scope-objects");
    await page.type('.account-scope-form input',"manual_db");
    assert.equal(count("accounts/scope-objects"),objectsBeforeTyping);
    await click("Read objects"); await page.waitForFunction(()=>document.querySelector('select[aria-label="Routine"]')?.textContent.includes("recount"));
    assert.equal(count("accounts/scope-objects"),objectsBeforeTyping+1); await click("Cancel");
    // Roles receive the same unheld privilege controls and reviewed requests.
    await backToAccounts();
    await page.$$eval('.accounts-view tbody tr[data-row-key]',rows=>rows.find(r=>r.textContent.includes("reader@%"))?.click());
    await page.waitForFunction(()=>document.querySelector('.account-inspector')&&document.querySelector('.inspector-title')?.textContent.includes('reader'));
    await page.select(field("Grant level"),"database"); await selectScope("shop"); await rowInput("CREATE ROUTINE");
    await page.locator("button ::-p-text(Review changes)").click(); await page.waitForSelector(".account-review");
    assert.equal(latestPlan.role,true);
    await page.click(".account-review .danger-solid"); await page.waitForFunction(()=>!document.querySelector(".account-review"));
    await page.waitForSelector(".account-matrix"); await page.select(field("Grant level"),"database"); await selectScope("shop");
    assert.equal((await rowInput("CREATE ROUTINE",0,false)).checked,true); assert.equal(count("accounts/apply"),2);
    await click("Dismiss result"); await rowInput("SELECT");
    await settled(); await page.screenshot({path:path.join(h.shots,"grant-desktop.png"),fullPage:true});
    await h.narrow(); await page.setViewport({width:390,height:844}); await pause(250); await settled();
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth-document.documentElement.clientWidth),0);
    await page.screenshot({path:path.join(h.shots,"grant-phone.png"),fullPage:true});
    await page.locator("button ::-p-text(Review changes)").click(); await page.waitForSelector(".account-review"); await settled();
    await page.screenshot({path:path.join(h.shots,"grant-review-phone.png"),fullPage:true});
    await dismiss();
    assert.deepEqual(h.errors,[]);
    console.log("grant matrix: unchecked grant, exact review/apply, roles, dynamic option, literal scopes, deduplication, tab retention, stale objects, routines, manual fallback and 390px passed");
    await h.close(); h=null; process.exit(0);
  }

  // Accounts reads once when opened, never while retained off screen. An
  // unsuccessful first read stops until the explicit Try again action.
  assert.equal(state.seen.length, 0, "Accounts has not read off screen");
  state.queue.push({ status: 400, body: { error: "Cannot read account metadata in this session." } });
  await click("Toggle Accounts visibility");
  await page.waitForSelector(".accounts-view [role=alert]");
  assert.equal(state.seen.length, 1, "opening attempts one read");
  await page.waitForFunction(() => !document.querySelector(".accounts-view .capture-status"));
  assert.match(await h.text(".accounts-view [role=alert]"), /Cannot read account metadata/);
  await click("Try again");
  await page.waitForSelector(".accounts-view tbody tr");
  assert.equal(state.seen.length, 2, "Try again starts a fresh read");
  await click("Toggle Accounts visibility");
  await click("Toggle Accounts visibility");
  assert.equal(state.seen.length, 2, "reopening keeps the current report");

  // Exact global denials stay visible and focusable, unknown remains enabled.
  // Clicking or activating a denied button opens WhyDisabled with the reason
  // and advisory GRANT without calling the handler; Escape and Close return focus.
  assert.equal(await page.$eval('[data-privilege-action="kill"]', e => e.getAttribute("aria-disabled")), "true");
  assert.match(await page.$eval('[data-privilege-action="kill"]', e => e.title), /CONNECTION_ADMIN.*SUPER/);
  await page.focus('[data-privilege-action="kill"]');
  await page.keyboard.press("Enter");
  await page.waitForSelector(".why-disabled:popover-open", { visible: true });
  const killWhy = await page.$eval(".why-disabled:popover-open", e => ({
    text: e.textContent || "",
    grant: e.querySelector(".ops-pre code")?.textContent || "",
  }));
  assert.match(killWhy.text, /CONNECTION_ADMIN.*SUPER/);
  assert.match(killWhy.text, /Run it as an administrator, then Refresh\./);
  assert.equal(killWhy.grant, "GRANT CONNECTION_ADMIN ON *.* TO 'operator'@'localhost';");
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector(".why-disabled:popover-open"));
  assert.equal(await page.evaluate(() => document.activeElement?.getAttribute("data-privilege-action")), "kill",
    "Escape returns focus to the privilege-disabled button");
  await page.keyboard.press("Space");
  await page.waitForSelector(".why-disabled:popover-open", { visible: true });
  await page.click(".why-disabled:popover-open .why-disabled-close");
  await page.waitForFunction(() => !document.querySelector(".why-disabled:popover-open"));
  assert.equal(await page.evaluate(() => document.activeElement?.getAttribute("data-privilege-action")), "kill",
    "Close returns focus to the privilege-disabled button");
  // V1: refreshing to a different denial (and then toggling read-only) while
  // the message stays open updates its reason and advisory GRANT live.
  await page.click('[data-privilege-action="kill"]');
  await page.waitForSelector(".why-disabled:popover-open .ops-pre", { visible: true });
  const origKill = actions.kill;
  actions = { ...actions, kill: { ...denied, missing: [["SYSTEM_USER"]], need: "SYSTEM_USER", reason: "Needs SYSTEM_USER.", grant_sql: "GRANT SYSTEM_USER ON *.* TO 'operator'@'localhost';" } };
  await page.evaluate(() => [...document.querySelectorAll(".test-probes button")].find(b => b.textContent.trim() === "Fresh privileges")?.click());
  await page.waitForFunction(() => document.querySelector(".why-disabled:popover-open .ops-pre code")?.textContent === "GRANT SYSTEM_USER ON *.* TO 'operator'@'localhost';");
  assert.match(await page.$eval(".why-disabled:popover-open", e => e.textContent || ""), /Needs SYSTEM_USER\./,
    "V1: open host message updates reason live on privilege refresh");
  await page.evaluate(() => [...document.querySelectorAll(".test-probes button")].find(b => b.textContent.trim() === "Toggle read-only")?.click());
  await page.waitForFunction(() => /This connection is read-only\./.test(document.querySelector(".why-disabled:popover-open")?.textContent || "") && !document.querySelector(".why-disabled:popover-open .ops-pre"));
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector(".why-disabled:popover-open"));
  actions = { ...actions, kill: denied };
  await click("Toggle read-only");
  await page.waitForFunction(() => document.querySelector('[data-privilege-action="kill"]')?.getAttribute("aria-disabled") === "true");
  await click("Toggle read-only");
  await page.click('[data-privilege-action="kill"]');
  await page.waitForSelector(".why-disabled:popover-open", { visible: true });
  const readOnlyWhy = await page.$eval(".why-disabled:popover-open", e => ({
    text: e.textContent || "",
    grant: e.querySelector(".ops-pre")?.textContent || "",
  }));
  assert.match(readOnlyWhy.text, /This connection is read-only\./);
  assert.equal(readOnlyWhy.grant, "", "a read-only block shows no GRANT command");
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector(".why-disabled:popover-open"));
  await click("Toggle read-only");
  assert.equal(await page.evaluate(() => window.killCalls || 0), 0);
  await page.click('[data-privilege-action="explain"]');
  assert.equal(await page.evaluate(() => window.explainCalls), 1);
  assert.doesNotMatch(await h.text('[data-privilege-action="explain"]'), /Unverified/);
  await page.focus('[data-privilege-action="explain"]');
  assert.match(await page.$eval('[data-privilege-action="explain"]', e =>
    document.getElementById(e.getAttribute('aria-describedby')).textContent), /Unverified/);
  const probes = await page.evaluate(() => ({
    read: window.accountTest.privilegeResult({ state: "denied", missing: ["PROCESS"], reason: "Needs PROCESS", grey_out: false }),
    missing: window.accountTest.privilegeResult(),
    compact: window.accountTest.compactChanges([{ operation:"grant",level:"global",privileges:["INSERT"] },{ operation:"grant",level:"global",privileges:["UPDATE"] }]),
  }));
  assert.equal(probes.read.disabledReason, ""); assert.equal(probes.missing.state, "unknown"); assert.equal(probes.compact.length, 1);
  assert.deepEqual(probes.compact[0].privileges, ["INSERT", "UPDATE"]);

  await inspect();
  assert.ok(
    (await page.$$eval(".account-inspector .account-note", els => els.map(e => e.textContent)))
      .some(t => t.includes("No privilege catalog; inherited grants and restrictions omitted. Empty means no direct grant read.")),
    "fallback GrantMatrix without privilege_catalog shows no-catalog and omitted-grants note",
  );
  await assertObjectHistory(page, "account");
  assert.equal(count("audit/object"), 1, "one local lookup on inspector open");
  assert.equal(await h.text(".accounts-view .summary-text"), "Accounts read · 2 users · 1 role", "the read result precedes the pluralized counts");
  assert.equal(await page.$("probe"), null); // User names are rendered as text.
  assert.equal(count("accounts/apply"), 0);

  // A scrolled list never jumps when the detail opens or closes: focus moves
  // with preventScroll, so the table keeps its scroll offset, and focus lands
  // on the detail's Back button, then back on the selected row. The first row
  // stays half clipped at the top, the case a plain focus() would scroll to.
  await backToAccounts();
  await page.evaluate(() => {
    const style = document.createElement("style");
    style.id = "scroll-keep-css";
    style.textContent = ".accounts-view .data-table-wrap { max-height: 84px !important; }";
    document.head.append(style);
  });
  const scroller = ".accounts-view .data-table-wrap";
  await page.$eval(scroller, el => { el.scrollTop = 14; });
  const scrolled = await page.$eval(scroller, el => el.scrollTop);
  assert.ok(scrolled > 0, "the accounts list is scrolled");
  await page.$$eval(".accounts-view tbody tr[data-row-key]", rows => rows[0].click());
  await page.waitForSelector(".account-matrix");
  assert.equal(await page.evaluate(() => !!document.activeElement?.classList?.contains("detail-back")), true,
    "opening the detail focuses its Back button");
  await backToAccounts();
  assert.equal(await page.$eval(scroller, el => el.scrollTop), scrolled, "closing the detail keeps the list scroll");
  await page.waitForFunction(() => document.activeElement?.matches?.(".accounts-view tr[data-row-key]"), { timeout: 5000 });
  assert.equal(await page.evaluate(() => document.activeElement?.dataset?.rowKey),
    await page.$eval('.accounts-view tr[aria-current="true"]', row => row.dataset.rowKey),
    "closing the detail focuses the selected row");
  await page.evaluate(() => document.getElementById("scroll-keep-css")?.remove());
  // The flow below ticks a privilege in the open detail: restore it.
  await page.$$eval(".accounts-view tbody tr[data-row-key]", rows => rows[0].click());
  await page.waitForSelector(".account-matrix");
  const selectedKey = await page.$eval('.accounts-view tr[aria-current="true"]', row => row.dataset.rowKey);
  const chooseReader = async () => {
    await backToAccounts();
    await page.$$eval('.accounts-view tbody tr[data-row-key]', rows => rows.find(row => row.textContent.includes("reader@%"))?.click());
    await page.waitForSelector(".account-selection-review[open]");
  };
  await tick("INSERT");
  const detailReads = count("accounts/read"), plansBeforeChoice = count("accounts/plan");
  await chooseReader();
  assert.equal(await page.evaluate(() => document.activeElement.textContent.trim()), "Cancel");
  assert.deepEqual(await page.$$eval(".account-selection-review .sheet-actions button", buttons => buttons.map(b => b.textContent)), ["Cancel", "Discard", "Review changes"]);
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector(".account-selection-review"));
  assert.equal(await page.$eval('.accounts-view tr[aria-current="true"]', row => row.dataset.rowKey), selectedKey);
  assert.ok(await page.$(".account-pending"));
  assert.equal(count("accounts/read"), detailReads, "cancel never reads the other account");
  assert.equal(count("accounts/plan"), plansBeforeChoice, "selection alone never prepares a write");
  await chooseReader();
  await page.locator('.account-selection-review button ::-p-text(Cancel)').click();
  await page.waitForFunction(() => !document.querySelector(".account-selection-review"));
  assert.ok(await page.$(".account-pending"));
  await chooseReader();
  await page.locator('.account-selection-review button ::-p-text(Discard)').click();
  await page.waitForFunction(() => document.querySelector('.account-inspector') && document.querySelector('.inspector-title')?.textContent.includes('reader'));
  assert.equal(await page.$(".account-pending"), null);
  await inspect();
  await page.click(".account-inspector > .inspector-block .account-checkbox input");
  await chooseReader();
  await page.locator('.account-selection-review button ::-p-text(Review changes)').click();
  await page.waitForSelector(".account-review[open]");
  assert.equal(latestPlan.name, target.name, "review remains bound to the account with pending edits");
  assert.equal(await page.$eval('.accounts-view tr[aria-current="true"]', row => row.dataset.rowKey), selectedKey);
  assert.equal(count("accounts/apply"), 0, "Review changes only prepares statements");
  assert.equal(await page.evaluate(() => document.activeElement.textContent.trim()), "Cancel");
  assert.match(await h.text(".account-review"), /Production: confirm/);
  assert.match(await h.text('[aria-label="Before and after grants"]'), /Before.*After.*GRANT OPTION/s);
  assert.ok(await page.$('.account-review [aria-label="Before and after grants"] tbody tr'));
  // Revoking the static scope option never flips a dynamic privilege's option.
  assert.equal(await page.$$eval('.account-inspector .account-matrix tbody tr', rows => rows.find(r => r.textContent.includes("BACKUP_ADMIN")).querySelectorAll("input")[1].checked), true);
  await dismiss(); await page.waitForFunction(() => !document.querySelector("dialog[open]"));
  assert.equal(count("audit/declined"), 1); assert.equal(count("accounts/apply"), 0);

  // Protected targets need the server's exact name. Cancel and double-click
  // cannot dispatch writes; apply uses the plan's immutable fingerprint.
  await click("Discard"); nextTyped = `${target.name}@%`;
  await review(); assert.equal(await page.$eval(".account-review .danger-solid", b => b.disabled), true);
  await page.type(".account-typed input", "wrong"); assert.equal(await page.$eval(".account-review .danger-solid", b => b.disabled), true);
  await page.$eval(".account-typed input", e => { const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set; setter.call(e, ""); e.dispatchEvent(new Event("input", { bubbles: true })); });
  await page.type(".account-typed input", nextTyped);
  const readsBeforeApply = privilegeReads;
  await page.click(".account-review .danger-solid", { count: 2 });
  await page.waitForSelector('[aria-label="Account change result"]');
  await page.waitForFunction(() => !document.querySelector(".account-review"));
  assert.equal(count("accounts/apply"), 1); assert.ok(privilegeReads > readsBeforeApply);
  assert.match(await h.text('[aria-label="Account change result"]'), /Added:.*GRANT SELECT, INSERT, UPDATE/s);
  const resultsOnA = await resultTexts();
  assert.equal(resultsOnA.length, 1);
  nextTyped = "";

  // Switching identity leaves the old list grey. A reviewed write on A
  // cannot be sent through B even when B permits account changes.
  await page.waitForSelector(".account-matrix"); await review();
  const listsBeforeSwitch = state.seen.length;
  await page.evaluate(() => [...document.querySelectorAll(".test-probes button")].find(b => b.textContent === "Switch connection").click());
  await page.waitForFunction(() => document.querySelector(".account-review .danger-solid")?.disabled === true);
  assert.match(await h.text(".account-review"), /connection changed/); await dismiss();
  assert.equal(await page.$eval(".accounts-view", e => e.dataset.otherConnection), "true");
  assert.equal(state.seen.length, listsBeforeSwitch, "switching connections retains the grey report until Refresh");
  assert.equal(count("accounts/apply"), 1);
  assert.deepEqual(await resultTexts(), [], "A's result is hidden on B");
  await h.refresh(); await inspect();

  // Directly denied administration greys the action, without hiding it.
  actions = { ...actions, lock_account: { state: "denied", missing: ["CREATE USER"], reason: "Needs CREATE USER.", grey_out: true, grant_sql: "GRANT CREATE USER ON *.* TO 'operator'@'localhost';" } };
  await click("Refresh privileges");
  await page.waitForFunction(() => document.querySelector('.account-actions [data-privilege-action="lock_account"]')?.getAttribute("aria-disabled") === "true");
  await page.click('.account-actions [data-privilege-action="lock_account"]');
  await page.waitForSelector(".why-disabled:popover-open", { visible: true });
  assert.match(await page.$eval(".why-disabled:popover-open", e => e.textContent || ""), /CREATE USER/);
  assert.equal(await page.$eval(".why-disabled:popover-open .ops-pre code", e => e.textContent || ""), "GRANT CREATE USER ON *.* TO 'operator'@'localhost';");
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector(".why-disabled:popover-open"));
  assert.equal(await page.evaluate(() => document.activeElement?.getAttribute("data-privilege-action")), "lock_account",
    "Escape returns focus to the disabled Lock button");
  actions.lock_account = allowed; await click("Refresh privileges");

  // Account administration and grant controls remain keyboard reachable
  // on denial, and their descriptions name the missing privilege.
  actions.create_user = { ...denied, missing: ["CREATE USER"], need: "CREATE USER", grant_sql: "GRANT CREATE USER ON *.* TO 'operator'@'localhost';" };
  actions.create_role = { ...denied, missing: ["CREATE ROLE"], need: "CREATE ROLE", grant_sql: null };
  actions.grant = actions.revoke = { ...denied, missing: ["GRANT OPTION"], need: "GRANT OPTION", grant_sql: null };
  await click("Refresh privileges");
  await backToAccounts();
  await page.waitForFunction(() => document.querySelector('[data-privilege-action="create_user"]')?.getAttribute("aria-disabled") === "true");
  assert.match(await page.$eval('[data-privilege-action="create_user"]', e => document.getElementById(e.getAttribute("aria-describedby")).textContent), /CREATE USER/);
  await page.focus('[data-privilege-action="create_user"]'); await page.keyboard.press("Enter");
  await page.waitForSelector(".why-disabled:popover-open", { visible: true });
  assert.match(await page.$eval(".why-disabled:popover-open", e => e.textContent || ""), /CREATE USER/);
  assert.equal(await page.$eval(".why-disabled:popover-open .ops-pre code", e => e.textContent || ""), "GRANT CREATE USER ON *.* TO 'operator'@'localhost';");
  assert.equal(await page.$("dialog[open]"), null);
  // A denied action with null grant_sql opens the reason without a GRANT block.
  await page.click('[data-privilege-action="create_role"]');
  await page.waitForSelector(".why-disabled:popover-open", { visible: true });
  assert.match(await page.$eval(".why-disabled:popover-open", e => e.textContent || ""), /CREATE ROLE/);
  assert.equal(await page.$(".why-disabled:popover-open .ops-pre"), null, "null grant_sql renders no GRANT block");
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector(".why-disabled:popover-open"));
  actions.create_role = allowed;
  await page.focus('[data-privilege-action="create_user"]'); await page.keyboard.press("Enter");
  await page.waitForSelector(".why-disabled:popover-open", { visible: true });
  // Hiding the view closes an open privilege-disabled message.
  await click("Toggle Accounts visibility");
  await page.waitForFunction(() => !document.querySelector(".why-disabled:popover-open"));
  await click("Toggle Accounts visibility");
  // Becoming enabled closes an open privilege-disabled message; focus inside
  // the host (Copy) never drops to body and never moves onto the newly enabled button (V9, S-F1).
  await page.click('[data-privilege-action="create_user"]');
  await page.waitForSelector(".why-disabled:popover-open .ops-commands button", { visible: true });
  await page.focus(".why-disabled:popover-open .ops-commands button");
  actions.create_user = allowed;
  await page.evaluate(() => [...document.querySelectorAll("button")].find(b => b.textContent.trim() === "Refresh privileges").click());
  await page.waitForFunction(() => document.querySelector('[data-privilege-action="create_user"]')?.getAttribute("aria-disabled") === "false");
  await page.waitForFunction(() => !document.querySelector(".why-disabled:popover-open"));
  const createUserFocus = await page.evaluate(() => ({
    isBody: !document.activeElement || document.activeElement === document.body,
    visible: !!document.activeElement && document.activeElement.getClientRects().length > 0,
    isCreateUser: document.activeElement?.getAttribute("data-privilege-action") === "create_user",
  }));
  assert.equal(createUserFocus.isBody, false, "V9: host focus never drops to body when button enables");
  assert.equal(createUserFocus.visible, true, "V9: host focus lands on a visible fallback when button enables");
  assert.equal(createUserFocus.isCreateUser, false, "S-F1: host focus never moves onto newly enabled create_user");
  await inspect();
  // V8: opening and closing WhyDisabled on Accounts Add scope restores the
  // aria-expanded="false" attribute that React owns instead of removing it.
  await page.select('.account-inspector select[aria-label="Grant level"]', "database");
  const findAddScope = () => page.evaluate(() => {
    const btn = [...document.querySelectorAll(".account-inspector button")].find(b => b.textContent.trim() === "Add scope");
    return btn ? {
      ariaDisabled: btn.getAttribute("aria-disabled"),
      ariaExpanded: btn.getAttribute("aria-expanded"),
      ariaHaspopup: btn.getAttribute("aria-haspopup"),
    } : null;
  });
  await page.waitForFunction(() => [...document.querySelectorAll(".account-inspector button")].find(b => b.textContent.trim() === "Add scope")?.getAttribute("aria-disabled") === "true");
  assert.deepEqual(await findAddScope(), { ariaDisabled: "true", ariaExpanded: "false", ariaHaspopup: null },
    "V8: Add scope starts with React's aria-expanded=false");
  await page.evaluate(() => {
    const btn = [...document.querySelectorAll(".account-inspector button")].find(b => b.textContent.trim() === "Add scope");
    btn?.focus();
    btn?.click();
  });
  await page.waitForSelector(".why-disabled:popover-open", { visible: true });
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector(".why-disabled:popover-open"));
  assert.deepEqual(await findAddScope(), { ariaDisabled: "true", ariaExpanded: "false", ariaHaspopup: null },
    "V8: closing WhyDisabled restores React's aria-expanded=false on Add scope");
  await page.select('.account-inspector select[aria-label="Grant level"]', "global");
  const matrixInput = '.account-inspector .account-matrix input';
  assert.equal(await page.$eval(matrixInput, e => e.disabled), false);
  assert.equal(await page.$eval(matrixInput, e => e.getAttribute("aria-disabled")), "true");
  const checked = await page.$eval(matrixInput, e => e.checked);
  await page.focus(matrixInput); await page.keyboard.press("Space");
  assert.equal(await page.$eval(matrixInput, e => e.checked), checked);
  assert.equal(await page.$(".account-pending"), null);
  actions.grant = actions.revoke = allowed;
  await click("Refresh privileges");

  // Password input is uncontrolled and cleared as soon as the request
  // starts. A plan failure cannot leave it in a form or storage.
  planFailure = true; await page.click('.account-actions [data-privilege-action="set_password"]');
  await page.type('dialog input[type="password"]', "typed-only-secret"); await click("Review statements");
  await page.waitForFunction(() => document.querySelector("dialog [role=alert]")?.textContent.includes("account changed"));
  assert.equal(await page.$('dialog input[type="password"]'), null);
  assert.equal(await page.evaluate(() => JSON.stringify({ ...localStorage, ...sessionStorage }).includes("typed-only-secret")), false);
  await page.keyboard.press("Escape"); planFailure = false;

  // A generated result is separate from the persistent change report.
  await page.click('.account-actions [data-privilege-action="set_password"]');
  await page.click("dialog .checkbox input"); await click("Review statements");
  await page.waitForSelector(".account-review"); await page.click(".account-review .danger-solid");
  await page.waitForSelector('[aria-label="Generated password"]', { visible: true });
  await page.waitForFunction(() => !document.querySelector(".account-review"));
  assert.match(await h.text('[aria-label="Generated password"]'), /shown-once-secret/);
  await click("Dismiss password"); assert.ok(!(await page.content()).includes("shown-once-secret"));

  // A slow password Apply on B may finish after Close and switching back to A.
  // A still owns its earlier undismissed result; B's reply and secret must
  // stay hidden until B is selected again, alongside B's earlier result.
  const resultsOnB = await resultTexts();
  assert.equal(resultsOnB.length, 1);
  holdApply = true;
  const beforeLate = applyCount, beforeDecline = count("audit/declined");
  await page.click('.account-actions [data-privilege-action="set_password"]');
  await page.click("dialog .checkbox input"); await click("Review statements");
  await page.waitForSelector(".account-review"); await page.click(".account-review .danger-solid");
  await page.waitForFunction(() => [...document.querySelectorAll('.account-review button')].some(b => b.textContent.trim() === "Close"), { timeout: 15000 });
  assert.ok(releaseApply, "Apply reached the server before Close");
  await click("Close"); await click("Switch connection");
  await releaseApply(); holdApply = false; releaseApply = null;
  await page.waitForFunction(() => !document.querySelector('.accounts-view')?.textContent.includes("Applying account changes"));
  assert.equal(await page.$('[aria-label="Generated password"]'), null, "B's password is hidden on A");
  assert.deepEqual(await resultTexts(), resultsOnA, "A keeps only its own outcome; B's outcomes are hidden");
  await click("Switch connection");
  await page.waitForSelector('[aria-label="Generated password"]', { visible: true });
  assert.match(await h.text('[aria-label="Generated password"]'), /shown-once-secret/);
  const returnedToB = await resultTexts();
  assert.equal(returnedToB.length, resultsOnB.length + 1, "B keeps both its earlier and late outcomes");
  assert.deepEqual(returnedToB.slice(0, -1), resultsOnB);
  assert.match(await lastResultText(), /1 group applied/);
  assert.equal(applyCount, beforeLate + 1, "switching never resends Apply");
  assert.equal(count("audit/declined"), beforeDecline, "Close never declines a sent write");
  await click("Toggle Accounts visibility"); await click("Toggle Accounts visibility");
  assert.match(await h.text('[aria-label="Generated password"]'), /shown-once-secret/);
  assert.equal(await page.evaluate(() => JSON.stringify({ ...localStorage, ...sessionStorage }).includes("shown-once-secret")), false);
  await click("Dismiss password");
  await inspect();

  // Typed passwords must cross plan and apply separately: the adapter keeps
  // only a non-secret request. Both fields clear immediately after sending.
  await page.click('.account-actions [data-privilege-action="set_password"]');
  await page.type('dialog input[type="password"]', "typed-apply-secret"); await click("Review statements");
  await page.waitForSelector(".account-review");
  assert.equal(await page.$eval(".account-review .danger-solid", e => e.disabled), true);
  await page.type('.account-review input[type="password"]', "typed-apply-secret");
  await page.click(".account-review .danger-solid"); await page.waitForFunction(() => !document.querySelector(".account-review"));
  assert.ok(!await page.$('[aria-label="Generated password"]'));
  assert.ok(!(await page.content()).includes("typed-apply-secret"));

  // Role defaults and grants are staged without issuing a write.
  await click("Roles");
  const beforeRoles = count("accounts/apply");
  await page.$$eval(".account-role-row label", labels => labels.find(l => l.querySelector(":scope > span")?.textContent === "Default").querySelector("input").click());
  assert.equal(count("accounts/apply"), beforeRoles);
  assert.match(await h.text(".account-pending"), /Set default roles/); await click("Discard");

  // Unknown outcome destroys the sent plan and never offers a retry.
  await click("Grants"); applyFailure = true; await review(); await page.click(".account-review .danger-solid");
  await page.waitForFunction(() => document.querySelector('.accounts-view [role="alert"]')?.textContent.includes("may have run"));
  // The alert can render a frame before the review sheet unmounts.
  await page.waitForFunction(() => !document.querySelector(".account-review"), { timeout: 5000 }); applyFailure = false;
  await h.refresh(); await inspect();

  // Mixed groups share a review, one typed guard, and one decline per plan.
  await tick("INSERT"); await page.click(".account-inspector > .inspector-block .account-checkbox input");
  nextTyped = `${target.name}@%`;
  const beforeDeclines = count("audit/declined");
  await page.locator("button ::-p-text(Review changes)").click(); await page.waitForSelector(".account-review");
  assert.equal(await page.$$eval(".account-review .account-review-group", rows => rows.length), 2);
  assert.equal(await page.$$eval(".account-typed input", rows => rows.length), 1);
  await dismiss(); await page.waitForFunction(() => !document.querySelector(".account-review"));
  for (let i = 0; i < 50 && count("audit/declined") < beforeDeclines + 2; i++) await pause(20);
  assert.equal(count("audit/declined"), beforeDeclines + 2);
  const beforeBatch = count("accounts/apply"), beforePlans = count("accounts/plan");
  await page.locator("button ::-p-text(Review changes)").click(); await page.waitForSelector(".account-review");
  await page.type(".account-typed input", nextTyped);
  await page.click(".account-review .danger-solid"); await page.waitForFunction(() => !document.querySelector(".account-review"));
  assert.equal(count("accounts/apply"), beforeBatch + 2);
  assert.equal(count("accounts/plan"), beforePlans + 4);
  assert.match(await lastResultText(), /2 groups applied, 0 failed, 0 not sent/);
  assert.equal(await page.$(".account-pending"), null);
  assert.equal(state.other.filter(r => r.path === "/api/accounts/plan").some(r => r.body?.operation === "changes"), false);
  nextTyped = "";

  async function stageThreeGroups() {
    await page.select('select[aria-label="Grant level"]', "global");
    await tick("INSERT"); await page.click(".account-inspector > .inspector-block .account-checkbox input");
    await page.select('select[aria-label="Grant level"]', "table");
    await tick("SELECT");
  }
  // A planning error stays beside its group. Remove only that group, then
  // the remaining reviewed statements can be applied or cancelled together.
  await stageThreeGroups(); planFailureAt = planCount + 2;
  const beforePlanError = count("accounts/apply");
  await page.locator("button ::-p-text(Review changes)").click(); await page.waitForSelector(".account-review");
  assert.equal(await page.$$eval(".account-review .account-review-group", rows => rows.length), 3);
  assert.match(await h.text('[aria-label="Change group 2"]'), /account changed/);
  assert.equal(await page.$eval(".account-review .danger-solid", e => e.disabled), true);
  await click("Remove group 2");
  assert.equal(await page.$$eval(".account-review .account-review-group", rows => rows.length), 2);
  assert.equal(await page.$eval(".account-review .danger-solid", e => e.disabled), false);
  await dismiss(); planFailureAt = -1;
  assert.equal(count("accounts/apply"), beforePlanError); await click("Discard");

  // The second refusal preserves the first result and never sends the third.
  await stageThreeGroups(); applyRefusalAt = applyCount + 2;
  const beforePartial = count("accounts/apply");
  await page.locator("button ::-p-text(Review changes)").click(); await page.waitForSelector(".account-review");
  await page.click(".account-review .danger-solid"); await page.waitForFunction(() => !document.querySelector(".account-review"));
  assert.equal(count("accounts/apply"), beforePartial + 2);
  assert.deepEqual(await page.$$eval('[aria-label="Account change result"]', results => [...results.at(-1).querySelectorAll("[data-group-status]")].map(r => r.dataset.groupStatus)), ["applied", "failed", "not_sent"]);
  assert.match(await lastResultText(), /1 group applied, 1 failed, 1 not sent/);
  assert.equal(await page.$(".account-pending"), null); applyRefusalAt = -1;

  // Multiple refresh clicks join one request. Focus within 60s does not
  // reread; reconnect and an account change always refresh.
  privilegeDelay = 200; const n = privilegeReads;
  await page.evaluate(() => { const b = [...document.querySelectorAll("button")].find(b => b.textContent === "Refresh privileges"); b.click(); b.click(); b.click(); });
  await pause(250); assert.equal(privilegeReads, n + 1); privilegeDelay = 0;
  await page.evaluate(() => window.dispatchEvent(new Event("focus"))); await pause(50); assert.equal(privilegeReads, n + 1);
  await click("Reconnect"); await pause(100); assert.equal(privilegeReads, n + 2);
  await click("Account changed"); await pause(100); assert.equal(privilegeReads, n + 3);

  // Explicit fresh=true replaces an active pre-change read, rather than
  // joining it. Its late denial cannot overwrite the fresh allowed answer.
  privilegeDelay = 200; actions.lock_account = denied;
  await click("Refresh privileges"); await pause(30);
  privilegeDelay = 0; actions.lock_account = allowed;
  await click("Fresh privileges"); await pause(250);
  assert.equal(await page.$eval('[data-privilege-action="lock_account"]', e => e.getAttribute("aria-disabled")), "false");

  // A late plan after a switch is declined, never opened on the new server.
  await page.select('select[aria-label="Grant level"]', "global");
  planDelay = 200; await tick("INSERT"); await page.locator("button ::-p-text(Review changes)").click();
  await pause(30); await click("Switch connection"); await pause(250);
  assert.equal(await page.$(".account-review"), null); planDelay = 0;
  await h.refresh(); await inspect();

  await click("Toggle read-only"); await h.refresh(); await inspect();
  assert.equal(await page.$eval('[data-privilege-action="create_user"]', e => e.getAttribute("aria-disabled")), "true");
  assert.equal(await page.$eval(".account-matrix input", e => e.getAttribute("aria-disabled")), "true");
  await page.select('.account-inspector select[aria-label="Grant level"]', "database");
  const readOnlyNotes = await page.$$eval(".view-inspector .account-note", els => els.map(e => e.textContent.trim()).filter(t => t.includes("read-only")));
  assert.equal(readOnlyNotes.length, 1, "read-only note appears once in the inspector");
  await page.select('.account-inspector select[aria-label="Grant level"]', "global");
  await click("Toggle read-only"); await h.refresh(); await inspect();
  // Unverified privileges note appears at most once across actions and inspector tabs.
  const prevLock = actions.lock_account, prevGrant = actions.grant;
  actions.lock_account = unknown; actions.grant = unknown;
  await click("Fresh privileges");
  await page.waitForFunction(() => [...document.querySelectorAll(".view-inspector .account-note")].some(e => e.textContent.includes("Privileges unverified")));
  assert.equal(await page.$$eval(".view-inspector .account-note", els => els.filter(e => e.textContent.includes("Privileges unverified")).length), 1);
  actions.lock_account = allowed;
  await click("Fresh privileges");
  await page.waitForFunction(() => [...document.querySelectorAll(".account-inspector .account-note")].some(e => e.textContent.includes("Privileges unverified")));
  assert.equal(await page.$$eval(".view-inspector .account-note", els => els.filter(e => e.textContent.includes("Privileges unverified")).length), 1);
  actions.lock_account = prevLock; actions.grant = prevGrant;
  await click("Fresh privileges");

  // MariaDB uses the same random-password control and once-only result.
  engine = "mariadb"; list.engine = engine; list.version = "11.4.13-MariaDB";
  nextWarnings = ["A password validation plugin is active (simple_password_check).", "This protects the binary log only. The general and slow logs can contain the typed password."];
  await h.refresh(); await inspect();
  await page.click('.account-actions [data-privilege-action="set_password"]');
  assert.match(await h.text("dialog[open]"), /binary log only/);
  await page.click("dialog .checkbox input"); await click("Review statements");
  await page.waitForSelector(".account-review"); assert.match(await h.text(".account-review"), /simple_password_check/);
  await page.click(".account-review .danger-solid"); await page.waitForSelector('[aria-label="Generated password"]');
  await page.waitForFunction(() => !document.querySelector(".account-review"));
  await click("Dismiss password");

  // MySQL 5.7 has no roles: New role is not offered, the summary names the
  // reason and the Roles tab says it instead of listing role checkboxes.
  engine = "mysql"; list.engine = engine; list.version = "5.7.44-log";
  const noRoles = "This MySQL version has no roles; MySQL added them in 8.0.";
  Object.assign(list, { roles_supported: false, roles_note: noRoles, warnings: [noRoles] });
  const actions80 = actions;
  actions = { ...actions, ...Object.fromEntries(["create_role", "drop_role", "grant_role", "revoke_role", "default_roles"].map(k => [k,
    { state: "denied", allowed: false, available: false, missing: [], need: "unknown", note: noRoles, grey_out: false,
      reason: "Not available on this engine or version. " + noRoles }])) };
  nextWarnings = [];
  await click("Fresh privileges"); await h.refresh(); await inspect();
  assert.equal(await page.$('[data-privilege-action="create_role"]'), null);
  assert.ok(await page.$('[data-privilege-action="create_user"]'));
  await click("Roles");
  assert.ok((await page.$$eval('.account-inspector [role="note"]', notes => notes.map(n => n.textContent))).includes(noRoles));
  assert.equal(await page.$(".account-role-row"), null);
  await click("Grants");
  actions = actions80; delete list.roles_supported; delete list.roles_note;
  Object.assign(list, { version: "8.4.0", warnings: [] });
  await click("Fresh privileges"); await h.refresh(); await inspect();

  // Account names use measured, capped widths. Layout changes persist under
  // the stable table id even when the unreadable report swaps its columns.
  await backToAccounts();
  const accountWidth = await page.$eval('.accounts-view th[data-col="account"]', th => th.getBoundingClientRect().width);
  assert.ok(accountWidth <= 360, "Account is content-sized instead of consuming spare table width");
  await page.focus('.accounts-view [role="separator"][aria-label="Width of Account"]');
  await page.keyboard.press("ArrowRight");
  await page.waitForFunction(() => window.accountColumns["accounts.list"]?.widths?.account > 0);
  const savedWidth = await page.evaluate(() => window.accountColumns["accounts.list"].widths.account);
  const unreadableReason = "Only the connected account is listed: listing users and roles needs SELECT on the mysql database.";
  state.queue.push({ status: 200, body: { ...list, complete: false, warnings: [unreadableReason],
    accounts: [{ name: "limited", host: "%", connected: true }], role_grants: [], default_roles: [] } });
  await h.refresh();
  await page.waitForFunction(() => document.querySelector('.accounts-view .summary-line')?.textContent.includes("Not judged"));
  assert.equal(await h.text(".accounts-view .summary-text"), unreadableReason);
  assert.deepEqual(await page.$$eval('.accounts-view thead th[data-col]', ths => ths.map(th => th.dataset.col)), ["account", "details"]);
  assert.equal(await h.text('.accounts-view td[data-col="details"]'), "Not readable");
  assert.doesNotMatch(await h.text('.accounts-view tbody'), /Unknown|Not checked/);
  await h.refresh();
  await page.waitForSelector('.accounts-view th[data-col="plugin"]');
  assert.equal(await page.evaluate(() => window.accountColumns["accounts.list"].widths.account), savedWidth);

  // Row context menu (right click and Shift+F10): item order, header facts,
  // unloaded row gates and Copy account, system account read-only gate,
  // Drop user parity with the inspector, and pending grant edit gate.
  const ctx = ".context-menu[role=menu]";
  const rowOf = (name, host) => `.accounts-view tbody tr[data-row-key=${JSON.stringify(JSON.stringify([name, host]))}]`;
  const userRow = rowOf(target.name, target.host);
  const roleRow = rowOf("reader", "%");
  const systemRow = rowOf("mysql.sys", "localhost");
  const ctxItems = () => page.$$eval(`${ctx} [role=menuitem]`, els => els.map(e => ({
    label: e.querySelector(".context-menu-text > span, :scope > span:not(.context-menu-icon):not(.context-menu-text)")?.textContent.trim(),
    off: e.getAttribute("aria-disabled") === "true" || e.disabled,
    danger: e.classList.contains("is-danger"),
    hint: e.querySelector(".context-menu-hint")?.textContent || "",
  })));
  const ctxHeader = () => page.$$eval(`${ctx} .context-menu-header > span`, els => els.map(e => e.textContent.trim()));
  const ctxItem = label => page.evaluateHandle((m, l) => [...document.querySelectorAll(`${m} [role=menuitem]`)]
    .find(e => (e.querySelector(".context-menu-text > span, :scope > span:not(.context-menu-icon):not(.context-menu-text)")?.textContent || "").trim() === l), ctx, label);
  const focusRow = async selector => {
    for (let attempt = 0; attempt < 20; attempt++) {
      await page.focus(selector);
      await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
      if (await page.$eval(selector, e => document.activeElement === e)) break;
    }
    assert.equal(await page.$eval(selector, e => document.activeElement === e), true, `row ${selector} holds focus`);
  };
  await page.evaluate(() => {
    window.__accountCopies = [];
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText: async text => { window.__accountCopies.push(text); } },
    });
  });

  // 1. Right click a loaded user row: items in order and header facts.
  await inspect();
  await backToAccounts();
  await page.click(`${userRow} td[data-col=account]`, { button: "right" });
  await page.waitForSelector(ctx);
  assert.deepEqual(await ctxHeader(), [`Account ${target.name}@${target.host}`, "Type User"],
    "loaded user menu header shows account and type");
  assert.equal(await page.$eval(`${ctx} .context-menu-header bdi`, e => e.textContent.trim()), `${target.name}@${target.host}`,
    "account name in context menu header is isolated in bdi");
  const loadedItems = await ctxItems();
  assert.deepEqual(loadedItems.map(i => i.label),
    ["Lock", "Expire password", "Set password…", "Rename…", "Drop user…", "Copy account", "Copy grants", "Copy cell"],
    "loaded user row menu lists actions and copy items in order");
  assert.ok(loadedItems.every(i => !i.off && !i.hint), "loaded user menu items are enabled without block hints");
  assert.equal(loadedItems.find(i => i.label === "Drop user…")?.danger, true, "Drop user… is marked destructive");
  await page.keyboard.press("Escape");
  await page.waitForFunction(m => !document.querySelector(m), {}, ctx);

  // 2. Shift+F10 on a focused row opens the same menu; Escape returns focus.
  await focusRow(userRow);
  await page.keyboard.down("Shift"); await page.keyboard.press("F10"); await page.keyboard.up("Shift");
  await page.waitForSelector(ctx);
  assert.deepEqual(await ctxHeader(), [`Account ${target.name}@${target.host}`, "Type User"],
    "Shift+F10 shows the same menu header");
  assert.deepEqual(await ctxItems(), loadedItems, "Shift+F10 opens the same items as right click");
  await page.keyboard.press("Escape");
  await page.waitForFunction(m => !document.querySelector(m), {}, ctx);
  await page.waitForFunction(s => document.activeElement?.matches(s), {}, userRow);
  assert.equal(await page.$eval(userRow, e => document.activeElement === e), true,
    "Escape closes the row menu and returns focus to the row");

  // 3. Unloaded rows disable action items with "Select the account to load its details."
  // and Copy account still copies the account label. Opening a row menu must not
  // change the selection or trigger a read.
  const selectedBeforeRoleMenu = await page.$eval('.accounts-view tr[aria-current="true"]', row => row.dataset.rowKey);
  const readsBeforeRoleMenu = count("accounts/read");
  holdRead = true; releaseRead = null;
  try {
    await page.click(`${roleRow} td[data-col=account]`, { button: "right" });
    await page.waitForSelector(ctx);
    assert.equal(await page.$eval('.accounts-view tr[aria-current="true"]', row => row.dataset.rowKey), selectedBeforeRoleMenu,
      "right clicking an unloaded row does not change selection");
    assert.equal(count("accounts/read"), readsBeforeRoleMenu,
      "right clicking an unloaded row does not start a detail read");
    assert.equal(releaseRead, null, "no detail read is pending from opening a row menu");
    assert.deepEqual(await ctxHeader(), ["Account reader@%", "Type Role"],
      "unloaded role menu header shows account and Role type");
    const unloadedRoleItems = await ctxItems();
    assert.deepEqual(unloadedRoleItems.find(i => i.label === "Drop role…"),
      { label: "Drop role…", off: true, danger: true, hint: "Select the account to load its details." },
      "unloaded role disables Drop role… with load-details hint");
    assert.deepEqual(unloadedRoleItems.find(i => i.label === "Copy grants"),
      { label: "Copy grants", off: true, danger: false, hint: "Read this account's details first." },
      "unloaded row disables Copy grants until details are read");
    assert.equal(unloadedRoleItems.find(i => i.label === "Copy account")?.off, false,
      "unloaded row keeps Copy account enabled");
    const copyRoleHandle = await ctxItem("Copy account");
    await copyRoleHandle.asElement().click();
    await copyRoleHandle.dispose();
    await page.waitForFunction(m => !document.querySelector(m), {}, ctx);
    await page.waitForFunction(() => window.__accountCopies.length === 1);
    assert.equal(await page.evaluate(() => window.__accountCopies[0]), "reader@%",
      "Copy account on an unloaded role copies its label");
  } finally {
    holdRead = false;
    releaseRead?.();
    releaseRead = null;
  }
  await h.idle(".accounts-view");
  // Load reader@% explicitly so app<probe>@% is unloaded: check all five user actions.
  await page.locator(roleRow).click();
  await page.waitForFunction(() => document.querySelector(".account-matrix") &&
    document.querySelector(".inspector-title")?.textContent.includes("reader"));
  await backToAccounts();
  await focusRow(userRow);
  await page.keyboard.down("Shift"); await page.keyboard.press("F10"); await page.keyboard.up("Shift");
  await page.waitForSelector(ctx);
  const unloadedUserItems = await ctxItems();
  const userActionLabels = ["Lock", "Expire password", "Set password…", "Rename…", "Drop user…"];
  assert.deepEqual(unloadedUserItems.filter(i => userActionLabels.includes(i.label)).map(i => [i.label, i.off, i.hint]),
    userActionLabels.map(label => [label, true, "Select the account to load its details."]),
    "unloaded user disables every account action with the load-details hint");
  assert.equal(unloadedUserItems.find(i => i.label === "Copy grants")?.off, true,
    "unloaded user disables Copy grants");
  const copyUserHandle = await ctxItem("Copy account");
  await copyUserHandle.asElement().click();
  await copyUserHandle.dispose();
  await page.waitForFunction(m => !document.querySelector(m), {}, ctx);
  await page.waitForFunction(() => window.__accountCopies.length === 2);
  assert.equal(await page.evaluate(() => window.__accountCopies[1]), `${target.name}@${target.host}`,
    "Copy account on an unloaded user copies its label");

  // 4. A loaded system account disables every action with "System accounts are read-only."
  await page.locator(systemRow).click();
  await page.waitForFunction(() => document.querySelector(".account-matrix") &&
    document.querySelector(".inspector-title")?.textContent.includes("mysql.sys@localhost"));
  await backToAccounts();
  await page.click(`${systemRow} td[data-col=account]`, { button: "right" });
  await page.waitForSelector(ctx);
  assert.deepEqual(await ctxHeader(), ["Account mysql.sys@localhost", "Type User"],
    "system account menu header shows mysql.sys@localhost and User type");
  const sysItems = await ctxItems();
  const sysActionLabels = ["Unlock", "Expire password", "Set password…", "Rename…", "Drop user…"];
  assert.deepEqual(sysItems.filter(i => sysActionLabels.includes(i.label)).map(i => [i.label, i.off, i.hint]),
    sysActionLabels.map(label => [label, true, "System accounts are read-only."]),
    "system account disables every action with System accounts are read-only.");
  assert.equal(sysItems.find(i => i.label === "Copy account")?.off, false, "system account allows Copy account");
  assert.equal(sysItems.find(i => i.label === "Copy grants")?.off, false, "loaded system account allows Copy grants");
  const plansBeforeSys = count("accounts/plan");
  const sysDropHandle = await ctxItem("Drop user…");
  await sysDropHandle.asElement().click();
  await sysDropHandle.dispose();
  await pause(80);
  assert.ok(await page.$(ctx), "clicking a disabled system action leaves the menu open");
  assert.equal(count("accounts/plan"), plansBeforeSys, "disabled system action never plans a change");
  await page.keyboard.press("Escape");
  await page.waitForFunction(m => !document.querySelector(m), {}, ctx);

  // 5. Drop user… on the loaded account opens the same review sheet as the
  // inspector's Drop button; cancelling sends nothing.
  const readDropReview = () => page.$eval(".account-review[open]", d => ({
    title: document.getElementById(d.getAttribute("aria-labelledby") || "")?.textContent?.trim() || "",
    statement: d.querySelector('pre[aria-label="Statements to apply"] code')?.textContent?.trim() || "",
  }));
  await inspect();
  await page.click('.account-actions [data-privilege-action="drop_user"]');
  await page.waitForSelector(".account-review[open]");
  const inspectorDrop = await readDropReview();
  await dismiss();
  await backToAccounts();
  const applyBeforeDrop = count("accounts/apply");
  const declinesBeforeDrop = count("audit/declined");
  await page.click(`${userRow} td[data-col=account]`, { button: "right" });
  await page.waitForSelector(ctx);
  const menuDropHandle = await ctxItem("Drop user…");
  await menuDropHandle.asElement().click();
  await menuDropHandle.dispose();
  await page.waitForSelector(".account-review[open]");
  const menuDrop = await readDropReview();
  assert.deepEqual(menuDrop, inspectorDrop,
    "row menu Drop user… opens the same review title and statement as the inspector Drop button");
  assert.equal(menuDrop.title, `Drop account ${target.name}@${target.host}?`);
  assert.equal(menuDrop.statement, `DROP USER \`${target.name}\`@\`${target.host}\``);
  await page.locator('.account-review[open] button ::-p-text(Cancel)').click();
  await page.waitForFunction(() => !document.querySelector(".account-review"));
  for (let i = 0; i < 50 && count("audit/declined") <= declinesBeforeDrop; i++) await pause(20);
  assert.ok(count("audit/declined") > declinesBeforeDrop, "cancelling Drop user… records a declined audit entry");
  assert.equal(count("accounts/apply"), applyBeforeDrop, "cancelling Drop user… sends no apply request");

  // 6. With a pending grant edit staged, actions are disabled with
  // "Review or discard pending changes first." Right-clicking another account
  // opens its menu without changing selection or opening the pending-changes modal.
  await inspect();
  await tick("INSERT");
  await page.waitForSelector(".account-pending");
  await backToAccounts();
  const userSelectedKey = await page.$eval('.accounts-view tr[aria-current="true"]', row => row.dataset.rowKey);
  const copiesBeforePendingMenu = await page.evaluate(() => window.__accountCopies.length);
  await page.click(`${roleRow} td[data-col=account]`, { button: "right" });
  await page.waitForSelector(ctx);
  assert.equal(await page.$(".account-selection-review"), null,
    "right clicking another account with pending changes opens no modal");
  assert.equal(await page.$eval('.accounts-view tr[aria-current="true"]', row => row.dataset.rowKey), userSelectedKey,
    "right clicking another account with pending changes preserves selection");
  assert.deepEqual(await ctxHeader(), ["Account reader@%", "Type Role"],
    "right clicking another account opens that row's menu header");
  const pendingOtherItems = await ctxItems();
  assert.deepEqual(pendingOtherItems.find(i => i.label === "Drop role…"),
    { label: "Drop role…", off: true, danger: true, hint: "Review or discard pending changes first." },
    "unloaded row with pending changes shows the pending-changes blocking reason first");
  const copyPendingOther = await ctxItem("Copy account");
  await copyPendingOther.asElement().click();
  await copyPendingOther.dispose();
  await page.waitForFunction(m => !document.querySelector(m), {}, ctx);
  await page.waitForFunction(n => window.__accountCopies.length === n, {}, copiesBeforePendingMenu + 1);
  assert.equal(await page.evaluate(() => window.__accountCopies.at(-1)), "reader@%");
  assert.equal(await page.$(".account-selection-review"), null,
    "closing the menu after Copy account opens no modal");
  // Left-clicking another account still prompts to review or discard pending changes.
  await page.locator(roleRow).click();
  await page.waitForSelector(".account-selection-review[open]");
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector(".account-selection-review"));
  await page.waitForSelector(".account-pending");
  await backToAccounts();
  await page.click(`${userRow} td[data-col=account]`, { button: "right" });
  await page.waitForSelector(ctx);
  const pendingItems = await ctxItems();
  assert.deepEqual(pendingItems.filter(i => userActionLabels.includes(i.label)).map(i => [i.label, i.off, i.hint]),
    userActionLabels.map(label => [label, true, "Review or discard pending changes first."]),
    "pending grant edit disables every row menu action with the pending-changes hint");
  assert.equal(pendingItems.find(i => i.label === "Copy account")?.off, false,
    "pending grant edit keeps Copy account enabled");
  assert.equal(pendingItems.find(i => i.label === "Copy grants")?.off, false,
    "pending grant edit keeps Copy grants enabled");
  await page.keyboard.press("Escape");
  await page.waitForFunction(m => !document.querySelector(m), {}, ctx);
  await inspect();
  await page.waitForSelector(".account-pending");
  await click("Discard");
  await page.waitForFunction(() => !document.querySelector(".account-pending"));
  await backToAccounts();

  // Keyboard selection (Arrow, Enter) right after a right click on the header
  // or an empty area of the table still selects without a stale suppression timer.
  const orderedRows = await page.$$eval('.accounts-view tbody tr[data-row-key]', rows =>
    rows.map(r => ({ key: r.dataset.rowKey, name: r.querySelector('td[data-col="account"]')?.textContent?.trim() || "" })));
  assert.ok(orderedRows.length >= 2, "at least two accounts for keyboard selection check");
  const firstRowSel = `.accounts-view tbody tr[data-row-key=${JSON.stringify(orderedRows[0].key)}]`;
  const secondRowSel = `.accounts-view tbody tr[data-row-key=${JSON.stringify(orderedRows[1].key)}]`;
  await page.locator(firstRowSel).click();
  await page.waitForFunction((k) => document.querySelector('.accounts-view tr[aria-current="true"]')?.dataset.rowKey === k, {}, orderedRows[0].key);
  await backToAccounts();
  await focusRow(firstRowSel);
  await page.$eval('.accounts-view thead th[data-col="risk"]', el => {
    el.dispatchEvent(new MouseEvent("contextmenu", { bubbles: true, cancelable: true, button: 2 }));
    document.activeElement?.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true, cancelable: true }));
  });
  await page.waitForFunction((k) => document.querySelector('.accounts-view tr[aria-current="true"]')?.dataset.rowKey === k, {}, orderedRows[1].key);
  await page.keyboard.press("Enter");
  await page.waitForFunction((name) => document.querySelector(".inspector-title")?.textContent?.includes(name), {}, orderedRows[1].name);
  await backToAccounts();
  await focusRow(secondRowSel);
  await page.$eval('.accounts-view .data-table-wrap', el => {
    const r = el.getBoundingClientRect();
    el.dispatchEvent(new MouseEvent("contextmenu", { bubbles: true, cancelable: true, button: 2, clientX: r.right - 8, clientY: r.bottom - 4 }));
  });
  await page.keyboard.press("ArrowUp");
  await page.waitForFunction((k) => document.querySelector('.accounts-view tr[aria-current="true"]')?.dataset.rowKey === k, {}, orderedRows[0].key);
  await page.keyboard.press("Enter");
  await page.waitForFunction((name) => document.querySelector(".inspector-title")?.textContent?.includes(name), {}, orderedRows[0].name);
  await backToAccounts();

  // 7. Row menu uses isRole (including role_grants without row.role), shows
  // "Type unknown" when metadata is unreadable, shows blocking reason on an
  // unloaded row after a connection switch, and GrantMatrix hides its fallback
  // note whenever grant_scopes is present (even without privilege_catalog).
  const edgeRole = { name: "edge_role", host: "", role: false, locked: true };
  state.queue.push({
    status: 200,
    body: {
      ...list,
      accounts: [...list.accounts, edgeRole],
      role_grants: [...list.role_grants, { role: { name: "edge_role", host: "" }, grantee: target, admin_option: false }],
    },
  });
  await h.refresh();
  const edgeRoleRow = rowOf("edge_role", "");
  await page.waitForSelector(edgeRoleRow);
  const copiesBeforeEdge = await page.evaluate(() => window.__accountCopies.length);
  await page.click(`${edgeRoleRow} td[data-col=account]`, { button: "right" });
  await page.waitForSelector(ctx);
  assert.deepEqual(await ctxHeader(), ["Account edge_role", "Type Role"],
    "row menu header classifies role via isRole(row, report) and formats role label");
  const edgeItems = await ctxItems();
  assert.deepEqual(edgeItems.find(i => i.label === "Drop role…"),
    { label: "Drop role…", off: true, danger: true, hint: "Select the account to load its details." },
    "row menu actions classify role via isRole(row, report)");
  assert.equal(edgeItems.some(i => i.label === "Drop user…"), false);
  const copyEdge = await ctxItem("Copy account");
  await copyEdge.asElement().click();
  await copyEdge.dispose();
  await page.waitForFunction(m => !document.querySelector(m), {}, ctx);
  await page.waitForFunction(n => window.__accountCopies.length === n, {}, copiesBeforeEdge + 1);
  assert.equal(await page.evaluate(() => window.__accountCopies.at(-1)), "edge_role",
    "Copy account uses role-aware label from isRole");

  state.queue.push({
    status: 200,
    body: {
      ...list,
      complete: false,
      warnings: [unreadableReason],
      accounts: [{ name: "limited", host: "%", connected: true }],
      role_grants: [],
      default_roles: [],
    },
  });
  await h.refresh();
  const limitedRow = rowOf("limited", "%");
  await page.waitForSelector(limitedRow);
  await page.click(`${limitedRow} td[data-col=account]`, { button: "right" });
  await page.waitForSelector(ctx);
  assert.deepEqual(await ctxHeader(), ["Account limited@%", "Type unknown"],
    "unreadable metadata shows Type unknown in row menu header");
  await page.keyboard.press("Escape");
  await page.waitForFunction(m => !document.querySelector(m), {}, ctx);
  await h.refresh();
  await page.waitForSelector(userRow);

  // After switching connections, unloaded rows show the stale blocking reason first.
  await click("Switch connection");
  await page.waitForFunction(() => document.querySelector(".accounts-view")?.dataset.otherConnection === "true");
  await page.click(".accounts-view [data-action=other-connection-show]");
  await page.waitForSelector(".accounts-view:not(.is-other-hidden) tbody tr");
  await page.click(`${roleRow} td[data-col=account]`, { button: "right" });
  await page.waitForSelector(ctx);
  assert.deepEqual((await ctxItems()).find(i => i.label === "Drop role…"),
    { label: "Drop role…", off: true, danger: true, hint: "Refresh Users and roles for the connection in use." },
    "unloaded role shows stale connection blocking reason after switch");
  await page.keyboard.press("Escape");
  await page.waitForFunction(m => !document.querySelector(m), {}, ctx);
  await page.click(`${userRow} td[data-col=account]`, { button: "right" });
  await page.waitForSelector(ctx);
  assert.deepEqual((await ctxItems()).filter(i => userActionLabels.includes(i.label)).map(i => [i.label, i.off, i.hint]),
    userActionLabels.map(label => [label, true, "Refresh Users and roles for the connection in use."]),
    "unloaded user shows stale connection blocking reason after switch");
  await page.keyboard.press("Escape");
  await page.waitForFunction(m => !document.querySelector(m), {}, ctx);
  await h.refresh();
  await page.waitForFunction(() => document.querySelector(".accounts-view")?.dataset.otherConnection !== "true");
  await h.idle(".accounts-view");

  // GrantMatrix note: catalog present without grant_scopes drops "No privilege catalog";
  // grant_scopes present without privilege_catalog hides the fallback note completely.
  detailOverride = d => ({ ...d, privilege_catalog: catalog, privilege_catalog_meta: { engine: d.engine, version: d.version, source: "server" } });
  await page.locator(roleRow).click();
  await page.waitForFunction(() => document.querySelector(".account-matrix") &&
    document.querySelector(".inspector-title")?.textContent.includes("reader"));
  const catalogOnlyNotes = await page.$$eval(".account-inspector .account-note", els => els.map(e => e.textContent));
  assert.ok(catalogOnlyNotes.some(t => t.includes("Inherited grants and restrictions omitted; empty means no direct grant read.")),
    "fallback GrantMatrix with catalog shows omitted-grants note without No privilege catalog");
  assert.equal(catalogOnlyNotes.some(t => /No privilege catalog/i.test(t)), false,
    "No privilege catalog is hidden when catalog is present");
  await backToAccounts();
  detailOverride = d => ({
    ...d,
    grant_scopes: [{ id: "server:global", label: "*.*", level: "global", cells: model.global.map(privilege => ({ privilege, direct: true, grantable: false })) }],
  });
  await page.locator(userRow).click();
  await page.waitForFunction(name => document.querySelector(".account-matrix") &&
    document.querySelector(".inspector-title")?.textContent.includes(name), {}, target.name);
  const scopesOnlyNotes = await page.$$eval(".account-inspector .account-note", els => els.map(e => e.textContent));
  assert.equal(scopesOnlyNotes.some(t => /inherited grants and restrictions omitted|No privilege catalog/i.test(t)), false,
    "GrantMatrix hides fallback note when grant_scopes is present even without privilege_catalog");
  detailOverride = null;
  await backToAccounts();

  if (process.env.PERF_SHOTS) await fs.mkdir(process.env.PERF_SHOTS, { recursive: true });
  await page.screenshot({ path: path.join(h.shots, "accounts-desktop.png"), fullPage: true });
  await h.narrow("accounts-phone.png");
  assert.deepEqual(h.errors, []);
  console.log("accounts: gates, draft grants, review, audit, connection binding, passwords, roles, MySQL 5.7 without roles, unknown outcome, row menu, refresh and 390px passed");
} finally { if (h) await h.close(); }

// Keep the new grant workflows in the ordinary accounts suite as well.
if (!grantMode) execFileSync(process.execPath, [fileURLToPath(import.meta.url), "--grants"], { stdio: "inherit", env: process.env });
