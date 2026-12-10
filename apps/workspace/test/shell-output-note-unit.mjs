// The expected MySQL Shell PROGRAMDATA stderr line (ShellOutput.tsx): the pure
// matcher, and a drift check against the canonical sentence in
// docs/DEVELOPER_REFERENCE.md ("Expected MySQL Shell line prefix:"). No browser.
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import fs from "node:fs/promises";
import { build } from "esbuild";

const result = await build({
  stdin: {
    contents: `export { isExpectedShellStderrLine, EXPECTED_SHELL_STDERR_PREFIX,
      EXPECTED_SHELL_STDERR_TAIL_MAX, EXPECTED_SHELL_STDERR_NOTE } from './src/ShellOutput';`,
    loader: "tsx", resolveDir: new URL("..", import.meta.url).pathname,
  },
  bundle: true, platform: "node", format: "cjs", write: false,
  jsx: "automatic", loader: { ".css": "empty", ".svg": "text" },
  external: ["react", "react-dom", "react-dom/server"], logLevel: "silent",
});
const out = { exports: {} };
new Function("require", "module", "exports", result.outputFiles[0].text)(createRequire(import.meta.url), out, out.exports);
const { isExpectedShellStderrLine, EXPECTED_SHELL_STDERR_PREFIX, EXPECTED_SHELL_STDERR_TAIL_MAX, EXPECTED_SHELL_STDERR_NOTE } = out.exports;

// Matcher.
const P = "Error when gathering the PROGRAMDATA folder path: ";
assert.equal(EXPECTED_SHELL_STDERR_PREFIX, P);
assert.equal(EXPECTED_SHELL_STDERR_TAIL_MAX, 512);
assert.equal(isExpectedShellStderrLine(`${P}The system cannot find the path specified. (3)`), true);
assert.equal(isExpectedShellStderrLine(`${P}x`), true, "one character of tail matches");
assert.equal(isExpectedShellStderrLine(`${P}${"x".repeat(512)}`), true, "512 characters match");
assert.equal(isExpectedShellStderrLine(`${P}${"x".repeat(513)}`), false, "513 characters do not");
assert.equal(isExpectedShellStderrLine(`${P}${"\u{1F600}".repeat(512)}`), true, "512 characters outside the BMP match (code points, like the backend)");
assert.equal(isExpectedShellStderrLine(`${P}${"\u{1F600}".repeat(513)}`), false, "513 characters outside the BMP do not");
assert.equal(isExpectedShellStderrLine(P), false, "an empty tail does not");
assert.equal(isExpectedShellStderrLine(P.trimEnd()), false, "a missing trailing space does not");
assert.equal(isExpectedShellStderrLine(`${P.trimEnd()}The system cannot find the path`), false);
assert.equal(isExpectedShellStderrLine(`x ${P}tail`), false, "only from the first character");
assert.equal(isExpectedShellStderrLine(` ${P}tail`), false, "a leading space does not match");
assert.equal(isExpectedShellStderrLine(`${P.toLowerCase()}tail`), false, "case-sensitive");
assert.equal(isExpectedShellStderrLine(`${P.toUpperCase()}tail`), false);
assert.equal(isExpectedShellStderrLine(`${P}two\nlines`), false, "a line break never matches");
assert.equal(isExpectedShellStderrLine(`${P}two\rlines`), false);
assert.equal(isExpectedShellStderrLine(""), false);
assert.match(EXPECTED_SHELL_STDERR_NOTE, /^Expected on Windows: /);
assert.doesNotMatch(EXPECTED_SHELL_STDERR_NOTE, /—/, "no em dash in the note");

// Drift: the canonical sentence in DEVELOPER_REFERENCE.md names the same prefix and bound.
const doc = await fs.readFile(new URL("../../../docs/DEVELOPER_REFERENCE.md", import.meta.url), "utf8");
const sentences = doc.split("\n").filter((line) => line.includes("Expected MySQL Shell line prefix:"));
assert.equal(sentences.length, 1, "DEVELOPER_REFERENCE holds exactly one 'Expected MySQL Shell line prefix:' sentence");
const m = /Expected MySQL Shell line prefix: `([^`]+)` \(([^)]*)\)/.exec(sentences[0]);
assert.ok(m, "the canonical sentence keeps its form: prefix in a code span, rule in parentheses");
assert.equal(m[1], EXPECTED_SHELL_STDERR_PREFIX, "documented prefix equals the exported constant");
const bound = /followed by 1 to (\d+) characters/.exec(m[2]);
assert.ok(bound, "the canonical sentence states 'followed by 1 to N characters'");
assert.equal(Number(bound[1]), EXPECTED_SHELL_STDERR_TAIL_MAX, "documented bound equals the exported constant");
assert.match(m[2], /exact and case-sensitive/);
assert.match(m[2], /ending with one space/);
assert.match(m[2], /from a line's first character/);
console.log("Shell output note: matcher boundaries and the canonical-sentence drift check passed.");
