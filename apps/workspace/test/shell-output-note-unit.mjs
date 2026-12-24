// The expected MySQL Shell PROGRAMDATA stderr line (ShellOutput.tsx): the pure
// matcher, and a drift check against the canonical sentence in
// docs/DEVELOPER_REFERENCE.md ("Expected MySQL Shell line prefix:"). No browser.
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import fs from "node:fs/promises";
import { build } from "esbuild";

const result = await build({
  stdin: {
    contents: `export { isExpectedShellStderrLine, expectedNoteIndex, EXPECTED_SHELL_STDERR_PREFIX,
      EXPECTED_SHELL_STDERR_TAIL_MAX, EXPECTED_SHELL_STDERR_NOTE } from './src/ShellOutput';`,
    loader: "tsx", resolveDir: new URL("..", import.meta.url).pathname,
  },
  bundle: true, platform: "node", format: "cjs", write: false,
  jsx: "automatic", loader: { ".css": "empty", ".svg": "text" },
  external: ["react", "react-dom", "react-dom/server"], logLevel: "silent",
});
const out = { exports: {} };
new Function("require", "module", "exports", result.outputFiles[0].text)(createRequire(import.meta.url), out, out.exports);
const { isExpectedShellStderrLine, expectedNoteIndex, EXPECTED_SHELL_STDERR_PREFIX, EXPECTED_SHELL_STDERR_TAIL_MAX, EXPECTED_SHELL_STDERR_NOTE } = out.exports;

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
assert.equal(isExpectedShellStderrLine(`${P}two\vlines`), false, "VT ends the match");
assert.equal(isExpectedShellStderrLine(`${P}two\flines`), false, "FF ends the match");
assert.equal(isExpectedShellStderrLine(`${P}two\u0085lines`), false, "NEL ends the match");
assert.equal(isExpectedShellStderrLine(`${P}two\u2028lines`), false, "LINE SEPARATOR ends the match");
assert.equal(isExpectedShellStderrLine(`${P}two\u2029lines`), false, "PARAGRAPH SEPARATOR ends the match");
assert.equal(isExpectedShellStderrLine(""), false);
assert.equal(EXPECTED_SHELL_STDERR_NOTE,
  "Expected on Windows: MySQL Shell could not locate the shared ProgramData folder because myflames starts it without SystemDrive. This does not affect the action.");

// Which stderr line gets the note: only the first, only on Windows, never when truncated.
const real = `${P}The system cannot find the path specified. (3)`;
assert.equal(expectedNoteIndex(`${real}\n`, false, true), 0, "the real line as line 0 on Windows");
assert.equal(expectedNoteIndex(`${real}\r\nWARNING: later\n`, false, true), 0, "CRLF input");
assert.equal(expectedNoteIndex(`${real}\n`, false, false), -1, "not on another platform");
assert.equal(expectedNoteIndex(`${real}\n`, true, true), -1, "never when stderr is truncated");
assert.equal(expectedNoteIndex(`WARNING: first\n${real}\n`, false, true), -1, "a matching line at index 1 gets none");
assert.equal(expectedNoteIndex(`ERROR: x\n${P}' (MySQL Error 3100) failed`, false, true), -1,
  "server error text with a line break and the prefix gets none");
assert.equal(expectedNoteIndex(`\n${real}`, false, true), -1, "an empty first line pushes it to index 1");
assert.equal(expectedNoteIndex("", false, true), -1);
assert.equal(expectedNoteIndex(`${P}`, false, true), -1, "an empty tail gets none");
assert.match(EXPECTED_SHELL_STDERR_NOTE, /^Expected on Windows: /);
assert.doesNotMatch(EXPECTED_SHELL_STDERR_NOTE, /—/, "no em dash in the note");

// Drift: the canonical sentence in DEVELOPER_REFERENCE.md names the same prefix and bound.
const doc = await fs.readFile(new URL("../../../docs/DEVELOPER_REFERENCE.md", import.meta.url), "utf8");
const sentences = doc.split("\n").filter((line) => line.includes("Expected MySQL Shell line prefix:"));
assert.equal(sentences.length, 1, "DEVELOPER_REFERENCE holds exactly one 'Expected MySQL Shell line prefix:' sentence");
const m = /Expected MySQL Shell line prefix: `([^`]+)` \(([^)]*)\)/.exec(sentences[0]);
assert.ok(m, "the canonical sentence keeps its form: prefix in a code span, rule in parentheses");
assert.equal(m[1], EXPECTED_SHELL_STDERR_PREFIX, "documented prefix equals the exported constant");
const bound = /followed by (\d+) to (\d+) characters/.exec(m[2]);
assert.ok(bound, "the canonical sentence states 'followed by N to M characters'");
assert.equal(Number(bound[1]), 1, "documented lower bound is 1 (the matcher requires a non-empty tail)");
assert.equal(Number(bound[2]), EXPECTED_SHELL_STDERR_TAIL_MAX, "documented upper bound equals the exported constant");
assert.match(m[2], /with no line break/);
assert.match(m[2], /exact and case-sensitive/);
assert.match(m[2], /ending with one space/);
assert.match(m[2], /from a line's first character/);
console.log("Shell output note: matcher boundaries and the canonical-sentence drift check passed.");

// Drift: the break set named in DEVELOPER_REFERENCE is exactly the set the matcher rejects.
const breaks = /Line breaks there are ([^:]+): a tail holding any of them is not that line\./.exec(doc);
assert.ok(breaks, "DEVELOPER_REFERENCE names the line-break set after the canonical sentence");
const NAMED = { CR: "\r", LF: "\n", VT: "\v", FF: "\f", "NEL (U+0085)": "\u0085", "U+2028": " ", "U+2029": " " };
const named = breaks[1].split(/, | and /).map((s) => s.trim());
assert.deepEqual([...named].sort(), Object.keys(NAMED).sort(), "the documented break set is CR, LF, VT, FF, NEL, U+2028 and U+2029");
for (const name of named) {
  assert.equal(isExpectedShellStderrLine(`${P}a${NAMED[name]}b`), false, `${name} ends the match`);
}
