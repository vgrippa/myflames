// Abuse suite for SA2-1: an exported HTML report built from a plan whose
// table name and alias hold "</script><img src=x onerror=...>" must not run
// plan text as script. The report carries a Content-Security-Policy meta
// that denies every network request, and the teach dialog's lesson frame is
// sandboxed with allow-scripts only (no allow-same-origin), so even script
// running inside a lesson could not reach the report page or the network.
// The report is opened as file://, every operator gets a fresh page (closing
// a lesson blanks the next one), and the checks assert:
//   - the top document gains no attribute from injected markup,
//   - the lesson frame has no extra element (no img src=x, no on* handlers),
//   - the hostile note still round-trips as inert text (subtitle, hooks),
//   - the CSP meta is present and keeps the network fully closed,
//   - a fetch and an image load to http:// are blocked before any request,
//   - the lesson frame is sandboxed without allow-same-origin and still
//     renders every operator's lesson (the report sizes the frame from the
//     lesson's own postMessage, read here through the browser, never through
//     contentDocument, which the sandbox denies the report page).
// No server, no sockets: the Python step renders two report files locally.
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import puppeteer from 'puppeteer';

const root = fileURLToPath(new URL('../../../', import.meta.url));
const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'myflames-report-abuse-'));
const HOSTILE_TABLE = "users</script><img src=x onerror=top.document.documentElement.setAttribute('data-pwned-note','1')>";
const HOSTILE_ALIAS = "</script><img src=x onerror=top.document.documentElement.setAttribute('data-pwned-query','1')>";
// String replacers expand $& $` and $' in plan text; the lesson must keep it literal.
const DOLLAR_TABLE = "users$`x$'y$&z";
execFileSync(process.env.PYTHON || 'python3', ['-c', `
import json, sys
from pathlib import Path
from myflames.output_html_report import render_html_report
out = Path(sys.argv[1])
hostile = ${JSON.stringify(HOSTILE_TABLE)}
alias = ${JSON.stringify(HOSTILE_ALIAS)}
dollar = ${JSON.stringify(DOLLAR_TABLE)}
def make_plan(hostile):
  return json.dumps({
    "operation": "Nested loop inner join",
    "actual_last_row_ms": 20, "actual_rows": 10, "actual_loops": 1,
    "inputs": [
        {"operation": "Table scan on " + hostile, "access_type": "table",
         "table_name": hostile, "rows": 100,
         "actual_last_row_ms": 8, "actual_rows": 100, "actual_loops": 1},
        {"operation": "Index lookup on orders using idx (id = t.id)",
         "access_type": "index", "table_name": "orders", "index_name": "idx", "rows": 5,
         "actual_last_row_ms": 12, "actual_rows": 10, "actual_loops": 10},
    ],
})
plan = make_plan(hostile)
query = "SELECT u.name AS \`%s\` FROM users u JOIN orders o ON u.id = o.user_id" % alias
for name, hidden in (("hostile.html", False), ("hostile-hidden.html", True)):
    (out / name).write_text(render_html_report(
        plan, view_type="flamegraph", query_text=query, hide_literals=hidden))
(out / "dollar.html").write_text(render_html_report(
    make_plan(dollar), view_type="flamegraph", query_text="SELECT 1", hide_literals=False))
`, directory], { cwd: root });

const files = ['hostile.html', 'hostile-hidden.html', 'dollar.html'];
const markers = { 'hostile.html': 'users</script>', 'hostile-hidden.html': 'users</script>', 'dollar.html': DOLLAR_TABLE };
const browser = await puppeteer.launch({ headless: 'shell' });
try {
  for (const file of files) {
    const url = pathToFileURL(path.join(directory, file)).href;
    // First pass: read the teach indexes, the payload round-trip, the CSP,
    // the sandbox flags, and prove the page can issue no network request.
    const probe = await browser.newPage();
    const probeResponses = [];
    const probeFailures = [];
    probe.on('response', (r) => { if (/^https?:/.test(r.url())) probeResponses.push(r.url()); });
    probe.on('requestfailed', (r) => {
      if (/^https?:/.test(r.url())) probeFailures.push(r.url() + ' :: ' + (r.failure() || {}).errorText);
    });
    await probe.goto(url, { waitUntil: 'load' });
    await probe.waitForSelector('#chart-panel [data-teach-index]');
    const setup = await probe.evaluate(() => {
      const indexes = [...new Set([...document.querySelectorAll('#chart-panel [data-teach-index]')]
        .map((el) => el.getAttribute('data-teach-index')))];
      const hooks = window.__MYFLAMES_TEACH_HOOKS || [];
      const meta = document.querySelector('meta[http-equiv="Content-Security-Policy"]');
      const frame = document.getElementById('teach-dialog-frame');
      return {
        indexes,
        notes: hooks.map((hook) => hook.note || ''),
        csp: meta ? meta.getAttribute('content') : null,
        sandbox: frame ? frame.getAttribute('sandbox') : null,
      };
    });
    // A fetch and an image load to http:// must be refused by the CSP before
    // any request is issued; each block raises a securitypolicyviolation.
    const net = await probe.evaluate(() => new Promise((resolve) => {
      const violations = [];
      document.addEventListener('securitypolicyviolation', (e) => violations.push(e.violatedDirective));
      const out = { fetchBlocked: false, imgBlocked: false };
      let pending = 2;
      const finish = () => {
        pending -= 1;
        if (pending === 0) setTimeout(() => resolve({ ...out, violations }), 200);
      };
      fetch('http://myflames-csp.invalid/probe').then(finish, () => { out.fetchBlocked = true; finish(); });
      const img = new Image();
      img.onload = finish;
      img.onerror = () => { out.imgBlocked = true; finish(); };
      img.src = 'http://myflames-csp.invalid/probe.png';
      setTimeout(() => resolve({ ...out, violations, timedOut: true }), 4000);
    }));
    await probe.close();
    assert.ok(setup.indexes.length > 0, file + ': teach indexes are drawn');
    assert.ok(setup.notes.some((note) => note.includes(markers[file])),
      file + ': the hostile table name round-trips as plain data in the hooks payload');
    assert.ok(setup.csp, file + ': the report carries a Content-Security-Policy meta');
    for (const directive of ["default-src 'none'", "script-src 'unsafe-inline'", "style-src 'unsafe-inline'",
      "connect-src 'none'", "form-action 'none'", "base-uri 'none'"]) {
      assert.ok(setup.csp.includes(directive), file + ': the CSP keeps "' + directive + '"');
    }
    assert.ok(!setup.csp.includes('unsafe-eval'), file + ': the CSP never allows eval');
    assert.equal(setup.sandbox, 'allow-scripts',
      file + ': the lesson frame is sandboxed without allow-same-origin');
    assert.equal(net.timedOut, undefined, file + ': the network probe settled');
    assert.ok(net.fetchBlocked, file + ': a fetch to http:// is blocked by the CSP');
    assert.ok(net.imgBlocked, file + ': an image load from http:// is blocked by the CSP');
    assert.ok(net.violations.includes('connect-src'), file + ': the fetch block raises a connect-src violation');
    assert.ok(net.violations.includes('img-src'), file + ': the image block raises an img-src violation');
    assert.deepEqual(probeResponses, [], file + ': no http(s) request from the report page ever got a response');
    assert.deepEqual(probeFailures.map((f) => f.split(' :: ')[0]).sort(),
      ['http://myflames-csp.invalid/probe.png'],
      file + ': only the probed image reached the network stack');
    assert.ok(/csp/i.test(probeFailures[0].split(' :: ')[1] || ''),
      file + ': the image was stopped by the CSP, not by DNS or the network');

    // One fresh page per operator: closing a lesson blanks the next one.
    let hostileNoteSeen = false;
    for (const index of setup.indexes) {
      const page = await browser.newPage();
      const errors = [];
      page.on('pageerror', (error) => errors.push(String(error)));
      const requests = [];
      page.on('request', (r) => { if (/^https?:/.test(r.url())) requests.push(r.url()); });
      await page.goto(url, { waitUntil: 'load' });
      await page.waitForSelector('#chart-panel [data-teach-index]');
      const open = await page.evaluate((idx) => {
        const before = document.documentElement.getAttributeNames();
        const target = document.querySelector('#chart-panel [data-teach-index="' + idx + '"]');
        (target.querySelector('rect, text') || target).dispatchEvent(new MouseEvent('click', { bubbles: true }));
        const cta = document.getElementById('open-teach-btn');
        if (cta.hidden) return { error: 'CTA stayed hidden after operator click' };
        cta.click();
        return { before };
      }, index);
      assert.equal(open.error, undefined, file + ' operator ' + index + ': lesson opens');
      // The lesson frame is cross-origin to the report page (sandboxed
      // without allow-same-origin): the report sizes it from the lesson's
      // own postMessage, so the frame's inline height is the load signal.
      await page.waitForFunction(
        () => /^\d+px$/.test(document.getElementById('teach-dialog-frame').style.height || ''),
        { timeout: 5000 });
      // Give any injected handler a beat to run before inspecting.
      await new Promise((resolve) => setTimeout(resolve, 400));
      // Inspect the lesson through the browser: the sandbox denies the
      // report page (and this evaluate) any contentDocument access.
      const frames = page.frames().filter((f) => f !== page.mainFrame());
      assert.equal(frames.length, 1, file + ' operator ' + index + ': exactly one lesson frame');
      const inside = await frames[0].evaluate(() => ({
        imgs: [...document.querySelectorAll('img')].map((img) => img.getAttribute('src')),
        handlers: document.querySelectorAll('[onerror], [onload]').length,
        bodyChildren: document.body ? document.body.children.length : 0,
      }));
      const result = await page.evaluate((idx) => {
        const frame = document.getElementById('teach-dialog-frame');
        return {
          after: document.documentElement.getAttributeNames(),
          subtitle: (document.getElementById('teach-dialog-subtitle') || { textContent: '' }).textContent,
          note: ((window.__MYFLAMES_TEACH_HOOKS || [])[Number(idx)] || {}).note || '',
          srcdoc: frame.getAttribute('srcdoc') || '',
          sandbox: frame.getAttribute('sandbox') || '',
        };
      }, index);
      await page.close();
      assert.deepEqual(result.after, open.before,
        file + ' operator ' + index + ': injected markup gained no attribute on the report document');
      assert.deepEqual(inside.imgs, [],
        file + ' operator ' + index + ': the lesson frame has no extra img element');
      assert.equal(inside.handlers, 0,
        file + ' operator ' + index + ': the lesson frame has no inline event handlers');
      assert.ok(inside.bodyChildren > 0, file + ' operator ' + index + ': the lesson rendered');
      assert.equal(result.sandbox, 'allow-scripts',
        file + ' operator ' + index + ': the lesson frame stays sandboxed without allow-same-origin');
      assert.equal(result.subtitle, result.note.slice(0, 180),
        file + ' operator ' + index + ': the subtitle is the hook note, inert text');
      if (result.note.includes(markers[file])) hostileNoteSeen = true;
      assert.equal((result.srcdoc.match(/var ctx=/g) || []).length, 1,
        file + ' operator ' + index + ': exactly one bootstrap payload');
      assert.ok(!result.srcdoc.includes('</script><img'),
        file + ' operator ' + index + ': the srcdoc payload never carries a raw script terminator');
      assert.deepEqual(errors, [], file + ' operator ' + index + ': no page errors');
      assert.deepEqual(requests, [], file + ' operator ' + index + ': the lesson flow issues no network request');
    }
    assert.ok(hostileNoteSeen,
      file + ': the scan operator carries the hostile note through the whole flow');
  }
} finally {
  await browser.close();
}
console.log('Report teach abuse: hostile table name and alias stay inert data in the exported report and its sandboxed lesson frames, the CSP meta blocks every network request passed');
