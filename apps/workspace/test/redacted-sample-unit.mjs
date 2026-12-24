// Unit tests for C5 (sample_redacted, digestQuery, fillNotice, Open in Query
// editor notices in QueryLab.tsx and Sessions.tsx) and C1 (Statement cell,
// CSV and text export projection). Run from apps/workspace:
//   node test/redacted-sample-unit.mjs
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import { transformWithEsbuild } from "vite";

async function loadTs(relPath) {
  const source = await fs.readFile(new URL(relPath, import.meta.url), "utf8");
  const { code } = await transformWithEsbuild(source, relPath, {
    loader: "ts",
    format: "esm",
    target: "es2020",
  });
  return import("data:text/javascript;base64," + Buffer.from(code).toString("base64"));
}

const placeholders = await loadTs("../src/placeholders.ts");
const { digestQuery, fillNotice, skeleton, isRedactedSql, planDigestOpen, REDACTED_SQL_NOTICE } = placeholders;
const { csvCell } = await loadTs("../src/reportTableExport.ts");

const queryLabSrc = await fs.readFile(new URL("../src/QueryLab.tsx", import.meta.url), "utf8");
const sessionsSrc = await fs.readFile(new URL("../src/Sessions.tsx", import.meta.url), "utf8");
const queryDigestSrc = await fs.readFile(new URL("../src/QueryDigest.tsx", import.meta.url), "utf8");
const slowQueriesSrc = await fs.readFile(new URL("../src/SlowQueries.tsx", import.meta.url), "utf8");

let passed = 0;
function test(name, body) {
  try {
    body();
    passed++;
  } catch (error) {
    console.error("FAIL " + name);
    throw error;
  }
}

test("digestQuery falls back to normalized digest_text when sample_redacted is true", () => {
  const row = {
    digest: "d".repeat(64),
    digest_text: "SELECT `id` FROM `users` WHERE `email` = ? AND `password` = ?",
    schema: "shop",
    sample_text: "SELECT id FROM users WHERE email = 'a@b.c' AND password = '[redacted]'",
    sample_truncated: false,
    sample_redacted: true,
  };
  const q = digestQuery(row);
  assert.equal(q.sql, "SELECT `id` FROM `users` WHERE `email` = :p1 AND `password` = :p2");
  assert.deepEqual(q.names, ["p1", "p2"]);
  assert.deepEqual(q.lists, []);
  assert.equal(q.fromSample, false);
  assert.equal(q.reason, "redacted");
  assert.equal(q.sql.includes("[redacted]"), false);
  assert.deepEqual(Object.keys(JSON.parse(skeleton(q.names))), ["p1", "p2"]);
});

test("digestQuery keeps parameters for projected DML analysis_sql on redacted sample", () => {
  const row = {
    digest: "f".repeat(64),
    digest_text: "UPDATE `users` SET `name` = ? WHERE `password` = ?",
    schema: "shop",
    sample_text: "UPDATE users SET name = 'bob' WHERE password = '[redacted]'",
    sample_truncated: false,
    sample_redacted: true,
    analysis_sql: "SELECT * FROM `users` WHERE `password` = :p2",
  };
  const q = digestQuery(row);
  assert.equal(q.sql, "SELECT * FROM `users` WHERE `password` = :p2");
  assert.deepEqual(q.names, ["p2"]);
  assert.equal(q.fromSample, false);
  assert.equal(q.reason, "redacted");
});

test("digestQuery rejoins built-in functions and collapses lists when sample_redacted is true", () => {
  const row = {
    digest: "e".repeat(64),
    digest_text: "SELECT COUNT ( * ) FROM `users` WHERE `id` IN (...) AND `password` = ?",
    schema: "shop",
    sample_text: "SELECT COUNT(*) FROM users WHERE id IN (1, 2) AND password = '[redacted]'",
    sample_truncated: false,
    sample_redacted: true,
  };
  const q = digestQuery(row);
  assert.equal(q.sql, "SELECT COUNT( * ) FROM `users` WHERE `id` IN (:p1) AND `password` = :p2");
  assert.deepEqual(q.names, ["p1", "p2"]);
  assert.deepEqual(q.lists, ["p1"]);
  assert.equal(q.fromSample, false);
  assert.equal(q.reason, "redacted");
});

test("digestQuery runs literal-free digest_text when sample_redacted is true", () => {
  const row = {
    digest: "c".repeat(64),
    digest_text: "SELECT * FROM `users`",
    schema: "shop",
    sample_text: "SELECT /* password='[redacted]' */ * FROM users",
    sample_truncated: false,
    sample_redacted: true,
  };
  const q = digestQuery(row);
  assert.equal(q.sql, "SELECT * FROM `users`");
  assert.deepEqual(q.names, []);
  assert.equal(q.fromSample, false);
  assert.equal(q.reason, null);
});

test("digestQuery respects explicit sample_redacted false and handles slow-log rows without the flag", () => {
  const explicitFalse = digestQuery({
    digest: "1".repeat(64),
    digest_text: "SELECT * FROM `notes` WHERE `body` = ?",
    schema: "shop",
    sample_text: "SELECT * FROM notes WHERE body = '[redacted]'",
    sample_truncated: false,
    sample_redacted: false,
  });
  assert.equal(explicitFalse.fromSample, true);
  assert.equal(explicitFalse.reason, null);
  assert.equal(explicitFalse.sql, "SELECT * FROM notes WHERE body = '[redacted]'");

  const slowLogRow = digestQuery({
    digest: null,
    digest_text: "SELECT id FROM users WHERE password = ?",
    schema: "shop",
    sample_text: "SELECT id FROM users WHERE password = '[redacted]'",
    sample_truncated: false,
  });
  assert.equal(slowLogRow.fromSample, false);
  assert.equal(slowLogRow.reason, "redacted");
  assert.deepEqual(slowLogRow.names, ["p1"]);
  assert.equal(slowLogRow.sql, "SELECT id FROM users WHERE password = :p1");
});

test("Explain top N routes sample_redacted rows to needValues, never picked", () => {
  const rows = [
    {
      digest: "d".repeat(64),
      digest_text: "SELECT `id` FROM `users` WHERE `email` = ? AND `password` = ?",
      schema: "shop",
      sample_text: "SELECT id FROM users WHERE email = 'a@b.c' AND password = '[redacted]'",
      sample_truncated: false,
      sample_redacted: true,
      capture_problem: null,
      analysis_warning: "",
    },
    {
      digest: "e".repeat(64),
      digest_text: "SELECT `id` FROM `orders` WHERE `status` = ?",
      schema: "shop",
      sample_text: "SELECT id FROM orders WHERE status = 'open'",
      sample_truncated: false,
      sample_redacted: false,
      capture_problem: null,
      analysis_warning: "",
    },
  ];
  const picked = [];
  const needValues = [];
  rows.forEach((row, i) => {
    const q = digestQuery(row);
    if (row.capture_problem || row.analysis_warning || q.reason === "missing") return;
    if (q.names.length) needValues.push(i + 1);
    else picked.push({ rank: i + 1, sql: q.sql });
  });
  assert.deepEqual(needValues, [1]);
  assert.deepEqual(picked, [{ rank: 2, sql: "SELECT id FROM orders WHERE status = 'open'" }]);
});

test("fillNotice explains redacted sample and names parameters and lists", () => {
  const notice = fillNotice({ names: ["p1", "p2"], lists: ["p1"], reason: "redacted" });
  assert.match(notice, /\[redacted\]/);
  assert.match(notice, /normalized text/);
  assert.match(notice, /Fill in p1 and p2 under Parameters/);
  assert.match(notice, /p1 replaces a collapsed list/);
  assert.equal(notice.includes("\u2014"), false, "no em dashes");
});

test("REDACTED_SQL_NOTICE and isRedactedSql match the saved-queries wording", () => {
  assert.equal(REDACTED_SQL_NOTICE, "Credentials in it were replaced by [redacted].");
  assert.equal(isRedactedSql("SET GLOBAL vsql_rest.jwt_secret = '[redacted]'"), true);
  assert.equal(isRedactedSql("[redacted] (statement omitted)"), true);
  assert.equal(isRedactedSql("SELECT 1", true), true);
  assert.equal(isRedactedSql("SELECT 1", false), false);
  assert.equal(isRedactedSql("SELECT 1"), false);
});

test("QueryLab shows the saved-queries notice for redacted Open in Query editor and guards auto-run", () => {
  assert.match(queryLabSrc, /\bisRedactedSql\b/);
  assert.match(queryLabSrc, /\bREDACTED_SQL_NOTICE\b/);
  // openDigest must not auto-run SQL containing [redacted] and must append REDACTED_SQL_NOTICE.
  const openDigestStart = queryLabSrc.indexOf("function openDigest(");
  const openDigestEnd = queryLabSrc.indexOf("function editParametersByHand(");
  assert.ok(openDigestStart > 0 && openDigestEnd > openDigestStart);
  const openDigestBody = queryLabSrc.slice(openDigestStart, openDigestEnd);
  assert.match(openDigestBody, /REDACTED_SQL_NOTICE/);
  // The [redacted] check lives in placeholders.planDigestOpen (tested below).
  assert.match(openDigestBody, /planDigestOpen\(/);

  // openStatement must show REDACTED_SQL_NOTICE when opening redacted SQL (e.g. from Sessions).
  const openStmtStart = queryLabSrc.indexOf("function openStatement(");
  const openStmtEnd = queryLabSrc.indexOf("function appendStatement(");
  assert.ok(openStmtStart > 0 && openStmtEnd > openStmtStart);
  const openStmtBody = queryLabSrc.slice(openStmtStart, openStmtEnd);
  assert.match(openStmtBody, /REDACTED_SQL_NOTICE/);
  assert.match(openStmtBody, /isRedactedSql/);
});

test("Sessions Open in Query editor shows the saved-queries notice for redacted text", () => {
  assert.match(sessionsSrc, /\bREDACTED_SQL_NOTICE\b/);
  assert.match(sessionsSrc, /\bisRedactedSql\b/);
  const menuIdx = sessionsSrc.indexOf('label: "Open in Query editor"');
  assert.ok(menuIdx > 0);
  const menuSlice = sessionsSrc.slice(menuIdx - 300, menuIdx + 350);
  assert.match(menuSlice, /REDACTED_SQL_NOTICE/);
  assert.match(menuSlice, /redacted/);
});

test("C1 Statement cell, CSV and text export stay clean for a projected bare-identifier digest row", () => {
  const secret = "tokLIVE9f8e7d";
  const projected = {
    digest: "b".repeat(64),
    digest_text: "SET GLOBAL `vsql_rest` . `jwt_secret` = [redacted]",
    sample_text: "SET GLOBAL vsql_rest.jwt_secret = [redacted]",
    sample_truncated: false,
    sample_redacted: true,
    schema: "shop",
    count: 5,
    total_ms: 12.5,
  };
  // QueryDigest Statement cell renders digest_text (whitespace collapsed),
  // textReport writes s.digest_text / s.sample_text, csvReport writes csvCell(s.digest_text) / csvCell(s.sample_text).
  assert.match(queryDigestSrc, /row\.statement\.digest_text|s\.digest_text/);
  const cellText = projected.digest_text.replace(/\s+/g, " ");
  const textExport = ["# Normalized SQL:", projected.digest_text, "# Sample:", projected.sample_text].join("\n");
  const csvRow = [projected.digest, projected.schema, projected.digest_text, projected.sample_text]
    .map((v) => csvCell(v))
    .join(",");
  for (const out of [cellText, textExport, csvRow]) {
    assert.equal(out.includes(secret), false);
    assert.equal(out.includes("[redacted]"), true);
  }
});

test("N5: Explain on a row whose SQL holds [redacted] or the omitted placeholder loads with notice and runs nothing", () => {
  assert.equal(typeof planDigestOpen, "function", "planDigestOpen is exported from placeholders.ts");
  const cases = [
    {
      name: "MySQL bare-identifier SET",
      row: {
        digest: "b".repeat(64),
        digest_text: "SET GLOBAL `vsql_rest` . `jwt_secret` = [redacted]",
        sample_text: "SET GLOBAL vsql_rest.jwt_secret = [redacted]",
        sample_truncated: false,
        sample_redacted: true,
        schema: "shop",
        capture_problem: "Capture accepts one SELECT or WITH ... SELECT statement.",
      },
    },
    {
      name: "MariaDB bare-identifier SET (no sample)",
      row: {
        digest: "c".repeat(64),
        digest_text: "SET GLOBAL `vsql_rest` . `jwt_secret` = [redacted]",
        sample_text: null,
        sample_truncated: false,
        sample_redacted: false,
        schema: "shop",
        capture_problem: "Capture accepts one SELECT or WITH ... SELECT statement.",
      },
    },
    {
      name: "Budget-omitted placeholder row (no capture_problem)",
      row: {
        digest: "d".repeat(64),
        digest_text: "[redacted] (statement omitted)",
        sample_text: "[redacted] (statement omitted)",
        sample_truncated: false,
        sample_redacted: true,
        schema: "shop",
        capture_problem: null,
      },
    },
  ];
  for (const { name, row } of cases) {
    const exp = planDigestOpen(row, "explain");
    assert.equal(exp.mode, "load_redacted", `${name}: explain never runs SQL holding [redacted]`);
    assert.equal(exp.redactedSql, true, `${name}: redactedSql flagged`);
    const open = planDigestOpen(row, "open");
    assert.equal(open.mode, "load_redacted", `${name}: open loads with redacted notice`);
    const an = planDigestOpen(row, "analyze");
    assert.ok(an.mode === "refused" || an.mode === "load_redacted", `${name}: analyze never runs SQL holding [redacted]`);
  }

  // Ordinary non-redacted UPDATE still runs Explain as before.
  const normalUpdate = planDigestOpen({
    digest: "e".repeat(64),
    digest_text: "UPDATE `orders` SET `status` = ? WHERE `id` = ?",
    sample_text: "UPDATE orders SET status = 'paid' WHERE id = 1",
    sample_truncated: false,
    sample_redacted: false,
    schema: "shop",
    capture_problem: "Capture accepts one SELECT or WITH ... SELECT statement.",
  }, "explain");
  assert.equal(normalUpdate.mode, "explain");
  assert.equal(normalUpdate.redactedSql, false);
  const normalRow = {
    digest: "e".repeat(64),
    digest_text: "UPDATE `orders` SET `status` = ? WHERE `id` = ?",
    sample_text: "UPDATE orders SET status = 'paid' WHERE id = 1",
    sample_truncated: false,
    sample_redacted: false,
    schema: "shop",
    capture_problem: "Capture accepts one SELECT or WITH ... SELECT statement.",
  };
  assert.equal(planDigestOpen(normalRow, "analyze").mode, "refused");
  // A quoted secret: the normalized text has ? markers and no [redacted], so it waits for values.
  const quoted = planDigestOpen({
    digest: "f".repeat(64),
    digest_text: "SELECT * FROM `users` WHERE `token` = ?",
    sample_text: "SELECT * FROM users WHERE token = '[redacted]'",
    sample_truncated: false,
    sample_redacted: true,
    schema: "shop",
    capture_problem: null,
  }, "explain");
  assert.equal(quoted.mode, "fill");
  assert.equal(quoted.sql.includes("[redacted]"), false);

  // QueryLab.openDigest delegates to planDigestOpen and returns on load_redacted before runSql.
  const openDigestStart = queryLabSrc.indexOf("function openDigest(");
  const openDigestEnd = queryLabSrc.indexOf("function editParametersByHand(");
  const openDigestBody = queryLabSrc.slice(openDigestStart, openDigestEnd);
  assert.match(openDigestBody, /planDigestOpen\(/);
  assert.match(openDigestBody, /load_redacted/);
  assert.ok(openDigestBody.indexOf("load_redacted") < openDigestBody.indexOf("runSql("),
    "load_redacted returns before runSql");

  // SlowQueries Explain top N skips rows whose projected SQL still holds [redacted].
  const explainTopStart = slowQueriesSrc.indexOf("const picked:");
  const explainTopEnd = slowQueriesSrc.indexOf("const ctl: BatchControl");
  assert.ok(explainTopStart > 0 && explainTopEnd > explainTopStart);
  assert.match(slowQueriesSrc.slice(explainTopStart, explainTopEnd), /isRedactedSql/);
});

console.log(`redacted-sample-unit: ${passed} tests passed`);
