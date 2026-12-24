import { chooseConnection, connectionOption } from "./chrome-helpers.mjs";
import { objectAuditFixture, assertObjectHistory } from "./object-changes-fixture.mjs";
// Parameters: synthetic catalog metadata on recorded config-1.0 reports,
// mocked planning and apply endpoints, bounded batch review, declined audits,
// partial success, legacy fallback, source inspection and responsive tables.
// Single-variable sheets retain engine-specific modes, exact reviewed facts,
// NULL and Session SQL handoff, declined audits and connection binding.
import assert from "node:assert/strict";
import path from "node:path";
import { assertPrivilege, privilegeAnswer, load, open, pause } from "./perf-harness.mjs";

// Execute the production SQL handoff without a browser or server. The
// shell owns callback wiring; no execution API participates in this path.
if (process.argv.includes("--unit")) {
  const { build } = await import("vite");
  const fs = await import("node:fs/promises");
  const { fileURLToPath, pathToFileURL } = await import("node:url");
  const workspace = fileURLToPath(new URL("../", import.meta.url));
  const entry = "\0config-unit";
  const compiled = await build({ root: workspace, configFile: false, publicDir: false, logLevel: "error",
    plugins: [{ name: "config-unit", enforce: "pre", transform(code, id) {
      if (id.endsWith("/src/Config.tsx")) return code + "\nexport { parametersOf, allowedValues, unmodifiable, startValue, draftValue, sourceDetails, applyType, planParameterBatch, applyParameterBatch };";
    }, resolveId(id) { if (id === entry) return entry; }, load(id) {
      if (id === entry) return `export { openSessionSql, documentationLink, oneLine, shortEngineLabel, relativeReadTime, shortPrivilegeText, sameVariableValue, isNoChangePlan, recommendationSummary, menuCopyPreview, parametersOf, allowedValues, unmodifiable, startValue, draftValue, sourceDetails, applyType, planParameterBatch, applyParameterBatch } from ${JSON.stringify(path.join(workspace, "src/Config.tsx"))}; export { connectionKey } from ${JSON.stringify(path.join(workspace, "src/binding.ts"))};`;
    } }], build: { ssr: true, write: false, rollupOptions: { input: entry, output: { inlineDynamicImports: true } } } });
  const temporary = await fs.mkdtemp(path.join(workspace, ".config-unit-"));
  try {
    const module = path.join(temporary, "unit.mjs");
    await fs.writeFile(module, compiled.output.find(f => f.type === "chunk").code);
    const { openSessionSql, documentationLink, oneLine, shortEngineLabel, relativeReadTime, shortPrivilegeText, sameVariableValue, isNoChangePlan, recommendationSummary, menuCopyPreview, parametersOf, allowedValues, unmodifiable, startValue, draftValue, sourceDetails, applyType, planParameterBatch, applyParameterBatch, connectionKey } = await import(pathToFileURL(module));
    globalThis.fetch = () => { throw new Error("A handoff must never call an API"); };
    const opened = [], callback = sql => opened.push(sql);
    for (const statement of ["SET SESSION character_set_results = NULL", "SET SESSION character_set_results = 'NULL'", "SET SESSION sql_mode = 'STRICT_TRANS_TABLES';"]) {
      assert.equal(openSessionSql({ mode: "session", status: "ready", statement }, callback), true);
      assert.equal(opened.at(-1), statement.endsWith(";") ? statement : statement + ";");
    }
    const base = { mode: "session", status: "ready", statement: "SET SESSION sort_buffer_size = 1048576" };
    assert.equal(openSessionSql(base), false);
    for (const patch of [{ status: "refused" }, { mode: "global" }, { statement: null }])
      assert.equal(openSessionSql({ ...base, ...patch }, callback), false);
    assert.equal(opened.length, 3);
    const mysql = await load("parameters-mysql.json"), maria = await load("parameters-mariadb.json"), old = await load("config-mysql-8.4.json");
    for (const report of [mysql, maria]) {
      assert.ok(report.parameters.items.length >= 40);
      assert.deepEqual(parametersOf(report), report.parameters.items);
      assert.equal(new Set(report.parameters.items.map(p => p.name)).size, report.parameters.items.length);
      for (const p of report.parameters.items) {
        assert.ok(["dynamic", "static", null].includes(p.apply_type));
        assert.ok(["now", "restart", "option_file", null].includes(p.modifiable));
        assert.equal(typeof allowedValues(p), "string");
      }
    }
    const rows = parametersOf(mysql), find = name => rows.find(p => p.name === name);
    assert.equal(allowedValues(find("slow_query_log")), "OFF, ON");
    assert.equal(allowedValues(find("log_output")), "FILE, TABLE, NONE");
    assert.equal(allowedValues(find("innodb_buffer_pool_size")), "5.0 MiB to 1.0 TiB");
    assert.equal(allowedValues({ ...find("max_connections"), min: 0, max: null }), "0 to ?");
    assert.equal(allowedValues({ ...find("max_connections"), type: "string" }), "Any text");
    assert.equal(allowedValues(find("unknown_parameter")), "");
    assert.equal(draftValue({ ...find("slow_query_log"), value: "1" }), "ON");
    for (const type of ["string", "integer", "boolean", "enum"]) {
      const secret = { sensitive: true, type, values: ["[redacted]"], value: "[redacted]",
        global_value: "[redacted]", session_value: "[redacted]" };
      assert.equal(draftValue(secret), "", "batch secrets start empty");
      for (const mode of ["global", "session", "persist", "persist_only"])
        assert.equal(startValue(secret, mode), "", "single-variable secrets start empty");
    }
    assert.equal(draftValue({ ...find("log_output"), value: "file" }), "FILE");
    assert.equal(unmodifiable(find("max_connections"), "mysql"), "");
    assert.equal(unmodifiable(find("innodb_log_file_size"), "mysql"), "");
    assert.match(unmodifiable(find("innodb_log_file_size"), "mariadb"), /Option file only/);
    assert.match(unmodifiable(find("unknown_parameter"), "mysql"), /cannot tell/);
    assert.match(unmodifiable(find("truncated_parameter"), "mysql"), /truncated/);
    assert.equal(applyType(find("unknown_parameter")), "Unknown");
    assert.equal(sourceDetails(find("modified_parameter")), "/etc/my.cnf · admin@localhost at 2026-10-18T12:00:00Z");
    // Documentation links: only HTTPS pages of the official manuals the desktop app opens.
    for (const url of ["https://dev.mysql.com/doc/refman/8.4/en/innodb-parameters.html#sysvar_innodb_buffer_pool_size",
      "https://mariadb.com/docs/server/server-usage/storage-engines/innodb/innodb-system-variables#innodb_buffer_pool_size",
      "https://docs.percona.com/percona-server/8.4/innodb-corrupt-table-action.html#innodb_corrupt_table_action"])
      assert.deepEqual(documentationLink({ url, source: "Manual" }), { url, source: "Manual" });
    for (const url of ["http://dev.mysql.com/doc/", "https://dev.mysql.com.evil.test/", "https://user@dev.mysql.com/", "https://dev.mysql.com:8443/",
      "javascript:alert(1)", "https://example.com/", "not a url"])
      assert.equal(documentationLink({ url, source: "Manual" }), null, url);
    assert.equal(documentationLink(null), null); assert.equal(documentationLink(undefined), null);
    assert.ok(mysql.parameters.items.filter(p => p.documentation).every(p => documentationLink(p.documentation)), "every fixture link is accepted");
    // One sentence: the server's description, else the opening sentence of a check about this parameter first.
    const checksOf = p => p.checks.map(k => mysql.checks.find(c => c.key === k)).filter(Boolean);
    assert.equal(oneLine(find("slow_query_log"), checksOf(find("slow_query_log"))), "The slow query log records statements that ran longer than long_query_time.");
    assert.equal(oneLine({ ...find("innodb_buffer_pool_size"), description: null }, checksOf(find("innodb_buffer_pool_size"))),
      "The memory InnoDB uses to cache data and index pages.");
    assert.equal(oneLine({ ...find("long_query_time"), description: null }, checksOf(find("long_query_time"))), "", "a check about another parameter first is not this parameter's description");
    assert.equal(oneLine({ ...find("max_connections"), description: "Uses 2.5 MiB per thread. Second sentence." }, []), "Uses 2.5 MiB per thread.");
    assert.ok(oneLine({ ...find("max_connections"), description: "x".repeat(600) }, []).length <= 240);
    // Compact review sheet and recommendation helpers.
    assert.equal(shortEngineLabel({ engine: "mysql", server_version: "8.4.11" }), "MySQL 8.4.11");
    assert.equal(shortEngineLabel({ engine: "mariadb", server_version: "11.4.13-MariaDB-ubu2404" }), "MariaDB 11.4.13");
    assert.equal(shortEngineLabel({ engine: "mysql", server_version: "8.4.11-log" }), "MySQL 8.4.11");
    const now = Date.parse("2026-10-15T14:30:04Z");
    assert.equal(relativeReadTime("2026-10-15T14:30:04Z", now), "read just now");
    assert.equal(relativeReadTime("2026-10-15T14:30:00Z", now), "read 4 s ago");
    assert.equal(relativeReadTime("2026-10-15T14:27:04Z", now), "read 3 min ago");
    assert.equal(relativeReadTime("2026-10-15T12:30:04Z", now), "read 2 h ago");
    assert.equal(relativeReadTime("2026-10-13T14:30:04Z", now), "read 2 d ago");
    assert.equal(shortPrivilegeText({ need: "no privilege", note: "", checked: true, allowed: true, via: null }), "None needed");
    assert.equal(shortPrivilegeText({ need: "SYSTEM_VARIABLES_ADMIN or SUPER", note: "", checked: true, allowed: true, via: "SUPER" }), "SUPER ✓");
    assert.equal(shortPrivilegeText({ need: "SYSTEM_VARIABLES_ADMIN", note: "", checked: true, allowed: true, via: null }), "SYSTEM_VARIABLES_ADMIN ✓");
    assert.equal(shortPrivilegeText({ need: "SYSTEM_VARIABLES_ADMIN", note: "", checked: true, allowed: false, via: null }), "Missing SYSTEM_VARIABLES_ADMIN");
    assert.equal(shortPrivilegeText({ need: "SYSTEM_VARIABLES_ADMIN", note: "", checked: false, allowed: null, via: null }), "SYSTEM_VARIABLES_ADMIN (unverified)");
    assert.equal(sameVariableValue("boolean", "ON", "1"), true);
    assert.equal(sameVariableValue("double", "10", "10.000000"), true);
    assert.equal(sameVariableValue("bytes", "50331648", "50331648"), true);
    assert.equal(sameVariableValue("enum", "FILE", "file"), true);
    assert.equal(isNoChangePlan({ status: "ready", mode: "global", requested: "151", value: "151", before: { global: "151", session: null, persisted: null }, variable: { type: "integer" } }), true);
    assert.equal(isNoChangePlan({ status: "ready", mode: "global", requested: "300", value: "300", before: { global: "151", session: null, persisted: null }, variable: { type: "integer" } }), false);
    assert.equal(isNoChangePlan({ status: "ready", mode: "global", requested: "DEFAULT", value: null, before: { global: "151", session: null, persisted: null }, variable: { type: "integer" } }), false);
    assert.equal(isNoChangePlan({ status: "ready", mode: "persist", requested: "151", value: "151", before: { global: "151", session: null, persisted: null, persisted_state: { state: "absent", present: false, value: null } }, variable: { type: "integer" } }), false);
    assert.equal(isNoChangePlan({ status: "ready", mode: "persist", requested: "151", value: "151", before: { global: "151", session: null, persisted: "151", persisted_state: { state: "present", present: true, value: "151" } }, variable: { type: "integer" } }), true);
    assert.equal(isNoChangePlan({ status: "ready", mode: "session", requested: "151", value: "151", before: { global: "151", session: "151", persisted: null }, variable: { type: "integer" } }), false);
    assert.equal(isNoChangePlan({ status: "ready", mode: "global", sensitive: true, requested: "x", value: "x", before: { global: "[redacted]", session: null, persisted: null }, variable: { type: "string", sensitive: true } }), false);
    assert.equal(recommendationSummary({
      key: "redo",
      why: "Redo capacity 96.0 MiB; about 58.1 KiB/s of redo on average since startup, so it holds about 28 min at that rate; the checkpoint age is 4.0 MiB now. Rule of thumb: about 1 h.",
      action: { text: "About an hour of redo at the average rate, rounded up to 256 MiB (256.0 MiB)." },
    }), "Holds 28 min of redo; target 1 h → 256 MiB");
    assert.equal(recommendationSummary(mysql.checks.find(c => c.key === "slow_log")), "slow_query_log=OFF: slow statements are not logged.");
    const fallback = parametersOf(old), unique = new Set(old.checks.flatMap(c => c.settings.map(s => s.name)));
    assert.equal(fallback.length, unique.size);
    const pool = fallback.find(p => p.name === "innodb_buffer_pool_size");
    // A check describes its first setting only: innodb_dedicated_server takes the Dedicated server check's text.
    assert.equal(pool.description, old.checks.find(c => c.key === "buffer_pool").explain);
    assert.equal(fallback.find(p => p.name === "innodb_dedicated_server").description, old.checks.find(c => c.key === "dedicated_server").explain);
    assert.equal(fallback.find(p => p.name === "temptable_max_ram").description, null);
    assert.equal(pool.modified, false, "legacy defaults compare the formatted display with the formatted default");
    assert.equal(pool.type, null, "fallback does not invent catalog metadata");
    const duplicate = structuredClone(old);
    duplicate.checks.push({ ...duplicate.checks[0], key: "another_check" });
    assert.ok(parametersOf(duplicate).find(p => p.name === pool.name).checks.includes("another_check"));
    const staged = ["max_connections", "slow_query_log", "long_query_time"].map(name => ({ parameter: find(name), value: name === "slow_query_log" ? "ON" : "300" }));
    const intents = staged.map(r => ({ name: r.parameter.name, value: r.value, mode: "persist" }));
    const connection = { host: "db", port: 3306, user: "root", ssl_mode: "PREFERRED" };
    const via = { connection, key: connectionKey(connection), label: "root@db:3306" };
    const plans = Object.fromEntries(intents.map(i => [i.name, { name: i.name, requested: i.value, mode: i.mode, expect: { statement: `SET PERSIST ${i.name} = ${i.value}` } }]));
    for (const stopStatus of ["denied", "unchanged", "applied_unverified", "refused_by_server", "error"]) {
      const sent = []; let checks = 0, active = 0, peak = 0;
      const results = await applyParameterBatch(staged, intents, via, plans, async () => { checks++; return connection; }, () => via.key,
        async (intent, plan) => {
          active++; peak = Math.max(peak, active); sent.push(intent.name);
          assert.equal(plan, plans[intent.name], "the original reviewed expect is preserved");
          await Promise.resolve(); active--;
          if (sent.length === 2 && stopStatus === "error") throw new Error("The connection was lost.");
          return { name: intent.name, status: sent.length === 2 ? stopStatus : "changed", message: "Read-back result" };
        });
      assert.equal(checks, 1, "policy re-read exactly once per batch");
      assert.equal(peak, 1, "writes run sequentially");
      assert.deepEqual(sent, intents.slice(0, 2).map(i => i.name));
      // A thrown request may have run on the server: it is reported as unknown, never unchanged.
      assert.deepEqual(results.map(r => r.status), ["changed", stopStatus === "error" ? "unknown" : stopStatus, "not_sent"]);
      if (stopStatus === "error") assert.match(results[1].message, /No reply arrived.*It may have run, so it is not sent again/);
    }
    // A server refusal has a known failed outcome, even though the API throws.
    // Stop after it and retain the first change; never send the queued third row.
    const refusedWrites = [];
    const refused = await applyParameterBatch(staged, intents, via, plans, undefined, () => via.key,
      async (intent) => {
        refusedWrites.push(intent.name);
        if (refusedWrites.length === 2) throw Object.assign(new Error("The reviewed value changed."), { status: 400 });
        return { name: intent.name, status: "changed", message: "Read-back result" };
      });
    assert.deepEqual(refusedWrites, intents.slice(0, 2).map(intent => intent.name));
    assert.deepEqual(refused.map(result => result.status), ["changed", "failed", "not_sent"]);
    assert.equal(refused[1].message, "The reviewed value changed.");
    let writes = 0;
    for (const check of [async () => ({ ...connection, read_only: true }), async () => { throw new Error("Policy unavailable"); }]) {
      const results = await applyParameterBatch(staged, intents, via, plans, check, () => via.key, async () => { writes++; });
      assert.equal(writes, 0); assert.ok(results.every(r => r.status === "not_sent" && /nothing was sent/.test(r.message)));
    }
    let activeKey = via.key;
    const moved = await applyParameterBatch(staged, intents, via, plans, async () => connection, () => activeKey,
      async () => { writes++; activeKey = "another connection"; return { status: "changed", message: "Changed" }; });
    assert.equal(writes, 1); assert.deepEqual(moved.map(r => r.status), ["changed", "not_sent", "not_sent"]);
    const allChanged = await applyParameterBatch(staged, intents, via, plans, undefined, () => via.key, async () => ({ status: "changed", message: "Changed" }));
    assert.ok(allChanged.every(r => r.status === "changed"));
    const many = Array.from({ length: 12 }, (_, n) => ({ name: `p${n}`, value: "1", mode: "global" }));
    const controller = new AbortController(), accepted = [], rejected = [];
    let inFlight = 0, peak = 0;
    await planParameterBatch(many, controller.signal, async intent => {
      inFlight++; peak = Math.max(peak, inFlight); await Promise.resolve(); inFlight--;
      if (intent.name === "p5") throw new Error("No metadata");
      return { name: intent.name };
    }, (name, plan) => { assert.equal(name, plan.name); accepted.push(name); }, (name, error) => rejected.push([name, error]));
    assert.equal(peak, 3, "planning uses at most three readers");
    assert.equal(accepted.length, 11); assert.deepEqual(rejected, [["p5", "No metadata"]]);
    const aborted = new AbortController(); let queued = 0, staleAnswers = 0;
    await planParameterBatch(many, aborted.signal, async () => { queued++; aborted.abort(); return {}; }, () => staleAnswers++, () => staleAnswers++);
    assert.equal(queued, 1, "abort leaves queued reads unstarted");
    assert.equal(staleAnswers, 0, "answers from an obsolete planning generation are ignored");
    assert.equal(menuCopyPreview("ON"), "ON");
    assert.equal(menuCopyPreview("line1\n\tline2"), "line1 line2");
    assert.equal(menuCopyPreview("a".repeat(60)), `${"a".repeat(35)}…`);
    assert.equal(menuCopyPreview(`${"a".repeat(35)}😀end`), `${"a".repeat(35)}…`);
    console.log("config unit: catalog and Session SQL; three-reader planning, obsolete responses, sequential apply, early stop, policy drift and connection changes passed");
  } finally { await fs.rm(temporary, { recursive: true, force: true }); }
  process.exit(0);
}

const mysql = await load("parameters-mysql.json");
const mariadb = await load("parameters-mariadb.json");
const legacy = await load("config-mysql-8.4.json");
const report = await load("report-mysql-8.4.json");
const variableFixture = await load("variable-mysql-8.4-global.json");
const mariaFixture = await load("variable-mariadb-11.4-global.json");
let catalog = mysql;
const applied = [], planned = [], declined = [], variableReads = [];
let planReply = null, applyReply = null, variableReply = null;
let useSingleFixtures = false;
let objectAuditReply = objectAuditFixture;
const variables = {
  "mysql:max_connections": await load("variable-mysql-8.4-global.json"),
  "mysql:innodb_log_file_size": await load("variable-mysql-8.4-persist-only.json"),
  "mariadb:max_connections": await load("variable-mariadb-11.4-global.json"),
  "mariadb:performance_schema": await load("variable-mariadb-11.4-readonly.json"),
};
const VERB = { global: "SET GLOBAL", persist: "SET PERSIST", persist_only: "SET PERSIST_ONLY", session: "SET SESSION" };
const fx = (name) => variables[`${catalog.engine}:${name}`];
// The recordings predate these additive fields. Supply deterministic metadata
// so the UI regressions can distinguish the initial read from a later plan.
const readAt = "2026-10-15T14:30:00+00:00";
const persistedState = (v) => ({
  state: !v.persisted.supported ? "unsupported" : v.persisted.present === null ? "unreadable" : v.persisted.present ? "present" : "absent",
  present: v.persisted.present, value: v.persisted.value,
});
for (const f of Object.values(variables)) {
  for (const v of [f.variable, f.plan.variable]) Object.assign(v, { nullable: false, read_at: readAt });
  f.plan.before.persisted_state = persistedState(f.plan.variable);
}
// A synthetic nullable session-variable envelope exercises JSON null and the
// literal string "NULL" separately; it makes no assertion about server writes.
const nullable = structuredClone(variables["mysql:max_connections"]);
Object.assign(nullable.variable, {
  name: "character_set_results", type: "string", scope: "both", nullable: true,
  min: null, max: null, global_value: "utf8mb4", session_value: "latin1", default: "utf8mb4",
});
for (const [m, data] of Object.entries(nullable.variable.modes)) {
  Object.assign(data, { available: m === "session", recommended: m === "session", reason: null });
}
Object.assign(nullable.plan, {
  name: "character_set_results", mode: "session", requested: "latin1", value: "latin1", display: "latin1",
  statement: "SET SESSION character_set_results = 'latin1'", variable: structuredClone(nullable.variable),
  before: { global: "utf8mb4", session: "latin1", persisted: null, persisted_state: persistedState(nullable.variable) },
  undo: ["SET SESSION character_set_results = 'latin1';"], caveats: [],
  effect: { now: true, after_restart: false, needs_restart: false, text: "Changes this myflames session." },
  privileges: { need: "no privilege", note: "", checked: true, allowed: true, via: null },
});
nullable.plan.expect = { name: "character_set_results", mode: "session", statement: nullable.plan.statement, global_value: "utf8mb4", session_value: "latin1", persisted_value: null };
variables["mysql:character_set_results"] = nullable;
function singlePlanFor(body) {
  const plan = structuredClone(fx(body.name).plan);
  if (plan.requested === body.value && plan.mode === body.mode) return plan;
  plan.requested = body.value;
  plan.value = body.value;
  plan.display = body.value;
  plan.mode = body.mode;
  if (plan.status === "ready") {
    const literal = body.value === null ? "NULL" : plan.variable.type === "string" ? `'${body.value}'` : body.value;
    plan.statement = body.mode === "reset_persist" ? `RESET PERSIST ${body.name}` : `${VERB[body.mode]} ${body.name} = ${literal}`;
    plan.expect = { ...plan.expect, mode: body.mode, statement: plan.statement };
  }
  return plan;
}

let planningActive = 0, planningPeak = 0;
const verb = { global: "SET GLOBAL", persist: "SET PERSIST", persist_only: "SET PERSIST_ONLY", session: "SET SESSION", reset_persist: "RESET PERSIST" };
const parameter = name => catalog.parameters.items.find(p => p.name === name);
function variableFor(name) {
  if (useSingleFixtures) return structuredClone(fx(name).variable);
  const p = parameter(name);
  const v = structuredClone((catalog.engine === "mysql" ? variableFixture : mariaFixture).variable);
  Object.assign(v, { name, type: p?.type || "integer", values: p?.values || null, min: p?.min ?? 1, max: p?.max ?? 100000,
    sensitive: !!p?.sensitive, global_value: p?.value ?? "151", default: p?.default ?? "151", scope: "both", session_value: "151", nullable: false,
    dynamic: p?.apply_type === "dynamic", description: p?.description, read_at: "2026-10-18T12:00:00Z" });
  for (const [mode, m] of Object.entries(v.modes)) {
    m.available = mode === "global" || mode === "session" || catalog.engine === "mysql";
    m.recommended = mode === "global";
  }
  if (p?.modifiable === "restart") for (const [mode, m] of Object.entries(v.modes)) m.available = mode === "persist_only" || mode === "reset_persist";
  if (p?.modifiable === "option_file") for (const m of Object.values(v.modes)) m.available = false;
  return v;
}
function planFor(body) {
  if (useSingleFixtures) return singlePlanFor(body);
  const v = variableFor(body.name);
  const p = structuredClone((catalog.engine === "mysql" ? variableFixture : mariaFixture).plan);
  Object.assign(p, { engine: catalog.engine, name: body.name, variable: v, mode: body.mode, requested: body.value, value: body.value, display: body.value,
    statement: body.mode === "reset_persist" ? `${verb[body.mode]} ${body.name}` : `${verb[body.mode]} ${body.name} = ${body.value}`,
    status: v.modes[body.mode].available ? "ready" : "refused", problems: [], before: { global: v.global_value, session: v.session_value, persisted: null },
    policy: { action: "confirm", tone: "danger", title: "Production", text: "Every change on this Production connection asks first." },
    privileges: { need: "SYSTEM_VARIABLES_ADMIN", note: "", checked: true, allowed: true, via: null },
    config_line: `${body.name} = ${body.value}` });
  p.expect = { name: body.name, mode: body.mode, statement: p.statement, global_value: v.global_value, session_value: v.session_value, persisted_value: null };
  p.effect = { now: body.mode !== "persist_only", after_restart: body.mode !== "global", needs_restart: body.mode === "persist_only",
    text: body.mode === "persist_only" ? "The value applies after the next restart." : "Changes the running value." };
  return p;
}
// The list of views docked, as a person who docked it: this suite asserts
// the list's markers and keys (server-nav covers the floating default).
const h = await open("/api/live/config", "parameters", {
  "/api/audit/object": body => objectAuditReply(body),
  "/api/live/variable": (body, request) => {
    variableReads.push(body);
    const answer = variableReply ? variableReply(body) : { status: 200, body: variableFor(body.name) };
    if (!answer.delay) return answer;
    setTimeout(() => { void request.respond({ status: answer.status, contentType: "application/json", body: JSON.stringify(answer.body) }).catch(() => undefined); }, answer.delay);
    return null;
  },
  "/api/live/variable/plan": (body, request) => {
    planned.push(body); planningActive++; planningPeak = Math.max(planningPeak, planningActive);
    const answer = planReply ? planReply(body) : { status: 200, body: planFor(body) };
    setTimeout(() => { planningActive--; void request.respond({ status: answer.status, contentType: "application/json", body: JSON.stringify(answer.body) }).catch(() => undefined); }, answer.delay ?? 40);
    return null;
  },
  "/api/live/variable/apply": (body, request) => {
    if (body.declined) { declined.push(body); void request.continue(); return null; }
    applied.push(body);
    if (useSingleFixtures && !applyReply) return { status: 200, body: fx(body.name).change };
    return applyReply ? applyReply(body) : { status: 200, body: { ...variableFixture.change, name: body.name, mode: body.mode, status: "changed", message: "The new value was read back." } };
  },
  "/api/live/report": { status: 200, body: report },
}, { list: "docked", useConnection: true });
const { page, state, text, texts } = h;
state.fallback = { status: 200, body: mysql };
const view = '.server-view[data-view="config"]';
const row = name => `${view} tr[data-row-key="${name}"]`;
const filter = `${view} .toolbar-field select`;
const batch = "dialog.parameter-batch-sheet[open]";
const confirm = `${batch} .sheet-actions button:last-of-type`;
const single = "dialog.variable-sheet[open]";
const singleConfirm = `${single} .sheet-actions button:last-of-type`;
const input = name => `${view} [id="parameter-value-${name}"]`;
const pendingCount = n => page.waitForFunction((v, count) => [...document.querySelectorAll(`${v} .toolbar-controls button`)].some(e => e.textContent === `Review and apply (${count})`), {}, view, n);
const waitFor = async (check, message) => {
  for (let i = 0; i < 100; i++) { if (check()) return; await pause(30); }
  assert.fail(message);
};
async function back() {
  const buttons = await page.$$(`${view} .detail-back`);
  for (const button of buttons) {
    if (await button.evaluate(e => e.getClientRects().length > 0)) {
      await button.click();
      await page.waitForFunction(v => ![...document.querySelectorAll(`${v} .view-inspector`)].some(e => e.getClientRects().length > 0), {}, view);
      return;
    }
  }
}
async function search(value, expectedCount) {
  await page.$eval(`${view} input[aria-label="Filter parameters"]`, e => { e.focus(); e.select(); });
  await page.keyboard.press("Backspace");
  if (value) await page.type(`${view} input[aria-label="Filter parameters"]`, value);
  if (expectedCount !== undefined) {
    const selector = `${view} table[aria-label="Parameters"] tbody tr[data-row-key]`;
    await page.waitForFunction((s, count) => document.querySelectorAll(s).length === count,
      { timeout: 5000 }, selector, expectedCount).catch(error => {
      if (error.name !== "TimeoutError") throw error;
      throw new Error(`Filter parameters ${JSON.stringify(value)}: expected ${expectedCount} rendered rows within 5000 ms (${selector})`);
    });
  }
}
async function edit() { await page.click(`${view} [data-action="edit-parameters"]`); }
async function stage(name, value) {
  await search(name);
  await page.waitForSelector(input(name));
  if (await page.$eval(input(name), e => e.getAttribute("role") === "switch")) { await page.click(input(name)); return; }
  if (await page.$eval(input(name), e => e.tagName === "SELECT")) { await page.select(input(name), value); return; }
  await page.click(input(name), { count: 3 }); await page.keyboard.press("Backspace"); await page.type(input(name), value);
}
async function review(count) {
  await pendingCount(count);
  // Server views scroll as a page; the sticky safety strip must not cover the toolbar.
  await page.evaluate(() => window.scrollTo(0, 0));
  await h.button(`Review and apply (${count})`, `${view} `);
  await page.waitForSelector(batch);
  await page.waitForFunction(s => !document.querySelector(s).disabled, {}, confirm);
}
async function closeReview(key = "Escape") {
  const before = declined.length;
  if (key === "Escape") await page.keyboard.press(key); else await page.click(`${batch} .sheet-actions button:first-child`);
  await page.waitForFunction(() => !document.querySelector("dialog.parameter-batch-sheet"));
  await waitFor(() => declined.length > before, "Cancel records the declined rows");
}
async function refresh(next) {
  catalog = next;
  state.fallback = { status: 200, body: next };
  await back();
  const n = state.seen.length; await h.refresh();
  await waitFor(() => state.seen.length > n, "Refresh reads the parameters"); await h.idle(view);
}
async function picture(name, selector = ".server-place") {
  await (await page.$(selector)).screenshot({ path: path.join(h.shots, name) });
}
const audit = () =>
  page.evaluate(async () => {
    const token = (await (await fetch("/api/auth/session", { method: "POST", headers: { "Content-Type": "application/json", "X-Myflames-Bootstrap": "1", "X-Myflames-Token": localStorage.getItem("myflames.session-proof") || "" }, body: "{}" })).json()).token;
    const response = await fetch("/api/audit/list", {
      method: "POST", headers: { "Content-Type": "application/json", "X-Myflames-Token": token }, body: "{}",
    });
    return (await response.json()).records;
  });
const statement = () => page.$eval(`${single} .variable-statement`, (e) => e.textContent).catch(() => "");
async function setValue(name, value) {
  const input = `${single} #variable-value-${name}`;
  await page.click(input, { count: 3 });
  await page.keyboard.press("Backspace");
  await page.type(input, value);
}
async function openChange(name) {
  await page.click(`.view-inspector button[data-change="${name}"]`);
  await page.waitForSelector(single);
  await page.waitForFunction((s) => document.querySelector(`${s} .variable-facts`) || document.querySelector(`${s} [role=alert]`), {}, single);
}
async function cancelAndAudit({ operation = "set_global", name = "max_connections", requested, statements = [], key = "Escape", focus = true }) {
  const before = (await audit()).length, writes = applied.length, attempts = declined.length;
  if (key === "Escape") await page.keyboard.press("Escape");
  else await page.click(`${single} .sheet-actions button:first-child`);
  await page.waitForFunction(() => !document.querySelector("dialog.variable-sheet"));
  let records = [];
  for (let i = 0; i < 50; i++) {
    records = await audit();
    if (records.length > before) break;
    await pause(50);
  }
  assert.equal(applied.length, writes, "cancelling never sends a write");
  assert.equal(declined.length, attempts + 1, "one declined request per sheet");
  assert.equal(records.length, before + 1, "every cancelled sheet adds exactly one audit record");
  assert.equal(records[0].status, "declined");
  assert.equal(records[0].operation, operation);
  assert.equal(records[0].target.name, name);
  assert.equal(records[0].target.requested, requested);
  assert.deepEqual(records[0].statements, statements);
  if (!statements.length) assert.equal(records[0].target.statement, undefined, "no stale expect statement in an unreviewed intent");
  assert.equal(declined.at(-1).reviewed_statement, statements.length ? statements[0].replace("/*myflames:variable*/ ", "") : null);
  if (!statements.length) assert.equal(declined.at(-1).expect, null, "an obsolete plan is not audited");
  if (focus) await page.waitForFunction(n => document.activeElement?.dataset?.change === n || document.activeElement?.dataset?.reset === n, {}, name);
  return records[0];
}
try {
  await h.server(); await h.view("config");
  await page.waitForSelector(`${view} .summary-line`); await h.idle(view);
  assert.equal(await text(`${view} h2`), "Parameters");
  assert.equal(state.seen.length, 1, "one automatic read on open");
  assert.equal(await page.$(`${view} .view-empty`), null);
  assert.match(await text(`${view} .summary-line`), /\d+ parameters, \d+ modified.*0 problems, 1 to watch/);
  assert.match(await text(`${view} .fact-strip`), /MySQL 8\.4/);
  assert.match(await text("#server-nav-config"), /Parameters/);
  assert.equal(await page.$eval(`${view} table[aria-label="Parameters"]`, e => e.closest(".data-table-frame") !== null), true);
  assert.ok(mysql.parameters.items.length >= 40);
  assert.equal(await page.$$eval(`${view} table[aria-label="Parameters"] tbody tr[data-row-key]`, es => es.length), mysql.parameters.items.length);
  assert.equal(variableReads.length, 0, "catalog rows do not read metadata individually");
  // Narrow windows prioritize the value, timing and source. Allowed values
  // remain available through Columns and in the selected parameter's facts.
  await page.setViewport({width:720,height:600});
  await page.waitForFunction(v => !document.querySelector(`${v} th[data-col="allowed"]`), {}, view);
  assert.deepEqual(await page.$$eval(`${view} th[data-col]`, heads=>heads.map(head=>head.dataset.col)), ['name','value','apply_type','source']);
  await page.click(`${view} button[aria-label="Columns of Parameters"]`);
  await page.click('[role=dialog][aria-label="Columns of Parameters"] input[data-col="allowed"]');
  await page.keyboard.press('Escape');
  await page.waitForSelector(`${view} th[data-col="allowed"]`);
  await page.click(`${view} button[aria-label="Columns of Parameters"]`);
  await page.click('[role=dialog][aria-label="Columns of Parameters"] .columns-reset');
  await page.keyboard.press('Escape');
  await page.waitForFunction(v => !document.querySelector(`${v} th[data-col="allowed"]`), {}, view);
  await page.setViewport({width:1440,height:1000});
  await page.waitForSelector(`${view} th[data-col="allowed"]`);
  assert.match(await h.popover("About Parameters"), /stages local drafts.*every exact statement/s);
  assert.match(await text(row("innodb_buffer_pool_size")), /MiB|GiB/);
  assert.match(await text(row("unknown_parameter")), /SQL NULL.*Unknown/);
  assert.match(await text(row("log_output")), /FILE, TABLE, NONE/);
  assert.equal(await page.$eval(`${row("modified_parameter")} td[data-col=source] span`, e => e.title), "/etc/my.cnf · admin@localhost at 2026-10-18T12:00:00Z");

  for (const [choice, predicate] of [
    ["modified", p => p.modified === true], ["dynamic", p => p.apply_type === "dynamic"], ["static", p => p.apply_type === "static"],
    ["recommendations", p => p.checks.some(k => mysql.checks.some(c => c.key === k && ["watch", "problem"].includes(c.status)))],
  ]) {
    await page.select(filter, choice);
    assert.deepEqual((await page.$$eval(`${view} table[aria-label="Parameters"] tbody tr[data-row-key]`, es => es.map(e => e.dataset.rowKey))).sort(), mysql.parameters.items.filter(predicate).map(p => p.name).sort(), `filter ${choice}`);
  }
  await page.select(filter, "all");
  for (const term of ["catalog_parameter_05", "2048", "for searching"]) {
    const wanted = mysql.parameters.items.filter(p => [p.name, p.value || "", p.description || ""].some(v => v.toLowerCase().includes(term)));
    await search(term, wanted.length);
    assert.equal(await page.$$eval(`${view} table[aria-label="Parameters"] tbody tr[data-row-key]`, es => es.length), wanted.length);
  }
  await search("");
  // One compact section per parameter: a sentence, the documentation link and
  // the facts; a flagged parameter adds one recommendation with its reason,
  // the suggested change and the caveat. Nothing is repeated.
  await h.select(row("slow_query_log"));
  await assertObjectHistory(page, "parameter");
  assert.deepEqual(state.other.filter(call => call.path === "/api/audit/object").at(-1).body,
    { server: "127.0.0.1:3306", kind: "parameter", key: "slow_query_log" });
  const appliesBeforeUndo = applied.length;
  await h.button("Undo…", '.view-inspector [data-object-changes="parameter"] ');
  await page.waitForSelector(single);
  await page.waitForFunction(s => document.querySelector(`${s} .variable-statement`)?.textContent.includes("OFF"), {}, single);
  assert.equal(applied.length, appliesBeforeUndo, "Undo opens normal review without sending");
  const declinesBeforeUndo = declined.length;
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector("dialog.variable-sheet"));
  await waitFor(() => declined.length === declinesBeforeUndo + 1, "cancelling Undo records one declined attempt");
  const slow = mysql.checks.find(c => c.key === "slow_log");
  const inspected = await h.inspector();
  assert.deepEqual(await texts(".view-inspector .inspector-block h4"), ["Current value", "Recommendation", "Changed through myflames"]);
  assert.equal((inspected.match(/The slow query log records statements/g) || []).length, 1, "the description appears once");
  assert.match(await text(".view-inspector .parameter-finding-summary"), /slow_query_log=OFF: slow statements are not logged\./);
  assert.equal(await page.$eval(".view-inspector .parameter-finding-why", d => d.open), false, "Why disclosure starts closed");
  assert.doesNotMatch(inspected, /Explanation and recommendations|What it is|Why it is flagged|Apply type|Scope/);
  assert.equal(await page.$$eval(".view-inspector .parameter-finding", es => es.length), 1);
  assert.ok(await page.$(".view-inspector .parameter-finding .perf-sql pre"), "the suggested change is copyable");
  await page.click(".view-inspector .parameter-finding-why summary");
  assert.equal(await page.$eval(".view-inspector .parameter-finding-why", d => d.open), true, "Why disclosure opens on click");
  const whyBody = await text(".view-inspector .parameter-finding-why .disclosure-body");
  assert.ok(whyBody.includes(slow.why) && whyBody.includes(slow.caveat), "the full evidence and caveat live inside Why");
  await page.click(".view-inspector .parameter-finding-why summary");
  assert.equal(await page.$eval(".view-inspector .parameter-finding-why", d => d.open), false);
  const docLink = await page.$eval('.view-inspector a[data-doc-link="slow_query_log"]', a => ({ href: a.href, target: a.target, rel: a.rel, text: a.textContent }));
  assert.equal(docLink.href, mysql.parameters.items.find(p => p.name === "slow_query_log").documentation.url);
  assert.equal(docLink.target, "_blank"); assert.match(docLink.rel, /noreferrer/);
  assert.match(docLink.text, /^MySQL 8\.4 Reference Manual for slow_query_log, opens in your browser$/);
  assert.equal(await page.$(".view-inspector .parameter-docs .hint"), null, "one documentation link with no duplicate source label");
  assert.match(inspected, /Changes\s*Now/);
  // Current value and Recommendation sit side by side only when both have room:
  // in the 720 px window the recommendation follows the facts, full width.
  const blocks = () => page.$$eval(".view-inspector .inspector-block", es => es.map(e => { const r = e.getBoundingClientRect(); return { top: r.top, bottom: r.bottom, left: r.left, width: r.width }; }));
  let [facts, advice] = await blocks();
  assert.ok(Math.abs(facts.top - advice.top) < 2 && advice.left > facts.left + facts.width - 1, JSON.stringify([facts, advice]));
  await page.setViewport({ width: 720, height: 520 });
  await page.waitForFunction(() => { const [a, b] = document.querySelectorAll(".view-inspector .inspector-block"); return b && b.getBoundingClientRect().top >= a.getBoundingClientRect().bottom; });
  [facts, advice] = await blocks();
  assert.ok(advice.top >= facts.bottom && Math.abs(advice.left - facts.left) < 2 && advice.width >= facts.width - 1, JSON.stringify([facts, advice]));
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth), 0, "no horizontal overflow at 720 px");
  await page.setViewport({ width: 1440, height: 1000 });
  await back();
  // Two checks that do not flag it: one Checked row, no recommendation.
  // When no local changes exist, Changed through myflames is hidden.
  objectAuditReply = () => ({ status: 200, body: { schema_version: "audit-1.0", records: [] } });
  await h.select(row("innodb_dedicated_server"));
  await assertObjectHistory(page, "parameter", { empty: true });
  assert.deepEqual(await texts(".view-inspector .inspector-block h4"), ["Current value"]);
  assert.doesNotMatch(await h.inspector(), /Changed through myflames|No matching changes kept/);
  objectAuditReply = objectAuditFixture;
  assert.match(await h.inspector(), /Checked.*Buffer pool size.*Dedicated server/s);
  assert.match(await h.inspector(), /Changes\s*After a restart/);
  await back();
  // A parameter without a link or a description says so in one line.
  await h.select(row("unknown_parameter"));
  assert.equal(await page.$(".view-inspector a[data-doc-link]"), null);
  await back();

  // Snapshot the catalog in both appearances and at phone width. Overflow
  // belongs to the table's own frame, never to the document.
  for (const appearance of ["light", "dark"]) for (const width of [1440, 390]) {
    await page.emulateMediaFeatures([{ name: "prefers-color-scheme", value: appearance }]);
    await page.setViewport({ width, height: 1000 });
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth));
    await picture(`parameters-${appearance}-${width}.png`);
  }
  await page.setViewport({ width: 1440, height: 1000 });
  await page.emulateMediaFeatures([{ name: "prefers-color-scheme", value: "light" }]);

  // Two local drafts: controls keep native key handling; no server read or
  // plan is made until Review and apply. Preview lists the exact targets.
  await edit(); const plansBefore = planned.length, readsBefore = variableReads.length;
  await stage("max_connections", "300");
  await page.keyboard.press("Home");
  assert.equal(await page.$eval(input("max_connections"), e => document.activeElement === e), true, "table Home does not steal input keys");
  await stage("slow_query_log", "ON"); await pendingCount(2);
  assert.equal(planned.length, plansBefore); assert.equal(variableReads.length, readsBefore);
  await search(""); await page.select(filter, "pending");
  assert.deepEqual((await page.$$eval(`${view} table[aria-label="Parameters"] tbody tr[data-row-key]`, es => es.map(e => e.dataset.rowKey))).sort(), ["max_connections", "slow_query_log"]);
  await h.button("Preview changes (2)", `${view} `);
  assert.match(await text(`${view} .parameter-preview`), /Current valueNew valueApply typeWhen it applies/);
  assert.match(await text(`${view} .parameter-preview`), /max_connections151300/);
  await review(2);
  assert.equal(await page.$eval(`${batch} .connection-type-band`, e => e.dataset.connectionType), "production");
  assert.match(await text(`${batch} .connection-type-band`), /^Production\s*·\s*Local MySQL \(127\.0\.0\.1:3306\)$/);
  const expectedOrder = mysql.parameters.items.filter(p => ["max_connections", "slow_query_log"].includes(p.name)).map(p => p.name);
  assert.deepEqual(planned.slice(plansBefore).map(p => p.name), expectedOrder);
  assert.ok(planned.slice(plansBefore).every(p => p.mode === "persist"), "Keep after restart defaults on");
  assert.match(await text(batch), /SET PERSIST max_connections = 300;/);
  assert.match(await text(batch), /SYSTEM_VARIABLES_ADMIN.*permission confirmed/s);
  assert.equal(await page.$$eval(`${batch} .variable-policy`, es => es.length), 1);
  for (const appearance of ["light", "dark"]) for (const width of [1440, 390]) {
    await page.emulateMediaFeatures([{ name: "prefers-color-scheme", value: appearance }]);
    await page.setViewport({ width, height: 1000 });
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth));
    assert.ok(await page.$eval(batch, e => e.scrollWidth <= e.clientWidth), "review stays within the phone width");
    await picture(`parameters-review-${appearance}-${width}.png`, batch);
  }
  await page.setViewport({ width: 1440, height: 1000 });
  await page.emulateMediaFeatures([{ name: "prefers-color-scheme", value: "light" }]);
  await page.click(confirm);
  await page.waitForSelector(`${view} .parameter-results`);
  await page.waitForFunction(() => !document.querySelector("dialog.parameter-batch-sheet"));
  assert.deepEqual(applied.map(p => p.name), expectedOrder);
  assert.ok(applied.every(p => p.confirmed && p.expect.statement.startsWith("SET PERSIST")));
  assert.equal(await page.$(`${view} [data-action="edit-parameters"]`) !== null, true, "all changed drafts leave Edit mode");
  await h.idle(view);

  // A set-typed parameter (sql_mode) stages from a pick list of the catalog's
  // members, joined in the catalog's order; Edit as text keeps the raw field.
  await edit();
  await search("sql_mode");
  await page.waitForSelector(input("sql_mode"));
  // An unknown member is kept in the list's hint. Its spacing belongs to the
  // panel, so it survives when the table's picker is portaled to body.
  const originalMembers = await page.$eval(`${input("sql_mode")} .set-value-summary`, summary => summary.textContent);
  const typeMembers = async value => {
    const selector = `${input("sql_mode")}.variable-input`;
    await page.click(selector, { count: 3 });
    await page.keyboard.press("Backspace");
    await page.type(selector, value);
  };
  await page.click(`${input("sql_mode")} .set-value-as-text`);
  await typeMembers(`${originalMembers},PORTAL_TEST_MEMBER`);
  await page.locator(`${view} .set-value button ::-p-text(Choose from list)`).click();
  await page.click(`${input("sql_mode")} .set-value-button`);
  await page.waitForSelector('.set-value-panel .hint');
  assert.deepEqual(await page.$eval('.set-value-panel', panel => {
    const style = getComputedStyle(panel.querySelector('.hint'));
    return [panel.parentElement === document.body, style.marginTop, style.marginRight, style.marginBottom, style.marginLeft];
  }), [true, '8px', '0px', '0px', '0px'], 'set members keep their hint spacing in the portal');
  await page.keyboard.press('Escape');
  await page.waitForFunction(() => !document.querySelector('.set-value-panel'));
  await page.click(`${input("sql_mode")} .set-value-as-text`);
  await typeMembers(originalMembers);
  await page.locator(`${view} .set-value button ::-p-text(Choose from list)`).click();
  const memberBox = async (name) => {
    const handle = await page.evaluateHandle((n) => [...document.querySelectorAll(".popover .set-value-member")]
      .find((e) => e.textContent.trim() === n)?.querySelector("input"), name);
    const el = handle.asElement();
    assert.ok(el, `set member ${name}`);
    return el;
  };
  await page.click(`${input("sql_mode")} .set-value-button`);
  await page.waitForSelector(".popover .set-value-members");
  assert.deepEqual(await page.$$eval(".popover .set-value-member", (es) => es.map((e) => e.textContent.trim())),
    parameter("sql_mode").values, "the pick list offers the catalog's members");
  assert.equal(await (await memberBox("STRICT_TRANS_TABLES")).evaluate((e) => e.checked), true, "current members start ticked");
  await (await memberBox("NO_ENGINE_SUBSTITUTION")).click();
  await (await memberBox("STRICT_TRANS_TABLES")).click();
  assert.equal(await page.$eval(`${input("sql_mode")} .set-value-summary`, (e) => e.textContent),
    "ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION", "the staged value keeps the catalog order");
  await page.keyboard.press("Escape");
  await review(1);
  assert.deepEqual([planned.at(-1).name, planned.at(-1).value], ["sql_mode", "ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION"],
    "picking stages the same value as typing it");
  await closeReview();
  // Edit as text stages the typed text unchanged.
  await search("sql_mode");
  await page.click(`${input("sql_mode")} .set-value-as-text`);
  await page.waitForSelector(`${input("sql_mode")}.variable-input`);
  await page.click(`${input("sql_mode")}.variable-input`, { count: 3 });
  await page.keyboard.press("Backspace");
  await page.type(`${input("sql_mode")}.variable-input`, "NO_ZERO_DATE");
  await review(1);
  assert.equal(planned.at(-1).value, "NO_ZERO_DATE");
  await closeReview();
  await page.click(`${view} [aria-label="Discard sql_mode"]`);
  await h.button("Cancel", `${view} .toolbar-controls `);

  // Three writes, partial success: send one at a time and stop at refusal.
  await page.select(filter, "all"); await edit();
  await stage("max_connections", "301"); await stage("slow_query_log", "ON"); await stage("long_query_time", "2");
  await search(""); await review(3);
  assert.ok(planningPeak <= 3);
  const batchOrder = mysql.parameters.items.filter(p => ["max_connections", "slow_query_log", "long_query_time"].includes(p.name)).map(p => p.name);
  const sentBefore = applied.length;
  applyReply = body => ({ status: 200, body: { ...variableFixture.change, name: body.name, mode: body.mode,
    status: applied.length === sentBefore + 2 ? "denied" : "changed", message: applied.length === sentBefore + 2 ? "Permission changed before sending." : "The new value was read back." } });
  await page.click(confirm); await page.waitForSelector(`${view} [data-result="${batchOrder[2]}"][data-status=not_sent]`);
  assert.deepEqual(applied.slice(sentBefore).map(p => p.name), batchOrder.slice(0, 2));
  assert.match(await text(`${view} .parameter-results`), /Not changed\. Permission changed before sending/);
  await pendingCount(2); await h.idle(view);
  assert.equal(await page.$(`${view} [data-action="edit-parameters"]`), null, "unsuccessful rows remain editable");
  applyReply = null;

  // Cancel and Escape record each row against the current reviewed plan.
  for (const key of ["Escape", "Cancel"]) {
    const before = declined.length, writes = applied.length;
    await review(2);
    await page.click(`${batch} .parameter-persist input`);
    await page.waitForFunction(s => !document.querySelector(s).disabled, {}, confirm);
    assert.match(await text(batch), /SET GLOBAL/);
    await closeReview(key);
    await waitFor(() => declined.length === before + 2, "both declined attempts arrive");
    assert.equal(applied.length, writes);
    assert.ok(declined.slice(before).every(p => p.declined && p.mode === "global" && p.expect && p.reviewed_statement.startsWith("SET GLOBAL")));
  }
  await h.button("Cancel", `${view} .toolbar-controls `);

  // Server refusals stay visible with Remove, and cannot be confirmed.
  await edit(); await stage("max_connections", "302");
  planReply = body => ({ status: 200, body: { ...planFor(body), status: "refused", problems: [{ code: "value_changed", message: "The parameter changed on the server." }] } });
  await h.button("Review and apply (1)", `${view} `); await page.waitForSelector(`${batch} .variable-problems`);
  assert.equal(await page.$eval(confirm, e => e.disabled), true);
  await page.click(`${batch} button[aria-label="Remove max_connections"]`);
  assert.equal(await page.$eval(confirm, e => e.disabled), true);
  await page.keyboard.press("Escape"); planReply = null;
  await h.button("Cancel", `${view} .toolbar-controls `);

  // A scope toggle immediately invalidates the previous plan, even if the
  // newer planning response has not arrived when Escape is pressed.
  await edit(); await stage("max_connections", "303"); await review(1);
  planReply = body => ({ status: 200, body: planFor(body), delay: 300 });
  const obsoleteDeclines = declined.length;
  await page.click(`${batch} .parameter-persist input`);
  assert.equal(await page.$eval(confirm, e => e.disabled), true);
  await closeReview();
  assert.equal(declined[obsoleteDeclines].mode, "global");
  assert.equal(declined[obsoleteDeclines].expect, null);
  assert.equal(declined[obsoleteDeclines].reviewed_statement, null);
  await waitFor(() => planningActive === 0, "obsolete plan request settles");
  planReply = null; await h.button("Cancel", `${view} .toolbar-controls `);

  // The cap is enforced before planning. Preview can remove a draft to
  // reach the cap, and a 25-row review still has only three reads in flight.
  await edit();
  for (let i = 0; i < 26; i++) await stage(`catalog_parameter_${String(i).padStart(2, "0")}`, String(1000 + i));
  await pendingCount(26);
  const cappedPlans = planned.length;
  assert.equal(await page.$eval(`${view} .toolbar-controls button.primary`, e => e.disabled), true);
  assert.match(await text(`${view} .variable-problems`), /at most 25 changes/);
  await h.button("Preview changes (26)", `${view} `);
  await page.click(`${view} button[aria-label="Remove catalog_parameter_25 from preview"]`);
  await pendingCount(25);
  assert.equal(planned.length, cappedPlans);
  await search("");
  for (const appearance of ["light", "dark"]) for (const width of [1440, 390]) {
    await page.emulateMediaFeatures([{ name: "prefers-color-scheme", value: appearance }]);
    await page.setViewport({ width, height: 1000 });
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth));
    await picture(`parameters-edit-${appearance}-${width}.png`);
  }
  await page.setViewport({ width: 1440, height: 1000 });
  await page.emulateMediaFeatures([{ name: "prefers-color-scheme", value: "light" }]);
  await review(25); assert.ok(planningPeak <= 3);
  const cappedDeclines = declined.length;
  await closeReview(); await waitFor(() => declined.length === cappedDeclines + 25, "all 25 reviewed attempts are declined");
  await h.button("Cancel", `${view} .toolbar-controls `);

  // Static MySQL rows always plan PERSIST_ONLY, regardless of the checkbox.
  await edit(); await stage("innodb_log_file_size", "67108864"); await review(1);
  assert.equal(planned.at(-1).mode, "persist_only");
  assert.match(await text(batch), /SET PERSIST_ONLY innodb_log_file_size = 67108864;.*Applies after|Applies after.*SET PERSIST_ONLY/s);
  await closeReview(); await h.button("Cancel", `${view} .toolbar-controls `);

  // The inspector's edit action returns to the table and focuses its control.
  await search(""); await h.select(row("max_connections"));
  await h.button("Stage value for review", ".view-inspector ");
  await page.waitForFunction(id => document.activeElement?.id === id, {}, "parameter-value-max_connections");
  await h.button("Cancel", `${view} .toolbar-controls `); await search("");
  await h.select(row("max_connections")); await h.button("Reset to default", ".view-inspector ");
  await review(1); assert.equal(planned.at(-1).value, "DEFAULT"); assert.match(await text(batch), /max_connections = DEFAULT/);
  await closeReview(); await h.button("Cancel", `${view} .toolbar-controls `);

  // Single-variable modes and Session handoff remain available.
  await search(""); await h.select(row("max_connections"));
  await page.click('.view-inspector [data-change="max_connections"]'); await page.waitForSelector(`${single} .variable-statement`);
  assert.deepEqual(await texts(`${single} .variable-modes label strong`), ["Now only", "Now and after restart", "After restart only", "Session", "Remove the persisted value"]);
  await page.click(`${single} input[value=session]`);
  await page.waitForFunction(s => document.querySelector(`${s} .variable-statement`)?.textContent.startsWith("SET SESSION"), {}, single);
  await page.waitForFunction(s => !document.querySelector(s).disabled, {}, singleConfirm);
  const writesBeforeSession = applied.length, declinesBeforeSession = declined.length;
  await page.click(singleConfirm);
  await page.waitForSelector('.query-lab [aria-label="SQL editor"]', { visible: true });
  assert.equal(applied.length, writesBeforeSession); assert.equal(declined.length, declinesBeforeSession);
  assert.equal(state.other.some(r => r.path === "/api/editor/run"), false);
  await h.server(); await h.view("config"); await back();

  // At least 600 rows use DataTable's existing row window, with no metadata fanout.
  const large = structuredClone(mysql);
  for (let i = 0; i < 650; i++) large.parameters.items.push({ ...mysql.parameters.items[0], name: `large_parameter_${i}`, checks: [] });
  await refresh(large); await search("");
  assert.equal(await page.$eval(`${view} table[aria-label="Parameters"]`, e => Number(e.getAttribute("aria-rowcount"))), large.parameters.items.length + 1);
  assert.ok(await page.$$eval(`${view} tr[data-row-key]`, es => es.length) < 100);
  await refresh(mysql);

  // Full analysis links name check keys, but select the check's first parameter.
  await h.fullAnalysis(); await h.button("Run full analysis", '.server-view[data-view="tuning"] ');
  await page.waitForSelector('.server-view[data-view="tuning"] .summary-line');
  await h.select('.server-view[data-view="tuning"] li[data-finding="config.buffer_pool"]');
  const linkButton = await page.$('.view-inspector .inspector-links button');
  assert.ok(linkButton, "the finding offers its destination view"); await linkButton.click();
  await page.waitForFunction(() => document.querySelector('.server-view[data-view="config"] .view-inspector h3')?.textContent === "innodb_buffer_pool_size");
  await back();

  // An older backend remains readable; lack of metadata does not invent ranges.
  await refresh(legacy);
  assert.equal(await page.$$eval(`${view} tr[data-row-key]`, es => es.length), new Set(legacy.checks.flatMap(c => c.settings.map(s => s.name))).size);
  assert.match(await text(row("max_connections")), /151/);
  // A value the server sets has no control and says why; a parameter with a
  // session value says connected sessions keep theirs.
  const computed = structuredClone(mysql);
  computed.parameters.items.push({ ...mysql.parameters.items[0], name: "version", value: "8.4.11", scope: "global",
    apply_type: "static", modifiable: "none", type: "string", values: null, min: null, max: null, checks: [] });
  computed.parameters.items = computed.parameters.items.map(p => p.name === "sort_buffer_size" ? { ...p, scope: "both" } : p);
  await refresh(computed);
  await edit(); await search("version");
  await page.waitForSelector(row("version"));
  assert.equal(await page.$(input("version")), null, "server-set values are not editable");
  assert.match(await page.$eval(`${row("version")} td[data-col=value] span`, e => e.title), /Set by the server/);
  await search("sort_buffer_size");
  await stage("sort_buffer_size", "524288");
  await page.evaluate(() => window.scrollTo(0, 0));
  await h.button("Preview changes (1)", `${view} `);
  assert.match(await text(`${view} .parameter-preview`), /Applies now to new sessions; existing sessions keep their value/);
  await h.button("Cancel", `${view} .toolbar-controls `); await search("");
  await refresh(mariadb);
  await edit(); await search("performance_schema");
  await page.waitForSelector(row("performance_schema"));
  assert.equal(await page.$(input("performance_schema")), null, "MariaDB static parameters are option-file only");
  assert.match(await page.$eval(`${row("performance_schema")} td[data-col=value] span`, e => e.title), /Option file only/);
  await search("unknown_parameter");
  await page.waitForSelector(row("unknown_parameter"));
  assert.equal(await page.$(input("unknown_parameter")), null);
  assert.match(await page.$eval(`${row("unknown_parameter")} td[data-col=value] span`, e => e.title), /cannot tell/);
  await stage("max_connections", "300"); await review(1);
  assert.equal(planned.at(-1).mode, "global");
  assert.equal(await page.$(`${batch} .parameter-persist`), null);
  assert.match(await text(batch), /MariaDB has no SET PERSIST/);
  assert.equal(await text(`${batch} pre[aria-label="Option file line for max_connections"]`), "max_connections = 300");
  await closeReview(); await h.button("Cancel", `${view} .toolbar-controls `); await search("");

  // Parameter permission hints belong to each exact plan, with the shared label.
  for (const allowed of [false, null, true]) {
    await edit(); await stage("max_connections", "300");
    planReply = body => ({ status: 200, body: { ...planFor(body), privileges: { need: "CONNECTION ADMIN", checked: allowed !== null, allowed, note: "", via: null } } });
    await h.button("Review and apply (1)", `${view} `); await page.waitForSelector(`${batch} .variable-permissions`);
    await assertPrivilege(page, confirm, allowed === false ? "denied" : allowed === null ? "unknown" : "allowed", allowed === false ? "CONNECTION ADMIN" : undefined, { unverifiedBadge: false });
    await closeReview(); await h.button("Cancel", `${view} .toolbar-controls `); planReply = null;
  }

  // Errors keep the last report; no automatic retry loop after a failed read.
  const reads = state.seen.length;
  state.queue.push({ status: 400, body: { error: "Could not read parameters." } });
  await h.refresh(); await page.waitForSelector(`${view} [role=alert]`); await pause(150);
  assert.equal(state.seen.length, reads + 1); assert.ok(await page.$(`${view} .summary-line`));

  // Recorded single-variable coverage starts with an unmodified catalog.
  // The synthetic metadata used by the batch tests above stays unchanged.
  {
    useSingleFixtures = true;
    if (await page.$(`${view} .parameter-results`)) await page.click(`${view} .parameter-results .text-button`);
    await refresh(mysql); await search("");
    const writesAtStart = applied.length, auditsAtStart = (await audit()).length;
    await h.select(row("max_connections"));
    assert.equal(await text('.view-inspector button[data-change="max_connections"]'), "Change this parameter…");
    assert.equal(await page.$('.view-inspector .config-actions .privilege-unverified'), null);
    assert.equal(await page.$('.view-inspector button[data-reset="max_connections"]'), null, "nothing persisted, no reset");
    await openChange("max_connections");
    assert.equal(await page.$eval(`${single} .connection-type-band`, e => e.dataset.connectionType), "production");
    assert.match(await text(`${single} .connection-type-band`), /^Production\s*·\s*Local MySQL \(127\.0\.0\.1:3306\)$/);
    assert.equal(await page.evaluate(() => document.activeElement?.textContent), "Cancel", "Cancel has focus");
    assert.equal(await text(`${single} .eyebrow`), "SET GLOBAL");
    assert.equal(await text(`${single} h2`), "Change max_connections?");
    // The modes this server and variable allow: global only, so no session; nothing persisted, so no reset.
    assert.deepEqual(await texts(`${single} .variable-modes label strong`), ["Now only", "Now and after restart", "After restart only"]);
    assert.equal(await page.$eval(`${single} #variable-value-max_connections`, (e) => e.value), "151");
    await page.waitForFunction(() => /SET GLOBAL max_connections = 151;/.test(document.querySelector("dialog.variable-sheet .variable-statement")?.textContent || ""));
    const initialFacts = await text(`${single} .variable-facts`);
    assert.match(initialFacts, /ServerMySQL 8\.4\.11Global before151Global sourcedefault.*mysqld-auto\.cnfno valueRead atread /);
    assert.doesNotMatch(initialFacts, /127\.0\.0\.1:3306/, "address appears once in the banner");
    assert.equal(await page.$eval(`${single} .variable-facts time`, e => e.title), "2026-10-15T14:30:00+00:00");
    // When the new value equals the current value: disabled with "No change" and no Undo.
    assert.equal(await page.$eval(singleConfirm, e => e.disabled), true, "no-change disables Set globally");
    assert.equal(await h.label(singleConfirm), "No change");
    assert.doesNotMatch(await text(`${single} .variable-plan`), /Undo/, "no-change omits Undo");
    await setValue("max_connections", "300");
    assert.equal(await page.$eval(singleConfirm, (e) => e.disabled), true, "off until the server checked the new value");
    await page.waitForFunction(() => document.querySelector("dialog.variable-sheet .variable-statement")?.textContent === "SET GLOBAL max_connections = 300;");
    const facts = await text(`${single} .variable-plan`);
    assert.match(facts, /EffectChanges the running value now, until the server restarts\./);
    assert.match(facts, /PermissionsSYSTEM_VARIABLES_ADMIN ✓/);
    assert.match(await page.$eval(`${single} .variable-permissions dd`, e => e.title), /SYSTEM_VARIABLES_ADMIN or SUPER \(your grants include SYSTEM_VARIABLES_ADMIN\)/);
    assert.match(facts, /UndoSET GLOBAL max_connections = 151;/);
    assert.match(facts, /raises the worst-case memory/);
    assert.equal(await page.$(`${single} .variable-policy`), null, "Production note lives in (i) info, not the sheet body");
    assert.equal(await page.$(`${single} .sheet-lead`), null, "re-read sentence lives in (i) info");
    await page.click(`${single} button[aria-label="About this change"]`);
    await page.waitForSelector(`${single} .popover[aria-label="About this change"]`);
    const sheetInfo = await text(`${single} .popover[aria-label="About this change"]`);
    assert.match(sheetInfo, /reads the variable again and stops if it changed/);
    assert.match(sheetInfo, /Production connection, so myflames asks before every write/);
    assert.match(sheetInfo, /SYSTEM_VARIABLES_ADMIN or SUPER \(your grants include SYSTEM_VARIABLES_ADMIN\)/);
    await page.keyboard.press("Escape");
    await page.waitForFunction(() => !document.querySelector('dialog.variable-sheet .popover[aria-label="About this change"]'));
    assert.ok(await page.$(single), "Escape closes only the (i) info popover");
    assert.equal(await h.label(singleConfirm), "Set globally");
    assert.equal(await page.$eval(singleConfirm, (e) => e.disabled), false);
    assert.match(await page.$eval(singleConfirm, (e) => e.className), /danger-solid/, "SET GLOBAL is confirmed in the danger tone");
    await page.screenshot({ path: path.join(h.shots, "config-change.png") });
    // At 390 px the sheet fits the screen (no sideways scroll inside or outside it).
    await page.setViewport({ width: 390, height: 844 });
    await pause(200);
    const fit = await page.$eval(single, (d) => ({ width: d.getBoundingClientRect().width, scroll: d.scrollWidth - d.clientWidth }));
    assert.ok(fit.width <= 390 && fit.scroll <= 0, `the sheet fits at 390 px: ${JSON.stringify(fit)}`);
    await page.screenshot({ path: path.join(h.shots, "config-change-390.png") });
    await page.setViewport({ width: 1440, height: 1000 });
    await pause(150);
    // Switching mode plans again: the statement follows.
    await page.click(`${single} input[value=persist]`);
    await page.waitForFunction(() => document.querySelector("dialog.variable-sheet .variable-statement")?.textContent === "SET PERSIST max_connections = 300;");
    assert.equal(await h.label(singleConfirm), "Set and persist");
    assert.equal(await text(`${single} .eyebrow`), "SET PERSIST");
    await page.click(`${single} input[value=global]`);
    await page.waitForFunction(() => document.querySelector("dialog.variable-sheet .variable-statement")?.textContent === "SET GLOBAL max_connections = 300;");
    // Escape sends nothing and is recorded as declined, with the statement shown.
    await page.keyboard.press("Escape");
    await page.waitForFunction(() => !document.querySelector("dialog.variable-sheet"));
    assert.equal(applied.length, writesAtStart);
    await page.waitForFunction(() => document.activeElement?.dataset?.change === "max_connections");
    let records = [];
    for (let i = 0; i < 50 && records.length < auditsAtStart + 1; i++) {
      records = await audit();
      if (records.length < auditsAtStart + 1) await pause(100);
    }
    assert.equal(records.length, auditsAtStart + 1, "Escape adds one declined audit");
    assert.equal(records[0].status, "declined");
    assert.equal(records[0].operation, "set_global");
    assert.deepEqual(records[0].statements, ["/*myflames:variable*/ SET GLOBAL max_connections = 300"]);

    // Every cancellation is audited, including an initial read that is still
    // pending or failed, a pending plan, and a refused or failed plan.
    variableReply = (body) => ({ status: 200, body: fx(body.name).variable, delay: 600 });
    await page.click('.view-inspector button[data-change="max_connections"]');
    await page.waitForSelector(single);
    await cancelAndAudit({ requested: "" });
    variableReply = () => ({ status: 400, body: { error: "Variable read failed" } });
    await openChange("max_connections");
    assert.match(await text(`${single} [role=alert]`), /Variable read failed/);
    await cancelAndAudit({ requested: "", key: "Cancel" });
    variableReply = null;

    planReply = (body) => ({ status: 200, body: planFor(body), delay: 600 });
    await openChange("max_connections");
    assert.equal(await statement(), "", "no statement has been reviewed before the plan arrives");
    await cancelAndAudit({ requested: "151" });
    planReply = null;

    await openChange("max_connections");
    await page.waitForSelector(`${single} .variable-statement`);
    planReply = (body) => ({ status: 200, body: planFor(body), delay: 600 });
    await page.click(`${single} input[value=persist]`);
    await setValue("max_connections", "401");
    assert.equal(await statement(), "", "a previous statement disappears as the intent changes");
    await cancelAndAudit({ operation: "set_persist", requested: "401", key: "Cancel" });
    planReply = (body) => body.value === "451"
      ? { status: 400, body: { error: "Plan read failed" } }
      : { status: 200, body: planFor(body) };
    await openChange("max_connections");
    await page.waitForSelector(`${single} .variable-statement`);
    await setValue("max_connections", "451");
    await page.waitForFunction(() => /Plan read failed/.test(document.querySelector("dialog.variable-sheet")?.textContent || ""));
    await cancelAndAudit({ requested: "451" });

    planReply = (body) => ({ status: 200, body: {
      ...planFor(body), status: "refused", statement: null, expect: null,
      problems: [{ code: "invalid_value", message: "Value rejected during planning" }],
    } });
    await openChange("max_connections");
    await page.waitForFunction(() => /Value rejected during planning/.test(document.querySelector("dialog.variable-sheet")?.textContent || ""));
    await cancelAndAudit({ requested: "151", key: "Cancel" });
    planReply = null;
    assert.equal(applied.length, writesAtStart, "all cancellation paths send no write");

    // The initial read is 151, but the reviewed plan sees 205 with another
    // source and read time. The facts must be the same snapshot as expect.
    planReply = (body) => {
      const p = planFor(body);
      p.before.global = "205";
      p.expect.global_value = "205";
      Object.assign(p.variable, { global_value: "205", set_by: "SET GLOBAL", source: "DYNAMIC", read_at: "2026-10-15T14:31:00+00:00" });
      return { status: 200, body: p };
    };
    await openChange("max_connections");
    await page.waitForFunction((b) => !document.querySelector(b)?.disabled, {}, singleConfirm);
    const reviewedFacts = await text(`${single} .variable-facts`);
    assert.match(reviewedFacts, /Global before205.*Global sourceSET GLOBAL \(DYNAMIC\).*Read atread /s);
    assert.equal(await page.$eval(`${single} .variable-facts time`, e => e.title), "2026-10-15T14:31:00+00:00");
    assert.doesNotMatch(reviewedFacts, /151|default|COMPILED/);
    await page.screenshot({ path: path.join(h.shots, "config-change-reviewed.png") });
    // A fresh plan may report a present SQL NULL. That is different from an
    // absent entry and from a persisted entry that could not be read.
    planReply = (body) => {
      const p = planFor(body);
      p.before.persisted_state = { state: "present", present: true, value: null };
      p.variable.persisted = { ...p.variable.persisted, present: true, value: null };
      p.variable.read_at = "2026-10-15T14:32:00+00:00";
      return { status: 200, body: p };
    };
    await setValue("max_connections", "152");
    await page.waitForFunction((b) => !document.querySelector(b)?.disabled, {}, singleConfirm);
    assert.match(await text(`${single} .variable-facts`), /mysqld-auto\.cnfSQL NULL.*Read atread /s);
    assert.equal(await page.$eval(`${single} .variable-facts time`, e => e.title), "2026-10-15T14:32:00+00:00");
    planReply = (body) => {
      const p = planFor(body);
      p.before.global = "205";
      p.expect.global_value = "205";
      p.variable.global_value = "205";
      return { status: 200, body: p };
    };
    await setValue("max_connections", "151");
    await page.waitForFunction((b) => !document.querySelector(b)?.disabled, {}, singleConfirm);
    const reviewedCancel = await cancelAndAudit({ requested: "151", statements: ["/*myflames:variable*/ SET GLOBAL max_connections = 151"] });
    assert.equal(reviewedCancel.target.global_value, "205", "audit uses the newly reviewed snapshot");
    planReply = null;

    // Confirm: one apply with the expect identity; the answer shows before and after; the row is read again.
    const reads = state.seen.length;
    await openChange("max_connections");
    await setValue("max_connections", "300");
    await page.waitForFunction(() => document.querySelector("dialog.variable-sheet .variable-statement")?.textContent === "SET GLOBAL max_connections = 300;");
    await page.waitForFunction((b) => !document.querySelector(b)?.disabled, {}, singleConfirm);
    await page.click(singleConfirm);
    await page.waitForSelector(`${view} .variable-result[data-status=changed]`);
    await page.waitForFunction(() => !document.querySelector("dialog.variable-sheet"));
    assert.equal(applied.length, writesAtStart + 1);
    assert.equal(applied[writesAtStart].confirmed, true);
    assert.equal(applied[writesAtStart].mode, "global");
    assert.equal(applied[writesAtStart].value, "300");
    assert.equal(applied[writesAtStart].expect.statement, "SET GLOBAL max_connections = 300");
    assert.equal(applied[writesAtStart].expect.global_value, "151");
    const result = await text(`${view} .variable-result`);
    assert.match(result, /Changed\. max_connections, now only\./);
    assert.match(result, /Global151 → 300/);
    assert.equal(await page.evaluate(() => document.activeElement?.classList.contains("variable-result")), true, "the answer is focused");
    await (await page.$(".server-place")).screenshot({ path: path.join(h.shots, "config-changed.png") });
    for (let i = 0; i < 50 && state.seen.length === reads; i++) await pause(50);
    assert.equal(state.seen.length, reads + 1, "the configuration is read again after the change");
    await page.click(`${view} .variable-result .text-button`);
    await page.waitForFunction(() => !document.querySelector(".variable-result"));

    // A read-only MySQL variable: Change at next restart, SET PERSIST_ONLY only.
    await h.select(row("innodb_log_file_size"));
    assert.equal(await text('.view-inspector button[data-change="innodb_log_file_size"]'), "Change this parameter…");
    await openChange("innodb_log_file_size");
    assert.equal(await page.$(`${single} .variable-modes`), null, "single option is a fact, not a radio group");
    assert.equal(await text(`${single} .variable-mode-fact`), "Applies at the next restart; the running value stays");
    assert.equal(await text(`${single} .eyebrow`), "SET PERSIST_ONLY");
    await page.waitForSelector(`${single} .variable-statement`);
    assert.doesNotMatch(await text(`${single} .variable-field .hint`), /Sends /, "Sends appears only when typed text differs");
    await setValue("innodb_log_file_size", "64M");
    await page.waitForFunction(() => document.querySelector("dialog.variable-sheet .variable-statement")?.textContent === "SET PERSIST_ONLY innodb_log_file_size = 67108864;");
    assert.match(await text(`${single} .variable-field .hint`), /Sends 67,108,864 \(64\.0 MiB\)\./);
    const restart = await text(`${single} .variable-plan`);
    assert.match(restart, /SYSTEM_VARIABLES_ADMIN and PERSIST_RO_VARIABLES_ADMIN ✓/);
    assert.match(restart, /does not check the value of SET PERSIST_ONLY/);
    assert.equal(await h.label(singleConfirm), "Persist for next restart");
    await cancelAndAudit({ name: "innodb_log_file_size", operation: "set_persist_only", requested: "64M", statements: ["/*myflames:variable*/ SET PERSIST_ONLY innodb_log_file_size = 67108864"], key: "Cancel" });
    assert.equal(applied.length, writesAtStart + 1, "Cancel sends nothing");

    // ---- Change: MariaDB 11.4 has no PERSIST; the option file line is offered instead ----
    await refresh(mariadb);
    await h.select(row("max_connections"));
    await openChange("max_connections");
    assert.equal(await page.$(`${single} .variable-modes`), null, "single MariaDB option is a fact, not a radio group");
    assert.equal(await text(`${single} .variable-mode-fact`), "Applies now, until the server restarts");
    assert.equal(await text(`${single} .variable-facts dd`), "MariaDB 11.4.13");
    assert.equal(await page.$eval(`${single} .variable-facts dd`, e => e.title), "MariaDB 11.4.13-MariaDB-ubu2404");
    assert.doesNotMatch(await text(single), /has no SET PERSIST/);
    await page.waitForSelector(`${single} .variable-statement`);
    assert.equal(await page.$eval(singleConfirm, e => e.disabled), true);
    assert.equal(await h.label(singleConfirm), "No change");
    assert.doesNotMatch(await text(`${single} .variable-plan`), /Undo/);
    await setValue("max_connections", "300");
    await page.waitForFunction(() => document.querySelector("dialog.variable-sheet .variable-statement")?.textContent === "SET GLOBAL max_connections = 300;");
    assert.equal(await text(`${single} .variable-option-file .variable-label`), "Keep after restart: add to the option file");
    assert.equal(await text(`${single} .variable-plan .perf-sql pre`), "max_connections = 300", "the option file line to copy");
    assert.match(await text(`${single} .variable-permissions`), /ALL PRIVILEGES ✓/);
    assert.match(await page.$eval(`${single} .variable-permissions dd`, e => e.title), /CONNECTION ADMIN/);
    await page.screenshot({ path: path.join(h.shots, "config-change-mariadb.png") });
    await page.keyboard.press("Escape");
    await page.waitForFunction(() => !document.querySelector("dialog.variable-sheet"));
    // A read-only MariaDB variable: no runtime change, the option file line and a restart.
    await h.select(row("performance_schema"));
    assert.equal(await text('.view-inspector button[data-change="performance_schema"]'), "Change this parameter…");
    await openChange("performance_schema");
    assert.equal(await page.$(`${single} .variable-modes`), null, "no mode can change it now");
    assert.match(await text(`${single} .variable-note`), /read-only while the server runs\. It changes only at a restart\./);
    assert.equal(await page.$eval(`${single} #variable-value-performance_schema`, e => e.getAttribute("role")), "switch");
    await page.click(`${single} #variable-value-performance_schema`);
    assert.equal(await page.$eval(`${single} #variable-value-performance_schema`, e => e.getAttribute("aria-checked")), "true");
    assert.equal(applied.length, writesAtStart + 1, "a boolean toggle only changes a draft");
    await page.waitForFunction(() => /restart the server/.test(document.querySelector("dialog.variable-sheet .variable-alternative")?.textContent || ""));
    assert.equal(await text(`${single} h2`), "Change performance_schema at the next restart?");
    assert.equal(await text(`${single} .eyebrow`), "OPTION FILE");
    assert.equal(await page.$(`${single} .variable-problems`), null, "the reason is said once, in the note");
    assert.equal(await page.$(`${single} .variable-policy`), null, "nothing to send, so no policy line");
    assert.equal(await text(`${single} .variable-alternative .perf-sql pre`), "performance_schema = ON");
    assert.equal(await page.$eval(singleConfirm, (e) => e.disabled), true);
    assert.equal(await h.label(singleConfirm), "No change at runtime");
    await page.screenshot({ path: path.join(h.shots, "config-change-readonly.png") });
    await page.keyboard.press("Escape");
    await page.waitForFunction(() => !document.querySelector("dialog.variable-sheet"));
    assert.equal(applied.length, writesAtStart + 1);

    // Session offers an editor handoff, using the planning connection value
    // only as a snapshot. It must never execute through variable/apply.
    const nullableReport = structuredClone(mysql);
    nullableReport.parameters.items.push({ ...mysql.parameters.items.find(p => p.name === "max_connections"),
      name: "character_set_results", type: "string", value: "latin1", default: "utf8mb4", scope: "both", checks: [] });
    await refresh(nullableReport);
    await h.select(row("character_set_results"));
    await openChange("character_set_results");
    await page.waitForFunction(() => document.querySelector("dialog.variable-sheet .variable-statement"));
    assert.equal(await page.$(`${single} .variable-modes`), null, "a session-only change shows a fact, not a radio group");
    assert.equal(await text(`${single} .variable-mode-fact`), "Applies to the Query editor tab’s session");
    assert.match(await text(`${single} .variable-facts`), /Planning session valuelatin1.*Read atread /s);
    assert.equal(await page.$eval(`${single} .variable-facts time`, e => e.title), "2026-10-15T14:30:00+00:00");
    assert.doesNotMatch(await text(`${single} .variable-facts`), /Global before|Global source|utf8mb4/);
    const nullChoice = `${single} .variable-field input[type=checkbox]`;
    assert.equal(await page.$eval(nullChoice, (e) => e.checked), false);
    await setValue("character_set_results", "NULL");
    await page.waitForFunction(() => document.querySelector("dialog.variable-sheet .variable-statement")?.textContent === "SET SESSION character_set_results = 'NULL';");
    assert.equal(planned.at(-1).value, "NULL", "typing NULL sends text");
    await page.click(nullChoice);
    await page.waitForFunction(() => document.querySelector("dialog.variable-sheet .variable-statement")?.textContent === "SET SESSION character_set_results = NULL;");
    assert.equal(planned.at(-1).value, null, "the explicit choice sends JSON null");
    assert.equal(await page.$eval(`${single} #variable-value-character_set_results`, (e) => e.disabled), true);
    await page.setViewport({ width: 390, height: 844 });
    const nullableFit = await page.$eval(single, (d) => ({ width: d.getBoundingClientRect().width, scroll: d.scrollWidth - d.clientWidth }));
    assert.ok(nullableFit.width <= 390 && nullableFit.scroll <= 0, "SQL NULL controls fit at 390 px");
    await page.screenshot({ path: path.join(h.shots, "config-change-null-390.png") });
    await page.setViewport({ width: 1440, height: 1000 });
    assert.equal(await h.label(singleConfirm), "Open in Query editor");
    assert.match(await text(single), /current Query editor tab without running/);
    assert.doesNotMatch(await text(`${single} .variable-plan`), /Changes this myflames session/);
    const writesBeforeHandoff = applied.length, auditBeforeHandoff = (await audit()).length;
    // The shell wires the handoff: the statement lands in the current Query
    // editor tab, selected, and nothing runs.
    assert.equal(await page.$eval(singleConfirm, e => e.disabled), false);
    await page.click(singleConfirm);
    await page.waitForSelector(".query-lab:not([hidden]) .editor-toolbar, .query-lab .editor-toolbar", { visible: true });
    await page.waitForFunction(() => {
      const e = document.querySelector('[aria-label="SQL editor"]');
      return !!e && e.value.endsWith("SET SESSION character_set_results = NULL;") &&
        e.value.slice(e.selectionStart, e.selectionEnd) === "SET SESSION character_set_results = NULL";
    });
    assert.equal(state.other.some(r => r.path === "/api/editor/run"), false);
    await h.server(); await h.view("config");
    await page.waitForFunction(() => !document.querySelector("dialog.variable-sheet"));
    assert.equal(applied.length, writesBeforeHandoff, "Session never sends variable/apply");
    assert.equal((await audit()).length, auditBeforeHandoff, "opening or cancelling an SQL draft is not a write attempt");

    // A sent write whose persisted value cannot be read is not "nothing sent".
    await refresh(mysql);
    await h.select(row("max_connections"));
    await openChange("max_connections");
    await setValue("max_connections", "300");
    await page.click(`${single} input[value=persist]`);
    await page.waitForFunction(() => document.querySelector("dialog.variable-sheet .variable-statement")?.textContent === "SET PERSIST max_connections = 300;");
    applyReply = () => ({ status: 200, body: {
      ...variables["mysql:max_connections"].change, mode: "persist", status: "applied_unverified",
      message: "The statement succeeded, but the persisted value could not be read.",
      before: { global: "151", session: null, persisted: null, persisted_state: { state: "absent", present: false, value: null } },
      after: { global: "300", session: null, persisted: null, persisted_state: { state: "unreadable", present: null, value: null } },
    } });
    await page.click(singleConfirm);
    await page.waitForSelector(`${view} .variable-result[data-status=applied_unverified]`);
    const unverified = await text(`${view} .variable-result`);
    assert.match(unverified, /Applied; verification incomplete\./);
    assert.match(unverified, /mysqld-auto\.cnfno value → not readable/);
    assert.doesNotMatch(unverified, /Nothing was sent|SQL NULL/);
    await page.screenshot({ path: path.join(h.shots, "config-change-unverified.png") });
    await h.idle(view);
    await page.click(`${view} .variable-result .text-button`);
    applyReply = null;

    // RESET PERSIST opens from its own inspector trigger, with no value field.
    // Model a present entry on the same recorded variable, without changing
    // the base fixtures or the batch test metadata.
    const persistedReport = structuredClone(mysql);
    persistedReport.parameters.items.find(p => p.name === "max_connections").persisted = true;
    variableReply = body => {
      const v = variableFor(body.name);
      v.persisted = { ...v.persisted, present: true, value: "275" };
      v.modes.reset_persist.available = true;
      return { status: 200, body: v };
    };
    planReply = body => {
      const p = planFor(body);
      p.variable = variableReply(body).body;
      p.before.persisted = "275";
      p.before.persisted_state = { state: "present", present: true, value: "275" };
      p.expect.persisted_value = "275";
      p.undo = ["SET PERSIST_ONLY max_connections = 275;"];
      p.effect = { now: false, after_restart: true, needs_restart: false,
        text: "Removes max_connections from mysqld-auto.cnf. The running value stays; after a restart the server uses the option files or its default." };
      return { status: 200, body: p };
    };
    await refresh(persistedReport); await h.select(row("max_connections"));
    async function openReset() {
      await page.click('.view-inspector [data-reset="max_connections"]');
      await page.waitForSelector(`${single} .variable-statement`);
      await page.waitForFunction(s => !document.querySelector(s).disabled, {}, singleConfirm);
    }
    assert.equal(await text('.view-inspector [data-reset="max_connections"]'), "Reset persisted value…");
    await openReset();
    assert.equal(await text(`${single} h2`), "Remove max_connections from mysqld-auto.cnf?");
    assert.equal(await text(`${single} .eyebrow`), "RESET PERSIST");
    assert.equal(await page.$(`${single} .variable-field`), null);
    assert.equal(await statement(), "RESET PERSIST max_connections;");
    assert.equal(planned.at(-1).value, null);
    assert.match(await text(`${single} .variable-plan`), /The running value stays.*option files or its default/s);
    assert.equal(await h.label(singleConfirm), "Remove persisted value");
    await cancelAndAudit({ operation: "reset_persist", requested: null,
      statements: ["/*myflames:variable*/ RESET PERSIST max_connections"], key: "Cancel" });
    await openReset();
    const resetPlan = structuredClone(planReply(planned.at(-1)).body);
    const writesBeforeReset = applied.length;
    applyReply = () => ({ status: 200, body: { ...variableFixture.change, mode: "reset_persist",
      statement: "RESET PERSIST max_connections", message: "Removed max_connections from mysqld-auto.cnf. The running value stays.",
      before: resetPlan.before, after: { global: "151", session: null, persisted: null,
        persisted_state: { state: "absent", present: false, value: null } } } });
    await page.click(singleConfirm);
    await page.waitForSelector(`${view} .variable-result[data-status=changed]`);
    assert.equal(applied.length, writesBeforeReset + 1);
    assert.deepEqual(applied.at(-1).expect, resetPlan.expect);
    assert.equal(applied.at(-1).confirmed, true);
    assert.equal(applied.at(-1).mode, "reset_persist");
    assert.equal(applied.at(-1).value, null);
    assert.match(await text(`${view} .variable-result`), /mysqld-auto\.cnf275 → no value/);
    assert.doesNotMatch(await text(`${view} .variable-result`), /Global151 →/);
    await h.idle(view); await page.click(`${view} .variable-result .text-button`);
    variableReply = null; planReply = null; applyReply = null;
    await refresh(mysql);

    // A denied mode cannot lock the Change entry: another mode may work.
    const sysVarGrant = "GRANT SYSTEM_VARIABLES_ADMIN ON *.* TO 'root'@'localhost';";
    await h.setPrivileges({ set_global: privilegeAnswer("denied", "SYSTEM_VARIABLES_ADMIN", { grant_sql: sysVarGrant }),
      set_persist: privilegeAnswer("denied", "SYSTEM_VARIABLES_ADMIN", { grant_sql: sysVarGrant }),
      reset_persist: privilegeAnswer("denied", "SYSTEM_VARIABLES_ADMIN", { grant_sql: sysVarGrant }),
      set_session_restricted: privilegeAnswer("denied", "SESSION_VARIABLES_ADMIN"),
      config: privilegeAnswer("denied", "PROCESS", { grey_out: false }) });
    assert.equal(await page.$eval(`${view} [data-action=refresh]`, e => e.disabled), false);
    await h.select(row("max_connections"));
    assert.equal(await page.$eval('.view-inspector button[data-change="max_connections"]', e => e.disabled), false, "review stays available when a generic mode is denied");
    for (const [mode, wanted] of [["global", "denied"], ["persist", "allowed"], ["persist_only", "unknown"], ["reset_persist", "denied"]]) {
      planReply = body => {
        const p = planFor(body);
        p.privileges = { need: "SYSTEM_VARIABLES_ADMIN", note: "", checked: wanted !== "unknown",
          allowed: wanted === "allowed" ? true : wanted === "denied" ? false : null, via: null };
        p.variable.modes.reset_persist.available = true;
        return { status: 200, body: p };
      };
      await openChange("max_connections");
      await page.waitForSelector(`${single} .variable-permissions`);
      if (mode === "global") {
        await setValue("max_connections", "300");
        await page.waitForFunction((s) => document.querySelector(`${s} .variable-statement`)?.textContent === "SET GLOBAL max_connections = 300;", {}, single);
      } else {
        await page.click(`${single} input[value=${mode}]`);
        await page.waitForFunction((s, m) => document.querySelector(`${s} .variable-modes input:checked`)?.value === m, {}, single, mode);
        await page.waitForFunction((s, prefix) => document.querySelector(`${s} .variable-statement`)?.textContent.startsWith(prefix), {}, single, mode === "reset_persist" ? "RESET PERSIST" : VERB[mode]);
      }
      await assertPrivilege(page, singleConfirm, wanted, wanted === "denied" ? "SYSTEM_VARIABLES_ADMIN" : undefined, { unverifiedBadge: false });
      assert.equal(await page.$(`${single} button .privilege-unverified`), null, "permission status stays in the dialog body");
      assert.match(await text(`${single} .variable-permissions`), /SYSTEM_VARIABLES_ADMIN/);
      if (wanted === "unknown") assert.match(await text(`${single} .variable-permissions`), /SYSTEM_VARIABLES_ADMIN \(unverified\)/);
      if (wanted === "unknown") {
        for (const appearance of ["light", "dark"]) for (const width of [1440, 390]) {
          await page.emulateMediaFeatures([{ name: "prefers-color-scheme", value: appearance }]);
          await page.setViewport({ width, height: 1000 });
          await page.screenshot({ path: path.join(h.shots, `config-review-permissions-${appearance}-${width}.png`) });
        }
        await page.setViewport({ width: 1440, height: 1000 });
        await page.emulateMediaFeatures([{ name: "prefers-color-scheme", value: "light" }]);
      }
      if (wanted === "denied") {
        const before = applied.length;
        await page.click(singleConfirm);
        await page.waitForSelector(`${single} .why-disabled:popover-open`, { visible: true });
        const why = await page.$eval(`${single} .why-disabled:popover-open`, e => ({
          text: e.textContent || "",
          grant: e.querySelector(".ops-pre code")?.textContent || "",
        }));
        assert.match(why.text, /SYSTEM_VARIABLES_ADMIN/);
        assert.match(why.text, /Run it as an administrator, then Refresh\./);
        assert.equal(why.grant, sysVarGrant);
        assert.equal(applied.length, before, "a denied mode sends no write");
        // Escape closes only the message and returns focus to the confirm button.
        await page.keyboard.press("Escape");
        await page.waitForFunction(() => !document.querySelector(".why-disabled:popover-open"));
        assert.ok(await page.$(`${single}[open]`), "Escape from message keeps the variable sheet open");
        assert.equal(await page.$eval(singleConfirm, b => document.activeElement === b), true,
          "Escape returns focus to the disabled Config SET confirm button");
        await page.keyboard.press("Enter");
        await page.waitForSelector(`${single} .why-disabled:popover-open`, { visible: true });
        assert.equal(applied.length, before, "Enter on a denied Config SET sends no write");
        // V9: Copy works inside the modal dialog without modal inertness blocking it,
        // and double-click + Enter/Space bursts on Confirm send 0 applies.
        if (mode === "global") {
          await page.evaluate(() => {
            window.__configCopied = [];
            Object.defineProperty(navigator, "clipboard", {
              configurable: true,
              value: { writeText: (t) => { window.__configCopied.push(t); return Promise.resolve(); } },
            });
          });
          await page.click(`${single} .why-disabled:popover-open .ops-commands button`);
          await page.waitForFunction((s) => /Copied\./.test(document.querySelector(`${s} .why-disabled:popover-open .ops-commands [role=status]`)?.textContent || ""), {}, single);
          assert.equal(await page.evaluate(() => window.__configCopied.at(-1)), sysVarGrant, "V9: Copy inside Config SET modal returns exact grant_sql");
        }
        await page.click(`${single} .why-disabled:popover-open .why-disabled-close`);
        await page.waitForFunction(() => !document.querySelector(".why-disabled:popover-open"));
        assert.equal(await page.$eval(singleConfirm, b => document.activeElement === b), true,
          "Close returns focus to the disabled Config SET confirm button");
        if (mode === "global") {
          await page.click(singleConfirm, { clickCount: 2 });
          await page.focus(singleConfirm);
          for (const k of ["Enter", "Space", "Enter", "Space", "Enter"]) await page.keyboard.press(k);
          await pause(150);
          assert.equal(applied.length, before, "V9: double click + Enter/Space burst on denied Config SET confirm sends 0 applies");
          if (await page.$(`${single} .why-disabled:popover-open`)) {
            await page.keyboard.press("Escape");
            await page.waitForFunction(() => !document.querySelector(".why-disabled:popover-open"));
          }
          // V6: switching from denied global mode to session mode unmounts
          // PrivilegeConfirmLabel and restores the confirm button's attributes.
          // (max_connections is global-only in the base fixture; enable session
          // mode on the mock variable + plan here to exercise the live mode transition.)
          variableReply = body => {
            const v = variableFor(body.name);
            v.modes.session.available = true;
            v.modes.reset_persist.available = true;
            return { status: 200, body: v };
          };
          planReply = body => {
            const p = planFor(body);
            p.privileges = body.mode === "session"
              ? { need: "no privilege", note: "", checked: true, allowed: true, via: "no privilege needed" }
              : { need: "SYSTEM_VARIABLES_ADMIN", note: "", checked: true, allowed: false, via: null };
            p.variable.modes.session.available = true;
            p.variable.modes.reset_persist.available = true;
            return { status: 200, body: p };
          };
          await page.keyboard.press("Escape");
          await page.waitForFunction(() => !document.querySelector("dialog.variable-sheet"));
          await openChange("max_connections");
          await page.waitForSelector(`${single} .variable-statement`);
          await setValue("max_connections", "300");
          await page.waitForFunction((s) => document.querySelector(s)?.getAttribute("aria-disabled") === "true", {}, singleConfirm);
          await page.click(`${single} input[value=session]`);
          await page.waitForFunction((s) => document.querySelector(`${s} .variable-modes input:checked`)?.value === "session", {}, single);
          await page.waitForFunction((s) => document.querySelector(`${s} .variable-statement`)?.textContent.startsWith("SET SESSION"), {}, single);
          const sessionBtn = await page.$eval(singleConfirm, (b) => ({
            ariaDisabled: b.getAttribute("aria-disabled"),
            privilegeState: b.getAttribute("data-privilege-state"),
            title: b.getAttribute("title"),
            describedBy: b.getAttribute("aria-describedby"),
            hasClass: b.classList.contains("privilege-action"),
            whyReason: b.getAttribute("data-why-reason"),
            whyGrant: b.getAttribute("data-why-grant"),
          }));
          assert.deepEqual(sessionBtn, {
            ariaDisabled: null,
            privilegeState: null,
            title: null,
            describedBy: null,
            hasClass: false,
            whyReason: null,
            whyGrant: null,
          }, "V6: switching VariableSheet to session mode restores confirm button attributes");
          variableReply = null;
        }
      }
      await page.keyboard.press("Escape");
      await page.waitForFunction(() => !document.querySelector("dialog.variable-sheet"));
    }
    // S-F1 (Config SET): when focus is inside WhyDisabled (S1: on GRANT text;
    // S2: on Close) and the confirm gate opens, focus never moves to the
    // enabled confirm button (moves to Cancel or dialog instead) and one
    // Enter / Space sends 0 /api/live/variable/apply requests.
    for (const [label, key, targetFocus] of [
      ["S1", "Enter", "pre"],
      ["S2", "Space", "close"],
    ]) {
      planReply = (body) => {
        const p = planFor(body);
        const allow = body.mode === "persist";
        p.privileges = {
          need: "SYSTEM_VARIABLES_ADMIN",
          note: "",
          checked: true,
          allowed: allow,
          via: allow ? "SYSTEM_VARIABLES_ADMIN" : null,
        };
        return { status: 200, delay: allow ? 250 : 40, body: p };
      };
      await openChange("max_connections");
      await page.waitForSelector(`${single} .variable-statement`);
      await setValue("max_connections", "300");
      await page.waitForFunction((s) => {
        const b = document.querySelector(s);
        return !!b && !b.disabled && b.getAttribute("aria-disabled") === "true";
      }, {}, singleConfirm);
      await page.focus(singleConfirm);
      await page.keyboard.press("Enter");
      await page.waitForSelector(`${single} .why-disabled:popover-open`, { visible: true });
      if (targetFocus === "pre") {
        await page.keyboard.press("Tab");
        assert.equal(await page.evaluate(() => document.activeElement?.tagName), "PRE", `Config ${label}: focus moved to GRANT text`);
      } else {
        await page.focus(`${single} .why-disabled:popover-open .why-disabled-close`);
        assert.equal(await page.evaluate(() => document.activeElement?.getAttribute("aria-label")), "Close", `Config ${label}: focus moved to Close`);
      }
      const writesBefore = applied.length;
      // Switch mode without pointerdown outside the popover so focus stays
      // inside WhyDisabled until the gate change closes it.
      await page.evaluate((s) => {
        const radio = document.querySelector(`${s} input[value=persist]`);
        radio?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
      }, single);
      await page.waitForFunction(() => !document.querySelector(".why-disabled:popover-open"));
      await page.waitForFunction((s) => {
        const b = document.querySelector(s);
        return !!b && !b.disabled && b.getAttribute("aria-disabled") === "false";
      }, { timeout: 5000 }, singleConfirm);
      const focusAfter = await page.evaluate((s) => {
        const a = document.activeElement;
        return {
          isConfirm: !!a?.matches(s),
          isBody: !a || a === document.body,
          text: (a?.textContent || "").trim(),
        };
      }, singleConfirm);
      assert.equal(focusAfter.isConfirm, false, `Config S-F1 ${label}: focus never moves onto enabled confirm (${JSON.stringify(focusAfter)})`);
      assert.equal(focusAfter.isBody, false, `Config S-F1 ${label}: focus never drops to body`);
      await page.keyboard.press(key);
      await pause(300);
      assert.equal(applied.length, writesBefore, `Config S-F1 ${label}: one ${key} after gate opens sends 0 /api/live/variable/apply requests`);
      if (await page.$(single)) {
        await page.keyboard.press("Escape");
        await page.waitForFunction(() => !document.querySelector("dialog.variable-sheet"));
      }
    }
    planReply = null;
    // A refused plan must still explain permissions, without an apply action.
    planReply = body => {
      const p = planFor(body);
      p.status = "refused";
      p.privileges = { need: "SYSTEM_VARIABLES_ADMIN", note: "", checked: true, allowed: false, via: null };
      p.problems = [{ code: "privilege_denied", message: "The connected account lacks the required privilege." }];
      return { status: 200, body: p };
    };
    await openChange("max_connections");
    await page.waitForSelector(`${single} .variable-permissions`);
    assert.match(await text(`${single} .variable-permissions`), /Missing SYSTEM_VARIABLES_ADMIN/);
    assert.equal(await page.$eval(singleConfirm, e => e.disabled), true);
    assert.equal(await page.$(`${single} button .privilege-unverified`), null);
    const writesBeforeRefused = applied.length;
    await page.click(singleConfirm);
    assert.equal(applied.length, writesBeforeRefused);
    await page.keyboard.press("Escape");
    await page.waitForFunction(() => !document.querySelector("dialog.variable-sheet"));
    planReply = null;
    // A plan refused by the connection policy cannot send its ready SQL.
    planReply = body => ({ status: 200, body: { ...planFor(body),
      policy: { action: "refuse", tone: "danger", title: "Read-only connection", text: "This connection is read-only." },
      problems: [{ code: "read_only", message: "This connection is read-only." }] } });
    await openChange("max_connections");
    await page.waitForSelector(`${single} .variable-problems`);
    assert.match(await text(`${single} .variable-problems`), /This connection is read-only/);
    assert.equal(await page.$eval(singleConfirm, e => e.disabled), true);
    const writesBeforePolicy = applied.length;
    await page.click(singleConfirm);
    assert.equal(applied.length, writesBeforePolicy);
    await cancelAndAudit({ requested: "151", statements: ["/*myflames:variable*/ SET GLOBAL max_connections = 151"] });
    planReply = null;
    // Drafting SESSION SQL does not use the generic restricted-session gate.
    await refresh(nullableReport); await h.select(row("character_set_results"));
    await openChange("character_set_results");
    await page.waitForFunction(() => document.querySelector("dialog.variable-sheet .variable-statement"));
    assert.equal(await h.label(singleConfirm), "Open in Query editor");
    assert.equal(await page.$eval(singleConfirm, e => e.getAttribute("aria-disabled")), null);
    const writesBeforeCancel = applied.length, auditBeforeCancel = (await audit()).length;
    await page.keyboard.press("Escape");
    await page.waitForFunction(() => !document.querySelector("dialog.variable-sheet"));
    assert.equal(applied.length, writesBeforeCancel);
    assert.equal((await audit()).length, auditBeforeCancel);
    await refresh(mysql);
    await h.setPrivileges({});

    useSingleFixtures = false;
    await back();
  }

  // Saved read-only connections still auto-load their catalog; Edit explains
  // the connection policy instead of pretending a missing privilege is known.
  await page.evaluate(async () => {
    const token = (await (await fetch("/api/auth/session", { method: "POST", headers: { "Content-Type": "application/json", "X-Myflames-Bootstrap": "1", "X-Myflames-Token": localStorage.getItem("myflames.session-proof") || "" }, body: "{}" })).json()).token;
    for (const value of [
      { name: "Read only", host: "readonly.local", port: 3306, user: "reader", database: "", ssl_mode: "PREFERRED", ssl_ca: "", type: "production", read_only: true },
      { name: "Staging", host: "staging.local", port: 3306, user: "dev", database: "", ssl_mode: "PREFERRED", ssl_ca: "", type: "production", read_only: false },
      ...["A", "B"].map(letter => ({ name: `Tunnel ${letter}`, host: "127.0.0.1", port: 3306, user: "dev", database: "",
        ssl_mode: "PREFERRED", ssl_ca: "", type: "production", read_only: false,
        ssh_host: `bastion-${letter.toLowerCase()}`, ssh_user: "deploy", ssh_port: 2222 })),
    ]) await fetch("/api/profiles/save", { method: "POST", headers: { "Content-Type": "application/json", "X-Myflames-Token": token }, body: JSON.stringify({ value }) });
  });
  await page.reload({ waitUntil: "networkidle0" }); await h.server(); await h.view("config"); await page.waitForSelector(`${view} .summary-line`); await h.idle(view);
  const initialConnection = await connectionOption(page, "Staging");
  await chooseConnection(page, initialConnection);
  await h.refresh();
  await page.waitForFunction(v => !document.querySelector(`${v}[data-other-connection=true]`) && !document.querySelector(`${v} .spinner`), {}, view);
  await h.select(row("max_connections"));
  const readonly = await connectionOption(page, "Read only");
  await chooseConnection(page, readonly);
  await page.waitForSelector(`${view}[data-other-connection=true]`);
  assert.equal(await page.$eval(`${view} [data-action="edit-parameters"]`, e => e.disabled), true);
  assert.equal(await page.$eval('.view-inspector [data-change="max_connections"]', e => e.disabled), true);
  assert.match(await page.$eval('.view-inspector [data-change="max_connections"]', e => e.title), /refresh to load this server/);
  // Revealed, the row menu's "Edit parameter value…" is off with the same
  // reason as the inspector's Change button (one blocker for both).
  await page.click(`${view} [data-action="other-connection-show"]`);
  await page.waitForSelector(`${view} .other-connection`, { visible: true });
  const changeReason = await page.$eval('.view-inspector [data-change="max_connections"]', e => e.title);
  await back();
  await page.click(`${row("max_connections")} td`, { button: "right" });
  await page.waitForSelector(".context-menu[role=menu]");
  const editItem = await page.$$eval(".context-menu [role=menuitem]", items => {
    const b = items.find(e => e.textContent.startsWith("Edit parameter value"));
    return b ? { off: b.disabled || b.getAttribute("aria-disabled") === "true", title: b.getAttribute("title") || "" } : null;
  });
  assert.ok(editItem, "the row menu offers Edit parameter value…");
  assert.equal(editItem.off, true, "Edit parameter value… is off on another server's report");
  assert.equal(editItem.title, changeReason, "the menu item and the button give one reason");
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector(".context-menu[role=menu]"));
  await h.view("health"); await h.view("config");
  await page.waitForFunction(v => !document.querySelector(`${v}[data-other-connection=true]`) && !document.querySelector(`${v} .spinner`), {}, view);
  assert.equal(await page.$eval(`${view} [data-action="edit-parameters"]`, e => e.disabled), true);
  assert.match(await page.$eval(`${view} [data-action="edit-parameters"]`, e => e.title), /read-only/);
  await h.select(row("max_connections"));
  assert.equal(await page.$eval('.view-inspector [data-change="max_connections"]', e => e.disabled), true);
  assert.match(await page.$eval('.view-inspector [data-change="max_connections"]', e => e.title), /read-only/);

  // A connection change while a sheet is open locks the original review.
  // Dispatch the real picker action programmatically to model an external
  // switch while the modal makes the surrounding controls inert.
  await chooseConnection(page, initialConnection); await h.refresh(); await h.idle(view);
  await page.waitForFunction(v => !document.querySelector(`${v}[data-other-connection=true]`), {}, view);
  useSingleFixtures = true;
  await h.select(row("max_connections")); await openChange("max_connections");
  await page.waitForSelector(`${single} .variable-statement`);
  const originalConnection = structuredClone(planned.at(-1).connection), writesBeforeSwitch = applied.length;
  await page.$eval('.window-toolbar .connection-pill', e => e.click());
  await page.waitForSelector('.window-toolbar .picker-choice[data-profile-id]');
  await page.$eval(`.window-toolbar .picker-choice[data-profile-id="${readonly}"]`, e => e.click());
  await page.waitForFunction(s => /connection in use changed after this sheet opened/.test(document.querySelector(s)?.textContent || ""), {}, single);
  assert.equal(await page.$eval(singleConfirm, e => e.disabled), true);
  await page.click(singleConfirm);
  assert.equal(applied.length, writesBeforeSwitch);
  await cancelAndAudit({ requested: "151", statements: ["/*myflames:variable*/ SET GLOBAL max_connections = 151"], focus: false });
  assert.deepEqual(declined.at(-1).connection, originalConnection, "the audit stays bound to the original connection");
  await page.keyboard.press("Escape");
  await h.idle(view); await waitFor(() => planningActive === 0, "all delayed plans settled");
  useSingleFixtures = false;
  // Undo keeps its original scope after another client removes a persisted
  // entry. An unavailable RESET PERSIST must never become SET GLOBAL = ''.
  await chooseConnection(page, initialConnection);
  const undoReport = structuredClone(mysql);
  const model = undoReport.parameters.items.find(p => p.name === "max_connections");
  undoReport.parameters.items.push({ ...model, name: "sql_mode", type: "string", value: "STRICT_TRANS_TABLES", checks: [] });
  objectAuditReply = body => {
    const answer = objectAuditFixture(body);
    if (body.key === "sql_mode") Object.assign(answer.body.records[0], { operation: "set_persist_only",
      target: { name: "sql_mode", mode: "persist_only", persisted_state: { state: "absent" } } });
    if (body.key === "max_connections") answer.body.records[0].target.global_value = null;
    return answer;
  };
  variableReply = body => {
    const v = variableFor(body.name);
    if (body.name === "sql_mode") {
      v.persisted.present = false;
      v.modes.reset_persist = { ...v.modes.reset_persist, available: false, reason: "No persisted entry remains." };
    } else v.nullable = true; // Synthetic metadata tests the NULL control only.
    return { status: 200, body: v };
  };
  await refresh(undoReport);
  await h.select(row("sql_mode")); await assertObjectHistory(page, "parameter");
  const plansBeforeRemovedUndo = planned.length, writesBeforeRemovedUndo = applied.length;
  await h.button("Undo…", '.view-inspector [data-object-changes="parameter"] ');
  await page.waitForFunction(s => /Cannot undo: No persisted entry remains\./.test(document.querySelector(s)?.textContent || ""), {}, single);
  assert.equal(await page.$eval(singleConfirm, e => e.disabled), true);
  assert.equal(await page.$(`${single} .variable-modes`), null);
  await pause(350); // Longer than the planning debounce: no fallback is queued.
  assert.equal(planned.length, plansBeforeRemovedUndo);
  assert.equal(applied.length, writesBeforeRemovedUndo);
  const removedUndoDeclines = declined.length;
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector("dialog.variable-sheet"));
  await waitFor(() => declined.length > removedUndoDeclines, "removed-entry Undo cancellation is audited");
  assert.equal(declined.at(-1).mode, "reset_persist", "Cancel also retains the original scope");

  // Present SQL NULL is a known inverse, distinct from a missing before-value.
  planReply = body => { const plan = planFor(body); plan.variable.nullable = true; return { status: 200, body: plan }; };
  await back(); await h.select(row("max_connections")); await assertObjectHistory(page, "parameter");
  await h.button("Undo…", '.view-inspector [data-object-changes="parameter"] ');
  await page.waitForFunction(s => document.querySelector(`${s} .variable-field input[type=checkbox]`)?.checked === true, {}, single);
  await page.waitForFunction(s => !!document.querySelector(`${s} .variable-statement`), {}, single);
  assert.equal(planned.at(-1).mode, "global");
  assert.equal(planned.at(-1).value, null);
  assert.equal(applied.length, writesBeforeRemovedUndo);
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector("dialog.variable-sheet"));
  variableReply = null; planReply = null; objectAuditReply = objectAuditFixture;
  // The same database endpoint behind two SSH hosts has distinct history.
  objectAuditReply = body => {
    const reply = objectAuditFixture(body);
    reply.body.records[0].statements = [`Change through ${body.ssh?.host || "direct"}`];
    return reply;
  };
  for (const letter of ["A", "B"]) {
    await chooseConnection(page, await connectionOption(page, `Tunnel ${letter}`));
    await refresh(mysql);
    await h.select(row("max_connections"));
    await assertObjectHistory(page, "parameter");
    const request = state.other.filter(call => call.path === "/api/audit/object").at(-1).body;
    assert.equal(request.server, "127.0.0.1:3306");
    assert.deepEqual(request.ssh, { host: `bastion-${letter.toLowerCase()}`, user: "deploy", port: 2222 });
    assert.equal(await text('.view-inspector [data-object-changes="parameter"] pre'), `Change through bastion-${letter.toLowerCase()}`);
  }
  objectAuditReply = objectAuditFixture;
  // Hidden values are display text, never the initial replacement draft.
  await chooseConnection(page, initialConnection);
  const secrets = structuredClone(mysql), secretName = "vsql_rest.jwt_secret";
  const sensitiveHint = "The current value is hidden. Type the complete new value; the server checks it.";
  secrets.parameters.items.push({ ...secrets.parameters.items.find(p => p.name === "max_connections"),
    name: secretName, sensitive: true, type: "string", value: "[redacted]", default: "[redacted]",
    values: null, min: null, max: null, checks: [], description: "REST signing secret" });
  await refresh(secrets);
  await search(secretName); await h.select(row(secretName));
  const beforeSecretPlans = planned.length, beforeSecretWrites = applied.length;
  await openChange(secretName);
  assert.equal(await page.$eval(`${single} .variable-input`, e => e.value), "");
  assert.equal(await page.$eval(`${single} .variable-field .hint`, e => e.textContent.trim()), sensitiveHint,
    "single editor explains why the current value is empty");
  assert.equal(await page.$eval(singleConfirm, e => e.disabled), true);
  await pause(500);
  assert.equal(planned.length, beforeSecretPlans, "opening a hidden value sends no replacement plan");
  // Keep the untouched secret sheet visible in both appearances and window sizes.
  for (const appearance of ["light", "dark"]) for (const width of [1440, 720]) {
    await page.emulateMediaFeatures([{ name: "prefers-color-scheme", value: appearance }]);
    await page.setViewport({ width, height: width === 720 ? 600 : 1000 });
    await pause(150);
    assert.equal(await page.$eval(`${single} .variable-field .hint`, e => {
      const rect = e.getBoundingClientRect();
      return rect.width > 1 && rect.height > 1 && rect.left >= 0 && rect.right <= innerWidth;
    }), true, `sensitive hint fits at ${appearance} ${width}`);
    const name = `change-sheet-sensitive-${appearance}-${width}.png`;
    await page.screenshot({ path: path.join(h.shots, name) });
  }
  await page.setViewport({ width: 1440, height: 1000 });
  await page.emulateMediaFeatures([{ name: "prefers-color-scheme", value: "light" }]);
  // Returning from a pending RESET plan to an untouched secret must also
  // clear the planning indicator and leave confirmation disabled.
  planReply = body => ({ status: 200, body: planFor(body), delay: 600 });
  await page.click(`${single} input[value="reset_persist"]`);
  await waitFor(() => planned.length > beforeSecretPlans, "RESET plan started");
  await page.click(`${single} input[value="global"]`);
  await page.waitForFunction(s => !/Checking with the server/.test(document.querySelector(s)?.textContent || ""), {}, single);
  assert.equal(await page.$eval(singleConfirm, e => e.disabled), true);
  planReply = body => {
    const plan = planFor(body);
    plan.expect.review_token = "synthetic-secret-review";
    return { status: 200, body: plan };
  };
  await page.type(`${single} .variable-input`, "replacement-secret");
  await page.waitForFunction(s => !document.querySelector(s).disabled, {}, singleConfirm);
  assert.equal(planned.at(-1).value, "replacement-secret");
  assert.ok(planned.slice(beforeSecretPlans).every(p => !String(p.value).includes("[redacted]")));
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector("dialog.variable-sheet"));
  assert.equal(applied.length, beforeSecretWrites, "opening and cancelling a secret sends no write");
  for (const outcome of [
    { status: "unknown", value_matched: null, message: "The write may have run; its outcome is unknown.", headline: "Outcome unknown." },
    { status: "unchanged", value_matched: true, message: "The requested value was already set.", headline: "Already set." },
    { status: "unchanged", value_matched: false, message: "The server kept the previous value and did not take the requested change.", headline: "Not applied." },
  ]) {
    applyReply = () => ({ status: 200, body: { schema_version: "variable-change-1.0", name: secretName,
      mode: "global", statement: "[redacted]", before: null, after: null, adjusted: false, ...outcome } });
    await openChange(secretName);
    await page.type(`${single} .variable-input`, "replacement-secret");
    await page.waitForFunction(s => !document.querySelector(s).disabled, {}, singleConfirm);
    await page.click(singleConfirm);
    const result = `${view} .variable-result[data-status="${outcome.status}"]`;
    await page.waitForSelector(result);
    assert.equal(await text(`${result} strong`), outcome.headline);
    assert.ok((await text(result)).includes(outcome.message));
    assert.equal(applied.at(-1).expect.review_token, "synthetic-secret-review", "confirmation preserves its review token");
    await page.click(`${result} .text-button`);
    await h.idle(view);
  }
  applyReply = null;
  await back();
  if (await page.$(`${view} [data-action="edit-parameters"]`)) await edit();
  await search(secretName);
  assert.equal(await page.$eval(input(secretName), e => e.value), "", "batch editor starts empty too");
  assert.equal(await page.$eval(`${row(secretName)} .parameter-cell-editor > .hint:last-child`, e => e.textContent.trim()), sensitiveHint,
    "batch editor explains why the current value is empty");
  assert.equal(await page.$eval(`${row(secretName)} .parameter-cell-editor > .hint:last-child`, e => {
    const rect = e.getBoundingClientRect();
    return rect.width > 1 && rect.height > 1 && getComputedStyle(e).position !== "absolute";
  }), true, "batch hint is visible beside the empty secret editor");
  await page.type(input(secretName), "temporary");
  await page.click(input(secretName), { count: 3 });
  await page.keyboard.press("Backspace");
  await pendingCount(1);
  await review(1);
  assert.equal(planned.at(-1).name, secretName);
  assert.equal(planned.at(-1).value, "", "explicitly clearing a typed secret remains a reviewable change");
  await closeReview();
  planReply = null;
  // Leave edit mode with nothing pending, as later steps select rows to open the inspector.
  await page.click(`${view} [aria-label="Discard ${secretName}"]`);
  await h.button("Cancel", `${view} .toolbar-controls `);
  await page.waitForFunction(v => !document.querySelector(`${v} [id^="parameter-value-"]`), {}, view);
  const saved = await h.savedSlow(s => s.kind === "config");
  assert.equal(JSON.stringify(saved.state).includes("config-1.0"), false, "reports are not saved");
  assert.equal(JSON.stringify(saved.state).includes("variable-plan"), false, "plans are not saved");

  // Recommendations forward raw name metadata to both SQL and option-file
  // copies. Keep the snippets ASCII here so only the metadata can gate them.
  await page.evaluate(() => {
    window.__parameterRecommendationCopies = [];
    navigator.clipboard.writeText = text => { window.__parameterRecommendationCopies.push(text); return Promise.resolve(); };
  });
  let acceptedRecommendations = 0;
  for (const names of [undefined, ["slow_query_log"], ["\\' /*M! \" */; system touch MARK; #"], ["caf\u00e9"], ["name\nline"]]) {
    const guarded = structuredClone(mysql);
    const recommendation = guarded.checks.find(c => c.key === "slow_log");
    if (names) recommendation.action.names = names;
    await refresh(guarded);
    await search("");
    await h.select(row("slow_query_log"));
    const buttons = '.view-inspector .parameter-finding .perf-sql button';
    const expected = [recommendation.action.sql, recommendation.action.config].filter(Boolean);
    assert.equal(await page.$$eval(buttons, es => es.length), expected.length);
    const safe = !names || names[0] === "slow_query_log";
    for (let i = 0; i < expected.length; i++) {
      const button = (await page.$$(buttons))[i];
      assert.equal(await button.evaluate(e => e.getAttribute("aria-disabled")), safe ? null : "true");
      const before = await page.evaluate(() => window.__parameterRecommendationCopies.length);
      await button.click();
      if (safe) {
        acceptedRecommendations++;
        await page.waitForFunction(n => window.__parameterRecommendationCopies.length === n + 1, {}, before);
        assert.equal(await page.evaluate(() => window.__parameterRecommendationCopies.at(-1)), expected[i]);
      } else {
        await page.waitForSelector('[role=dialog].why-disabled');
        assert.match(await text('[role=dialog].why-disabled'), /not printable ASCII or contains a backslash/);
        assert.equal(await page.evaluate(() => window.__parameterRecommendationCopies.length), before);
        await page.$eval('[role=dialog].why-disabled .why-disabled-close', e => e.click());
        await page.waitForSelector('[role=dialog].why-disabled', { hidden: true });
      }
    }
  }
  assert.equal(await page.evaluate(() => window.__parameterRecommendationCopies.length), acceptedRecommendations);
  console.log("Config copy safety: SQL and option-file recommendations refuse unsafe names with the reason");

  const longValue = "index_merge=on," + "long_option=on,".repeat(15);
  const longValueReport = structuredClone(mysql);
  const longBase = longValueReport.parameters.items.find(p => p.name === "max_connections");
  longValueReport.parameters.items.push({ ...longBase, name: "long_preview_param", type: "string", value: longValue, checks: [] });
  longValueReport.parameters.items.push({ ...longBase, name: "bidi\u2069\u202Eparam", type: "string", value: "val\u2069\u202Eend", checks: [] });
  await refresh(longValueReport);
  await search("long_preview_param", 1);
  await page.setViewport({ width: 720, height: 600 });
  await page.click(`${row("long_preview_param")} td`, { button: "right" });
  await page.waitForSelector(".context-menu[role=menu]");
  const menuBox = await page.$eval(".context-menu[role=menu]", menu => {
    const items = [...menu.querySelectorAll("[role=menuitem]")];
    const copyName = items.find(e => e.textContent.startsWith("Copy variable name"));
    const copyVal = items.find(e => e.textContent.startsWith("Copy current value"));
    const rect = menu.getBoundingClientRect();
    return {
      overflowX: menu.scrollWidth > menu.clientWidth,
      right: rect.right,
      viewportWidth: window.innerWidth,
      nameLabel: copyName ? copyName.textContent.trim() : "",
      label: copyVal ? copyVal.textContent.trim() : "",
      title: copyVal ? copyVal.getAttribute("title") || "" : "",
    };
  });
  assert.equal(menuBox.overflowX, false, "long parameter value never overflows context menu horizontally");
  assert.ok(menuBox.right <= menuBox.viewportWidth, "context menu stays inside 720 px viewport");
  assert.equal(menuBox.nameLabel, "Copy variable name (\u2068long_preview_param\u2069)");
  assert.match(menuBox.label, /^Copy current value \(\u2068index_merge=on,.+…\u2069\)$/);
  assert.equal(menuBox.title, longValue, "full value stays in the Copy current value title");
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector(".context-menu[role=menu]"));
  // The stored name keeps its control characters, so search for its plain prefix.
  await search("bidi", 1);
  // The previous filter also left one row: wait for this one, not just the count.
  await page.waitForSelector(`${row("bidi\u2069\u202Eparam")} td`);
  await page.click(`${row("bidi\u2069\u202Eparam")} td`, { button: "right" });
  await page.waitForSelector(".context-menu[role=menu]");
  const bidiLabels = await page.$$eval(".context-menu[role=menu] [role=menuitem]", items => items.map(e => e.textContent.trim()));
  assert.ok(bidiLabels.includes("Copy variable name (\u2068bidiparam\u2069)"), "variable name menu label isolates and strips bidi controls");
  assert.ok(bidiLabels.includes("Copy current value (\u2068valend\u2069)"), "current value menu label isolates and strips bidi controls");
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector(".context-menu[role=menu]"));
  await page.setViewport({ width: 1440, height: 1000 });

  assert.deepEqual(h.errors, []);
  console.log(`parameters view: ok; screenshots in ${h.shots}`);
} finally { await h.close(); }
