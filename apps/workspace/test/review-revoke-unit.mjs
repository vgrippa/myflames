// revokeReview gives back a review token the workspace abandoned (a replaced
// plan, a dialog closed without confirming): it posts only for a non-empty
// token, swallows every error and never blocks the caller. sqlLiteral quotes
// a server-reported name so SHOW VARIABLES LIKE stays one valid statement.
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

console.log("Review-revoke unit tests passed: revokeReview posts only a non-empty token and swallows errors; sqlLiteral quotes a hostile name.");
