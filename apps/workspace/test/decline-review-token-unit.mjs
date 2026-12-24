// recordDeclined sends the sheet's review token as a top-level review_token
// body field (never inside target, which the audit trail stores), only when
// the token is a non-empty string. Compiles the production declaration with
// the TypeScript API and no server. Run from apps/workspace:
// node test/decline-review-token-unit.mjs
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import ts from "typescript";

function declarations(file, names, dependencies = {}) {
  const source = ts.createSourceFile(file, readFileSync(new URL(`../src/${file}`, import.meta.url), "utf8"),
    ts.ScriptTarget.Latest, true, file.endsWith("tsx") ? ts.ScriptKind.TSX : ts.ScriptKind.TS);
  const found = source.statements.filter(statement =>
    (ts.isFunctionDeclaration(statement) && names.includes(statement.name?.text)) ||
    (ts.isVariableStatement(statement) && statement.declarationList.declarations.some(d => names.includes(d.name.getText(source)))));
  assert.equal(found.length, names.length, `${file}: every production declaration found`);
  const code = found.map(statement => statement.getText(source)).join("\n")
    + `\nexport { ${names.join(", ")} };`;
  const compiled = ts.transpileModule(code, {
    compilerOptions: { target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.CommonJS },
  }).outputText;
  const out = {};
  new Function("exports", ...Object.keys(dependencies), compiled)(out, ...Object.values(dependencies));
  return out;
}

const calls = [];
const api = (path, body) => { calls.push({ path, body }); return Promise.resolve({ audit_id: "a1", status: "declined" }); };
const { recordDeclined } = declarations("api.ts", ["recordDeclined"], { api });

const connection = { host: "db.local", port: 3306, user: "app" };
const statements = ["KILL 42"];

// With a token: top-level review_token, never inside target.
await recordDeclined("kill", statements, connection, { connection_id: 42 }, "tok-abc");
assert.equal(calls.length, 1);
assert.equal(calls[0].path, "audit/declined");
assert.equal(calls[0].body.review_token, "tok-abc");
assert.equal(calls[0].body.target.connection_id, 42, "target keeps its own fields");
assert.ok(!("review_token" in calls[0].body.target), "target never carries the token");
assert.ok(!JSON.stringify(calls[0].body.target).includes("tok-abc"), "the audit trail never sees the token");

// Without a token: no review_token key at all.
await recordDeclined("kill", statements, connection, { connection_id: 42 });
assert.equal(calls.length, 2);
assert.ok(!("review_token" in calls[1].body), "no review_token key without a token");

// An empty token is no token.
await recordDeclined("kill", statements, connection, { connection_id: 42 }, "");
assert.equal(calls.length, 3);
assert.ok(!("review_token" in calls[2].body), "an empty token sends no review_token key");

// No target and no token: the body stays minimal.
await recordDeclined("kill", statements, connection);
assert.equal(calls.length, 4);
assert.ok(!("review_token" in calls[3].body));
assert.deepEqual({ operation: calls[3].body.operation, statements: calls[3].body.statements, connection: calls[3].body.connection },
  { operation: "kill", statements, connection });

// Best effort: a failed request resolves to null instead of rejecting.
const failing = (path, body) => { calls.push({ path, body }); return Promise.reject(new Error("offline")); };
const { recordDeclined: decliningOffline } = declarations("api.ts", ["recordDeclined"], { api: failing });
assert.equal(await decliningOffline("kill", statements, connection, undefined, "tok-abc"), null,
  "a failure to record never keeps the sheet open");
assert.equal(calls[4].body.review_token, "tok-abc");

console.log("Decline review-token unit tests passed: top-level review_token only for a non-empty token, never inside target, best-effort catch kept.");
