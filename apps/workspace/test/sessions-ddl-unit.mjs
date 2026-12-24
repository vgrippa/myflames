// Production Sessions navigation hint, no DOM, network or database.
// Run from apps/workspace: node test/sessions-ddl-unit.mjs
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { performance } from "node:perf_hooks";
import ts from "typescript";

// Compile the production declarations, like problems-unit's runtime harness,
// without importing unrelated component modules or their browser side effects.
const source = ts.createSourceFile("Sessions.tsx", readFileSync(new URL("../src/Sessions.tsx", import.meta.url), "utf8"),
  ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
const declarations = [];
for (const statement of source.statements) {
  if (ts.isVariableStatement(statement) && statement.declarationList.declarations.some(d => d.name.getText(source) === "DDL_START")) {
    declarations.push(statement.getText(source));
  }
  if (ts.isFunctionDeclaration(statement) && statement.name?.text === "startsDdl") declarations.push(statement.getText(source));
}
assert.equal(declarations.length, 2, "test the actual DDL regex and exported helper");
const compiled = ts.transpileModule(declarations.join("\n"), {
  compilerOptions: { target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.CommonJS },
}).outputText;
const out = {};
new Function("exports", compiled)(out);
const { startsDdl } = out;

for (const prefix of ["/**/", "/**/ ", "-- \n", "# \n"]) {
  const sql = prefix.repeat(5000) + "SELECT 1";
  const started = performance.now();
  const result = startsDdl(sql);
  const elapsed = performance.now() - started;
  assert.equal(result, false, JSON.stringify(prefix));
  assert.ok(elapsed < 50, `${JSON.stringify(prefix)} took ${elapsed.toFixed(3)} ms`);
  console.log(`Sessions DDL ${JSON.stringify(prefix)} x5000: ${elapsed.toFixed(3)} ms`);
}
for (const sql of ["/* x */ ALTER TABLE t ADD c INT", "-- note\nDROP TABLE t", "# n\nCREATE INDEX i ON t (c)",
  "/* a ** b * c */REPAIR TABLE t", "/**/-- note\n# note\r\nOPTIMIZE TABLE t", "\nTRUNCATE TABLE t", "RENAME TABLE t TO u"]) {
  assert.equal(startsDdl(sql), true, sql);
}
for (const sql of ["SELECT 'ALTER'", "-- DROP TABLE t", "# CREATE TABLE t", "/* ALTER TABLE t */ SELECT 1",
  "/**/-- CREATE TABLE t", "CREATEd", "/* unclosed CREATE TABLE t"]) {
  assert.equal(startsDdl(sql), false, sql);
}

// V3: the Follow progress hint never reads projected text (a [redacted] value
// or a statement the redaction budget omitted), like Kill sessions' pattern.
function compileNamed(file, names) {
  const src = ts.createSourceFile(file, readFileSync(new URL(`../src/${file}`, import.meta.url), "utf8"),
    ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  const found = src.statements.filter(st => ts.isFunctionDeclaration(st) && names.includes(st.name?.text));
  assert.equal(found.length, names.length, `${file}: ${names.join(", ")} found`);
  return ts.transpileModule(found.map(st => st.getText(src).replace(/^export /, "")).join("\n"),
    { compilerOptions: { target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.None } }).outputText;
}
const { sessionStartsDdl } = new Function("startsDdl",
  `${compileNamed("MassKillDialog.tsx", ["readableText"])}\n${compileNamed("Sessions.tsx", ["sessionStartsDdl"])}\nreturn { sessionStartsDdl };`)(startsDdl);
assert.equal(sessionStartsDdl({ command: "Query", info: "ALTER TABLE t ADD c INT", info_redacted: false, info_omitted: false }), true);
assert.equal(sessionStartsDdl({ command: "Sleep", info: "ALTER TABLE t ADD c INT" }), false, "idle sessions give no hint");
assert.equal(sessionStartsDdl({ command: "Query", info: "ALTER USER u IDENTIFIED BY '[redacted]'", info_redacted: true, info_omitted: false }), false,
  "no hint from a redacted statement");
assert.equal(sessionStartsDdl({ command: "Query", info: "[redacted] (statement omitted)", info_redacted: true, info_omitted: true }), false,
  "no hint from an omitted statement");
assert.equal(sessionStartsDdl({ command: "Query", info: "CREATE USER u IDENTIFIED BY '[redacted]'" }), false,
  "an older backend without flags: the marker alone hides the text");
assert.equal(sessionStartsDdl({ command: "Query", info: null }), false);
console.log("Sessions DDL unit tests passed.");
