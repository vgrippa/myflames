// Strict workspace Content-Security-Policy browser check: verifies the served
// header, navigates across Home, Server, Query editor (including the regex find
// worker), Plans (importing a real fixture and switching chart views) and Learn
// (catalog plus an active sandboxed lesson frame) with zero
// securitypolicyviolation events or CSP console errors, and proves inline
// script, eval and off-origin fetch are actively blocked by the policy.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import puppeteer from "puppeteer";
import { readyFrame } from "./chrome-helpers.mjs";

const root = fileURLToPath(new URL("../../../", import.meta.url));
const directory = await fs.mkdtemp(path.join(os.tmpdir(), "myflames-csp-"));
const rawPlan = await fs.readFile(path.join(root, "test/mysql-explain-json-sample.json"), "utf8");

const server = spawn(
  process.env.PYTHON || "python3",
  [
    "-c",
    "from myflames.ui import WorkspaceServer; import sys; s=WorkspaceServer(store_path=sys.argv[1]); print(s.launch_url, file=sys.stderr, flush=True); s.serve_forever()",
    path.join(directory, "workspace.sqlite3"),
  ],
  { cwd: root, env: { ...process.env, HOME: directory, USERPROFILE: directory, MYFLAMES_SECRET_BACKEND: "vault" } },
);

const browserArgs = (process.env.MYFLAMES_BROWSER_ARGS || "").split(/\s+/).filter(Boolean);
let browser;
try {
  const launchUrl = await new Promise((resolve, reject) => {
    let output = "";
    const timer = setTimeout(() => reject(new Error("UI did not start: " + output)), 10000);
    server.once("error", (error) => { clearTimeout(timer); reject(error); });
    server.once("exit", (code) => { clearTimeout(timer); reject(new Error(`UI exited: ${code}: ${output}`)); });
    server.stderr.on("data", (chunk) => {
      output += chunk;
      const match = output.match(/http:\/\/127\.0\.0\.1:\d+\/#launch=[A-Za-z0-9_-]+/);
      if (match) { clearTimeout(timer); resolve(match[0]); }
    });
  });

  const origin = new URL(launchUrl).origin;
  browser = await puppeteer.launch({ headless: "shell", args: browserArgs });
  const page = await browser.newPage();
  const pageErrors = [];
  const cspConsole = [];
  let findWorkerCsp = null;

  page.on("pageerror", (error) => pageErrors.push(String(error)));
  page.on("response", (response) => {
    if (new URL(response.url()).pathname === "/assets/find-worker.js") {
      findWorkerCsp = response.headers()["content-security-policy"] || "";
    }
  });
  page.on("console", (msg) => {
    const text = msg.text();
    if (/content security policy/i.test(text)) cspConsole.push(text);
  });

  // Collect every securitypolicyviolation from document parse onwards.
  await page.evaluateOnNewDocument(() => {
    window.__cspViolations = [];
    document.addEventListener("securitypolicyviolation", (ev) => {
      window.__cspViolations.push({
        directive: ev.violatedDirective,
        effectiveDirective: ev.effectiveDirective,
        blockedURI: ev.blockedURI,
        sourceFile: ev.sourceFile,
        lineNumber: ev.lineNumber,
      });
    });
  });

  await page.setViewport({ width: 1440, height: 900 });
  const navResponse = await page.goto(launchUrl, { waitUntil: "networkidle0" });
  const rootCspHeader = navResponse?.headers()["content-security-policy"] || "";
  await page.waitForSelector(".home-start");

  // 1. Served root page carries the strict workspace CSP header.
  assert.ok(rootCspHeader, "GET / carries a Content-Security-Policy header");
  for (const directive of [
    "default-src 'none'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data:",
    "font-src 'self'",
    "connect-src 'self'",
    "frame-src 'self'",
    "worker-src 'self'",
    "object-src 'none'",
    "base-uri 'none'",
    "frame-ancestors 'none'",
    "form-action 'none'",
  ]) {
    assert.ok(rootCspHeader.includes(directive), `workspace CSP includes ${directive}: ${rootCspHeader}`);
  }
  const scriptSrc = rootCspHeader.split(";").map((s) => s.trim()).find((s) => s.startsWith("script-src ")) || "";
  assert.ok(!scriptSrc.includes("unsafe-inline"), "script-src never allows unsafe-inline");
  assert.ok(!scriptSrc.includes("unsafe-eval"), "script-src never allows unsafe-eval");

  // External theme-boot script is loaded from 'self' with no inline scripts in DOM.
  const scriptAudit = await page.evaluate(() => {
    const tags = [...document.querySelectorAll("script")];
    return {
      total: tags.length,
      inline: tags.filter((el) => !el.getAttribute("src")).length,
      hasThemeBoot: tags.some((el) => el.getAttribute("src") === "/assets/theme-boot.js"),
    };
  });
  assert.ok(scriptAudit.total >= 2, "workspace loads external scripts");
  assert.equal(scriptAudit.inline, 0, "workspace DOM has zero inline scripts");
  assert.equal(scriptAudit.hasThemeBoot, true, "theme-boot.js loads from /assets/");

  const assertZeroViolations = async (area) => {
    const violations = await page.evaluate(() => window.__cspViolations.slice());
    assert.deepEqual(violations, [], `${area}: zero securitypolicyviolation events`);
    assert.deepEqual(cspConsole, [], `${area}: zero CSP console errors`);
    assert.deepEqual(pageErrors, [], `${area}: zero uncaught page errors`);
  };

  // Home
  await assertZeroViolations("Home");

  // 2. Server place
  await page.locator(".main-nav button ::-p-text(Server)").click();
  await page.waitForSelector('[data-place="server"]');
  await new Promise((resolve) => setTimeout(resolve, 250));
  await assertZeroViolations("Server");

  // 3. Query editor (including Find regex worker under worker-src 'self')
  await page.locator(".main-nav button ::-p-text(Query editor)").click();
  await page.waitForSelector(".cm-editor");
  // Open Find bar (Mod+F) and trigger regex search so /assets/find-worker.js runs.
  await page.click(".cm-content");
  await page.keyboard.down("Meta");
  await page.keyboard.press("KeyF");
  await page.keyboard.up("Meta");
  const findInput = await page.waitForSelector('.sql-find-field[aria-label="Find"]', { timeout: 3000 }).catch(async () => {
    await page.keyboard.down("Control");
    await page.keyboard.press("KeyF");
    await page.keyboard.up("Control");
    return page.waitForSelector('.sql-find-field[aria-label="Find"]', { timeout: 5000 });
  });
  await page.click('button[aria-label="Regular expression"]');
  await findInput.type("SELECT\\s+\\d");
  await page.waitForFunction(() => {
    const count = document.querySelector(".sql-find-count")?.textContent || "";
    const err = document.querySelector(".sql-find-error")?.textContent || "";
    return (/\d+ of \d+/.test(count) || /No results/i.test(count)) && !err;
  }, { timeout: 5000 });
  assert.equal(findWorkerCsp, "default-src 'none'", "/assets/find-worker.js carries default-src 'none' CSP");
  await assertZeroViolations("Query editor");

  // 4. Plans (import a real fixture plan and render native charts)
  await page.locator(".main-nav button ::-p-text(Plans)").click();
  await page.waitForSelector('[data-place="plans"]');
  await page.locator("button ::-p-text(Import plan)").click();
  const planArea = await page.waitForSelector("dialog[open] textarea");
  await planArea.evaluate((el, text) => {
    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set;
    setter.call(el, text);
    el.dispatchEvent(new Event("input", { bubbles: true }));
  }, rawPlan);
  await page.locator("dialog[open] button ::-p-text(Analyze plan)").click();
  await page.waitForSelector(".plan-heading");
  await page.waitForSelector("svg");
  for (const viewName of ["Diagram", "Tree", "Bar chart", "Flame graph"]) {
    const tab = await page.$(`[role="tablist"] button ::-p-text(${viewName})`).catch(() => null);
    if (tab) {
      await tab.click();
      await new Promise((resolve) => setTimeout(resolve, 150));
    }
  }
  await assertZeroViolations("Plans");

  // 5. Learn (catalog and an active sandboxed lesson frame)
  await page.locator(".main-nav button ::-p-text(Learn)").click();
  await page.waitForSelector('.lesson-card[data-lesson="full_scan"]');
  await assertZeroViolations("Learn catalog");
  await page.locator("button ::-p-text(Start learning)").click();
  await page.waitForSelector(".lesson-frame");
  const frameSrc = await page.$eval(".lesson-frame", (el) => el.getAttribute("src") || "");
  assert.match(frameSrc, /^\/preview\/[A-Za-z0-9_-]{32,64}$/, "lesson iframe loads from /preview/<token>");
  const lessonFrame = await readyFrame(page, ".lesson-frame", "#btn-play");
  await lessonFrame.waitForFunction(() => typeof teachFocus !== "undefined");
  const lessonState = await lessonFrame.evaluate(() => {
    let parentReadable = false;
    try { parentReadable = !!parent.document; } catch { /* expected opaque sandbox */ }
    return { origin: window.origin, parentReadable };
  });
  assert.equal(lessonState.origin, "null", "lesson iframe stays in an opaque sandbox origin");
  assert.equal(lessonState.parentReadable, false, "lesson iframe cannot read the parent workspace");
  await assertZeroViolations("Learn lesson");

  // 5b. Preview frame isolation: direct top-level navigation to /preview/<token>
  // is refused (403, Sec-Fetch-Dest: document), and an iframe loaded without
  // the HTML sandbox attribute still gets an opaque "null" origin from the
  // response's HTTP Content-Security-Policy sandbox directive.
  const topPage = await browser.newPage();
  try {
    const topResponse = await topPage.goto(origin + frameSrc, { waitUntil: "networkidle0" });
    assert.equal(topResponse?.status(), 403, "top-level navigation to /preview/<token> is refused with 403");
    const topBody = await topPage.evaluate(() => document.body?.innerText || "");
    assert.match(topBody, /workspace frame/i, "top-level preview refusal explains frame-only access");
    assert.ok(!topBody.includes("teachFocus"), "top-level preview refusal does not serve preview HTML");
  } finally {
    await topPage.close();
  }
  await page.evaluate((src) => new Promise((resolve, reject) => {
    const frame = document.createElement("iframe");
    frame.id = "csp-unsandboxed-preview-probe";
    frame.src = src;
    frame.onload = () => resolve();
    frame.onerror = () => reject(new Error("unsandboxed preview iframe failed to load"));
    document.body.appendChild(frame);
  }), frameSrc);
  const unsandboxedEl = await page.$("#csp-unsandboxed-preview-probe");
  assert.equal(await unsandboxedEl.evaluate((el) => el.getAttribute("sandbox")), null, "probe iframe has no sandbox attribute");
  const unsandboxedFrame = await unsandboxedEl.contentFrame();
  await unsandboxedFrame.waitForSelector("#btn-play");
  const unsandboxedState = await unsandboxedFrame.evaluate(() => {
    let parentReadable = false;
    try { parentReadable = !!parent.document; } catch { /* expected opaque origin from HTTP CSP sandbox */ }
    return { origin: window.origin, parentReadable };
  });
  assert.equal(unsandboxedState.origin, "null", "preview in an iframe without sandbox attribute still has origin 'null'");
  assert.equal(unsandboxedState.parentReadable, false, "preview in an iframe without sandbox attribute cannot read parent");
  await page.evaluate(() => document.getElementById("csp-unsandboxed-preview-probe")?.remove());
  await assertZeroViolations("Preview isolation probe");

  // 6. Active enforcement probes on the workspace page: inline script, string
  // eval (via setTimeout, which runs outside CDP's privileged Runtime.evaluate
  // context) and off-origin fetch.
  const enforced = await page.evaluate(async () => {
    window.__cspViolations.length = 0;
    window.__inlineRan = false;
    window.__evalRan = false;
    const script = document.createElement("script");
    script.textContent = "window.__inlineRan = true;";
    document.head.appendChild(script);
    script.remove();
    // Intentional CSP probe: string-based setTimeout is governed by unsafe-eval.
    setTimeout("window.__evalRan = true;", 0);
    const fetchBlocked = await fetch("http://127.0.0.1:65534/").then(() => false, () => true);
    await new Promise((resolve) => setTimeout(resolve, 150));
    return {
      inlineRan: window.__inlineRan,
      evalRan: window.__evalRan,
      fetchBlocked,
      directives: window.__cspViolations.map((v) => v.effectiveDirective || v.directive),
    };
  });
  assert.equal(enforced.inlineRan, false, "inline script is blocked by script-src 'self'");
  assert.equal(enforced.evalRan, false, "string eval is blocked by script-src 'self'");
  assert.equal(enforced.fetchBlocked, true, "off-origin fetch is blocked by connect-src 'self'");
  assert.ok(enforced.directives.filter((d) => d.startsWith("script-src")).length >= 2,
    "both inline script and eval violations recorded: " + JSON.stringify(enforced.directives));
  assert.ok(enforced.directives.some((d) => d.startsWith("connect-src")),
    "connect-src violation recorded: " + JSON.stringify(enforced.directives));

  console.log("Workspace CSP suite passed: strict header, zero violations across Home, Server, Query editor, Plans and Learn, and inline script / eval / off-origin fetch blocked.");
} finally {
  if (browser) await browser.close();
  server.kill("SIGTERM");
  await fs.rm(directory, { recursive: true, force: true }).catch(() => {});
}
