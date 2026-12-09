// Static contract (CSP gate H1): no workspace <iframe> may carry allow= or
// allowfullscreen (JSX, React.createElement, document.createElement or raw
// HTML). Electron 45.5.0 never answers a refused fullscreen request from a
// subframe, and later Full screen clicks stop reaching the permission handler
// until reload; fullscreen stays owned by the workspace main frame.
// Socket-free Node check using the TypeScript parser; no browser or server.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import ts from "typescript";

const WORKSPACE_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const SRC_DIR = path.join(WORKSPACE_ROOT, "src");
const SOURCE_EXTENSIONS = new Set([".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"]);
const FORBIDDEN_ATTRS = new Set(["allow", "allowfullscreen"]);

function scriptKindFor(filePath) {
  switch (path.extname(filePath).toLowerCase()) {
    case ".tsx": return ts.ScriptKind.TSX;
    case ".ts": return ts.ScriptKind.TS;
    case ".jsx": return ts.ScriptKind.JSX;
    default: return ts.ScriptKind.JS;
  }
}

function lineOf(sourceFile, pos) {
  return sourceFile.getLineAndCharacterOfPosition(pos).line + 1;
}

function staticString(node) {
  if (!node) return null;
  if (ts.isStringLiteral(node) || ts.isNoSubstitutionTemplateLiteral(node)) return node.text;
  return null;
}

function propertyNameText(name, sourceFile) {
  if (!name) return null;
  if (ts.isIdentifier(name) || ts.isStringLiteral(name) || ts.isNumericLiteral(name)) return name.text;
  if (ts.isComputedPropertyName(name)) return staticString(name.expression);
  return name.getText(sourceFile);
}

function isCreateIframeCall(node) {
  if (!ts.isCallExpression(node) || node.arguments.length === 0) return false;
  const callee = node.expression;
  const name = ts.isIdentifier(callee)
    ? callee.text
    : ts.isPropertyAccessExpression(callee)
      ? callee.name.text
      : null;
  if (name !== "createElement") return false;
  const tag = staticString(node.arguments[0]);
  return tag !== null && tag.toLowerCase() === "iframe";
}

function scanHtmlSnippet(filePath, html, baseLine, violations, iframes) {
  const tagPattern = /<iframe\b([\s\S]*?)>/gi;
  let tagMatch;
  while ((tagMatch = tagPattern.exec(html)) !== null) {
    const offsetLines = html.slice(0, tagMatch.index).split("\n").length - 1;
    const line = baseLine + offsetLines;
    iframes.push(`${filePath}:${line}`);
    const attrsText = tagMatch[1];
    const attrPattern = /\s+([a-zA-Z_:][-a-zA-Z0-9_:.]*)(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+))?/g;
    let attrMatch;
    while ((attrMatch = attrPattern.exec(attrsText)) !== null) {
      const attrName = attrMatch[1].toLowerCase();
      if (FORBIDDEN_ATTRS.has(attrName)) {
        violations.push(`${filePath}:${line}: HTML <iframe> carries forbidden attribute "${attrMatch[1]}"`);
      }
    }
  }
}

export function scanSource(filePath, text) {
  const violations = [];
  const iframes = [];
  if (path.extname(filePath).toLowerCase() === ".html") {
    scanHtmlSnippet(filePath, text, 1, violations, iframes);
    return { iframes, violations };
  }

  const sf = ts.createSourceFile(filePath, text, ts.ScriptTarget.Latest, true, scriptKindFor(filePath));
  const iframeVars = new Set();

  // Pass 1: find all JSX <iframe> tags, createElement("iframe") calls,
  // React.createElement("iframe", props) props objects, HTML snippets and
  // variables assigned a created iframe.
  function collect(node) {
    if (ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node)) {
      const tag = node.tagName.getText(sf);
      if (tag.toLowerCase() === "iframe") {
        const line = lineOf(sf, node.getStart(sf));
        iframes.push(`${filePath}:${line}`);
        for (const prop of node.attributes.properties) {
          if (ts.isJsxAttribute(prop)) {
            const name = prop.name.getText(sf);
            if (FORBIDDEN_ATTRS.has(name.toLowerCase())) {
              violations.push(`${filePath}:${lineOf(sf, prop.getStart(sf))}: JSX <iframe> carries forbidden attribute "${name}"`);
            }
          } else if (ts.isJsxSpreadAttribute(prop)) {
            violations.push(`${filePath}:${lineOf(sf, prop.getStart(sf))}: JSX <iframe> uses a spread attribute that could inject allow/allowfullscreen`);
          }
        }
      }
    } else if (isCreateIframeCall(node)) {
      const line = lineOf(sf, node.getStart(sf));
      iframes.push(`${filePath}:${line}`);
      if (node.arguments.length >= 2) {
        const propsArg = node.arguments[1];
        if (ts.isObjectLiteralExpression(propsArg)) {
          for (const prop of propsArg.properties) {
            if (ts.isPropertyAssignment(prop) || ts.isShorthandPropertyAssignment(prop)) {
              const name = propertyNameText(prop.name, sf);
              if (name && FORBIDDEN_ATTRS.has(name.toLowerCase())) {
                violations.push(`${filePath}:${lineOf(sf, prop.getStart(sf))}: createElement("iframe") carries forbidden prop "${name}"`);
              }
            } else if (ts.isSpreadAssignment(prop)) {
              violations.push(`${filePath}:${lineOf(sf, prop.getStart(sf))}: createElement("iframe") spreads props that could inject allow/allowfullscreen`);
            }
          }
        } else if (propsArg.kind !== ts.SyntaxKind.NullKeyword && !(ts.isIdentifier(propsArg) && propsArg.text === "undefined")) {
          violations.push(`${filePath}:${lineOf(sf, propsArg.getStart(sf))}: createElement("iframe") passes non-literal props`);
        }
      }
      if (ts.isVariableDeclaration(node.parent) && ts.isIdentifier(node.parent.name)) {
        iframeVars.add(node.parent.name.text);
      } else if (
        ts.isBinaryExpression(node.parent) &&
        node.parent.operatorToken.kind === ts.SyntaxKind.EqualsToken &&
        ts.isIdentifier(node.parent.left)
      ) {
        iframeVars.add(node.parent.left.text);
      }
    } else if (ts.isStringLiteral(node) || ts.isNoSubstitutionTemplateLiteral(node)) {
      if (/<iframe\b/i.test(node.text)) {
        scanHtmlSnippet(filePath, node.text, lineOf(sf, node.getStart(sf)), violations, iframes);
      }
    } else if (ts.isTemplateExpression(node)) {
      const combined = node.head.text + node.templateSpans.map((span) => "__EXPR__" + span.literal.text).join("");
      if (/<iframe\b/i.test(combined)) {
        scanHtmlSnippet(filePath, combined, lineOf(sf, node.getStart(sf)), violations, iframes);
      }
    }
    ts.forEachChild(node, collect);
  }
  collect(sf);

  // Pass 2: check DOM attribute setters and property assignments on iframe variables.
  function checkDomMutations(node) {
    if (ts.isCallExpression(node) && ts.isPropertyAccessExpression(node.expression)) {
      const method = node.expression.name.text;
      const receiver = node.expression.expression;
      const targetsIframe = (ts.isIdentifier(receiver) && iframeVars.has(receiver.text)) || isCreateIframeCall(receiver);
      if (targetsIframe && (method === "setAttribute" || method === "setAttributeNS")) {
        const attrArg = method === "setAttribute" ? node.arguments[0] : node.arguments[1];
        const attrName = staticString(attrArg);
        if (attrName === null) {
          violations.push(`${filePath}:${lineOf(sf, node.getStart(sf))}: iframe.${method}() uses a non-literal attribute name`);
        } else if (FORBIDDEN_ATTRS.has(attrName.toLowerCase())) {
          violations.push(`${filePath}:${lineOf(sf, node.getStart(sf))}: iframe.${method}("${attrName}") is forbidden`);
        }
      }
    } else if (ts.isBinaryExpression(node) && node.operatorToken.kind === ts.SyntaxKind.EqualsToken) {
      const lhs = node.left;
      if (ts.isPropertyAccessExpression(lhs) && ts.isIdentifier(lhs.expression) && iframeVars.has(lhs.expression.text)) {
        const prop = lhs.name.text;
        if (FORBIDDEN_ATTRS.has(prop.toLowerCase())) {
          violations.push(`${filePath}:${lineOf(sf, node.getStart(sf))}: iframe.${prop} assignment is forbidden`);
        }
      } else if (ts.isElementAccessExpression(lhs) && ts.isIdentifier(lhs.expression) && iframeVars.has(lhs.expression.text)) {
        const key = staticString(lhs.argumentExpression);
        if (key && FORBIDDEN_ATTRS.has(key.toLowerCase())) {
          violations.push(`${filePath}:${lineOf(sf, node.getStart(sf))}: iframe[${JSON.stringify(key)}] assignment is forbidden`);
        }
      }
    }
    ts.forEachChild(node, checkDomMutations);
  }
  if (iframeVars.size > 0 || iframes.length > 0) checkDomMutations(sf);

  return { iframes, violations };
}

function walkFiles(dir) {
  const out = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) out.push(...walkFiles(full));
    else if (SOURCE_EXTENSIONS.has(path.extname(entry.name).toLowerCase()) || entry.name.toLowerCase().endsWith(".html")) {
      out.push(full);
    }
  }
  return out.sort();
}

// Self-tests: prove the checker catches every forbidden form and accepts clean iframes.
const forbiddenSamples = [
  ["jsx-allow.tsx", `export const A = () => <iframe src="/preview/x" sandbox="allow-scripts" allow="fullscreen" />;`],
  ["jsx-allow-other.tsx", `export const A = () => <iframe src="/preview/x" allow="clipboard-read" />;`],
  ["jsx-allowFullScreen.tsx", `export const A = () => <iframe src="/preview/x" allowFullScreen />;`],
  ["jsx-allowFullScreen-bool.tsx", `export const A = () => <iframe src="/preview/x" allowFullScreen={true} />;`],
  ["jsx-allowfullscreen-lower.tsx", `export const A = () => <iframe src="/preview/x" allowfullscreen />;`],
  ["jsx-open-close.tsx", `export const A = () => <iframe src="/preview/x" allow="fullscreen"></iframe>;`],
  ["jsx-spread.tsx", `export const A = (p: any) => <iframe src="/preview/x" {...p} />;`],
  ["react-create-allow.ts", `import React from "react"; export const a = React.createElement("iframe", { src: "/x", allow: "fullscreen" });`],
  ["react-create-af.ts", `import React from "react"; export const a = React.createElement("iframe", { src: "/x", allowFullScreen: true });`],
  ["dom-setAttribute-allow.ts", `const f = document.createElement("iframe"); f.setAttribute("allow", "fullscreen");`],
  ["dom-setAttribute-af.ts", `const f = document.createElement("iframe"); f.setAttribute("allowFullScreen", "");`],
  ["dom-prop-allow.ts", `const f = document.createElement("iframe"); f.allow = "fullscreen";`],
  ["dom-prop-af.ts", `const f = document.createElement("iframe"); f.allowFullscreen = true;`],
  ["dom-bracket-allow.ts", `const f = document.createElement("iframe"); f["allow"] = "fullscreen";`],
  ["html-string-allow.ts", `export const s = '<iframe sandbox="allow-scripts" allow="fullscreen" src="/preview/x"></iframe>';`],
  ["html-template-af.ts", "export const s = (u: string) => `<iframe src=\"${u}\" allowfullscreen></iframe>`;"],
  ["raw-html.html", `<!doctype html><html><body><iframe src="/preview/x" allow="fullscreen"></iframe></body></html>`],
];
for (const [name, sample] of forbiddenSamples) {
  const result = scanSource(name, sample);
  assert.ok(result.violations.length > 0, `expected checker to catch ${name}`);
}

const cleanSamples = [
  ["jsx-clean.tsx", `export const A = () => <iframe title="Lesson" sandbox="allow-scripts allow-downloads allow-modals" src="/preview/x" />;`],
  ["dom-clean.ts", `const f = document.createElement("iframe"); f.setAttribute("sandbox", "allow-same-origin allow-modals"); f.srcdoc = "<p>ok</p>";`],
  ["html-clean.html", `<!doctype html><html><body><iframe sandbox="allow-scripts" src="/preview/x"></iframe></body></html>`],
  ["non-iframe-allow.tsx", `export const A = () => <div data-allow="fullscreen" />;`],
];
for (const [name, sample] of cleanSamples) {
  const result = scanSource(name, sample);
  assert.deepEqual(result.violations, [], `unexpected violation in clean sample ${name}`);
}

// Scan every workspace source file and apps/workspace/index.html.
const files = [path.join(WORKSPACE_ROOT, "index.html"), ...walkFiles(SRC_DIR)];
const foundIframes = [];
const violations = [];
for (const fullPath of files) {
  const rel = path.relative(WORKSPACE_ROOT, fullPath).split(path.sep).join("/");
  const result = scanSource(rel, fs.readFileSync(fullPath, "utf8"));
  foundIframes.push(...result.iframes);
  violations.push(...result.violations);
}

assert.deepEqual(violations, [], `Forbidden iframe attributes found:\n${violations.join("\n")}`);

// Prove the scan actually inspected every known workspace iframe.
for (const expected of ["src/Teach.tsx:", "src/PlanChart.tsx:", "src/Library.tsx:", "src/reportTableExport.ts:"]) {
  assert.ok(foundIframes.some((entry) => entry.startsWith(expected)), `expected to inspect an iframe in ${expected}`);
}

console.log(`Iframe attributes static check passed (${files.length} workspace files scanned, ${foundIframes.length} iframes verified free of allow/allowfullscreen, ${forbiddenSamples.length} negative and ${cleanSamples.length} positive self-tests passed).`);
