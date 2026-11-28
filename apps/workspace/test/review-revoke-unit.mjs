// revokeReview gives back a review token the workspace abandoned (a replaced
// plan, a dialog closed without confirming): it posts only for a non-empty
// token, swallows every error and never blocks the caller. sqlLiteral quotes
// a server-reported name so SHOW VARIABLES LIKE stays one valid statement.
// planToken reads a plan's review token and tokenLedger tracks the tokens a
// sheet still owes the server, so each is handed back exactly once.
// Compiles the production declarations with the TypeScript API and no server.
// Run from apps/workspace:
// node test/review-revoke-unit.mjs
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
const api = (path, body) => { calls.push({ path, body }); return Promise.resolve({ revoked: true }); };
const { revokeReview } = declarations("api.ts", ["revokeReview"], { api });

// A token is posted to the revoke endpoint, and the caller never waits.
assert.equal(revokeReview("tok-1"), undefined, "revokeReview never returns a promise to await");
assert.equal(calls.length, 1);
assert.equal(calls[0].path, "review/revoke");
assert.deepEqual(calls[0].body, { review_token: "tok-1" });

// Empty input sends nothing.
revokeReview("");
revokeReview(undefined);
revokeReview();
assert.equal(calls.length, 1, "an empty or missing token sends no request");

// Best effort: a failed request is swallowed, never an unhandled rejection.
const failing = (path, body) => { calls.push({ path, body }); return Promise.reject(new Error("offline")); };
const { revokeReview: revokeOffline } = declarations("api.ts", ["revokeReview"], { api: failing });
assert.equal(revokeOffline("tok-2"), undefined, "the caller never waits on the revoke");
assert.equal(calls.length, 2);
assert.deepEqual(calls[1].body, { review_token: "tok-2" });
await Promise.resolve().then(() => Promise.resolve()); // let the rejection settle

// A server-reported name with a quote and a backslash stays one string
// literal: backslashes first, so a trailing one cannot eat the closing quote.
const { sqlLiteral } = declarations("sqlIdent.ts", ["sqlLiteral"]);
assert.equal(sqlLiteral("a'b\\c"), "'a''b\\\\c'");
assert.equal(`SHOW VARIABLES LIKE ${sqlLiteral("a'b\\c")};`, "SHOW VARIABLES LIKE 'a''b\\\\c';",
  "a name with a quote produces a valid single statement");
assert.equal(sqlLiteral("plain_name"), "'plain_name'");

// planToken reads only a string review_token out of a plan's expect.
const { planToken, tokenLedger } = declarations("Config.tsx", ["planToken", "tokenLedger"]);
assert.equal(planToken(null), "");
assert.equal(planToken({ expect: null }), "");
assert.equal(planToken({ expect: {} }), "");
assert.equal(planToken({ expect: { review_token: 42 } }), "", "a non-string token is no token");
assert.equal(planToken({ expect: { review_token: "tok-1" } }), "tok-1");

// A token ledger hands every held token back exactly once.
const ledger = tokenLedger();
assert.deepEqual(ledger.replace("max_connections", "tok-a"), [], "the first plan owes nothing back");
assert.deepEqual(ledger.replace("max_connections", "tok-b"), ["tok-a"], "a newer plan gives back the token it replaces");
assert.deepEqual(ledger.replace("max_connections", "tok-b"), [], "the same token twice is not given back twice");
assert.deepEqual(ledger.replace("sort_buffer_size", "tok-c"), []);
assert.deepEqual(ledger.replace("sort_buffer_size", ""), ["tok-c"], "a plan without a token still gives back the one it replaces");
assert.deepEqual(ledger.drain(), ["tok-b"], "drain hands back what is left");
assert.deepEqual(ledger.drain(), [], "drain hands each token back once");

// A removed row's token leaves with the row, once.
const byRow = tokenLedger();
byRow.replace("a", "tok-1");
byRow.replace("b", "tok-2");
assert.deepEqual(byRow.remove("a"), ["tok-1"]);
assert.deepEqual(byRow.remove("a"), [], "a removed row's token leaves once");
assert.deepEqual(byRow.remove("never-planned"), [], "a row without a plan owes nothing");
assert.deepEqual(byRow.drain(), ["tok-2"]);

// A confirmed apply consumes its tokens: drain never hands them back.
const applied = tokenLedger();
applied.replace("a", "tok-1");
applied.replace("b", "tok-2");
applied.replace("c", "tok-3");
applied.consume(["a", "b"]);
assert.deepEqual(applied.drain(), ["tok-3"], "only the change never sent still owes its token");
applied.consume(["c"]);
assert.deepEqual(applied.drain(), [], "consuming after the fact is harmless");

// Abuse: a plan carrying an empty token never enters the ledger, and a token
// cannot be drained twice even after interleaved replaces and removes.
const abuse = tokenLedger();
abuse.replace("a", "");
assert.deepEqual(abuse.drain(), [], "a plan without a token owes nothing");
abuse.replace("a", "tok-x");
abuse.remove("a");
abuse.replace("a", "tok-y");
assert.deepEqual(abuse.drain(), ["tok-y"], "a token removed and re-issued is still handed back once");
assert.deepEqual(abuse.drain(), []);

console.log("Review-revoke unit tests passed: revokeReview posts only a non-empty token and swallows errors; sqlLiteral quotes a hostile name; planToken reads only a string token; the ledger hands every token back once.");
