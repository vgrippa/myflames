// Abuse suite for SA2-1: an exported HTML report built from a plan whose
// table name and alias hold "</script><img src=x onerror=...>" must not run
// plan text as script. The teach dialog's lesson frame is sandboxed with
// allow-scripts + allow-same-origin, so a script terminator inside the
// JSON bootstrap would execute with reach into the report page. The report
// is opened as file://, every operator gets a fresh page (closing a lesson
// blanks the next one), and the checks assert:
//   - the top document gains no attribute from injected markup,
//   - the lesson frame has no extra element (no img src=x, no on* handlers),
//   - the hostile note still round-trips as inert text (subtitle, hooks).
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
    // First pass: read the teach indexes and the payload round-trip.
    const probe = await browser.newPage();
    await probe.goto(url, { waitUntil: 'load' });
    await probe.waitForSelector('#chart-panel [data-teach-index]');
    const setup = await probe.evaluate(() => {
      const indexes = [...new Set([...document.querySelectorAll('#chart-panel [data-teach-index]')]
        .map((el) => el.getAttribute('data-teach-index')))];
      const hooks = window.__MYFLAMES_TEACH_HOOKS || [];
      return { indexes, notes: hooks.map((hook) => hook.note || '') };
    });
    await probe.close();
    assert.ok(setup.indexes.length > 0, file + ': teach indexes are drawn');
    assert.ok(setup.notes.some((note) => note.includes(markers[file])),
      file + ': the hostile table name round-trips as plain data in the hooks payload');

    // One fresh page per operator: closing a lesson blanks the next one.
    let hostileNoteSeen = false;
    for (const index of setup.indexes) {
      const page = await browser.newPage();
      const errors = [];
      page.on('pageerror', (error) => errors.push(String(error)));
      await page.goto(url, { waitUntil: 'load' });
      await page.waitForSelector('#chart-panel [data-teach-index]');
      const result = await page.evaluate(async (idx) => {
        const before = document.documentElement.getAttributeNames();
        const target = document.querySelector('#chart-panel [data-teach-index="' + idx + '"]');
        (target.querySelector('rect, text') || target).dispatchEvent(new MouseEvent('click', { bubbles: true }));
        const cta = document.getElementById('open-teach-btn');
        if (cta.hidden) return { error: 'CTA stayed hidden after operator click' };
        cta.click();
        const frame = document.getElementById('teach-dialog-frame');
        await new Promise((resolve) => {
          if (frame.contentDocument && frame.contentDocument.readyState === 'complete') return resolve();
          frame.addEventListener('load', () => resolve(), { once: true });
          setTimeout(resolve, 3000);
        });
        // Give any injected handler a beat to run before inspecting.
        await new Promise((resolve) => setTimeout(resolve, 400));
        const doc = frame.contentDocument;
        return {
          before,
          after: document.documentElement.getAttributeNames(),
          imgs: doc ? [...doc.querySelectorAll('img')].map((img) => img.getAttribute('src')) : ['<no frame document>'],
          handlers: doc ? doc.querySelectorAll('[onerror], [onload]').length : -1,
          subtitle: (document.getElementById('teach-dialog-subtitle') || { textContent: '' }).textContent,
          note: ((window.__MYFLAMES_TEACH_HOOKS || [])[Number(idx)] || {}).note || '',
          srcdoc: frame.getAttribute('srcdoc') || '',
          bodyChildren: doc && doc.body ? doc.body.children.length : 0,
        };
      }, index);
      await page.close();
      assert.equal(result.error, undefined, file + ' operator ' + index + ': lesson opens');
      assert.deepEqual(result.after, result.before,
        file + ' operator ' + index + ': injected markup gained no attribute on the report document');
      assert.deepEqual(result.imgs, [],
        file + ' operator ' + index + ': the lesson frame has no extra img element');
      assert.equal(result.handlers, 0,
        file + ' operator ' + index + ': the lesson frame has no inline event handlers');
      assert.ok(result.bodyChildren > 0, file + ' operator ' + index + ': the lesson rendered');
      assert.equal(result.subtitle, result.note.slice(0, 180),
        file + ' operator ' + index + ': the subtitle is the hook note, inert text');
      if (result.note.includes(markers[file])) hostileNoteSeen = true;
      assert.equal((result.srcdoc.match(/var ctx=/g) || []).length, 1,
        file + ' operator ' + index + ': exactly one bootstrap payload');
      assert.ok(!result.srcdoc.includes('</script><img'),
        file + ' operator ' + index + ': the srcdoc payload never carries a raw script terminator');
      assert.deepEqual(errors, [], file + ' operator ' + index + ': no page errors');
    }
    assert.ok(hostileNoteSeen,
      file + ': the scan operator carries the hostile note through the whole flow');
  }
} finally {
  await browser.close();
}
console.log('Report teach abuse: hostile table name and alias stay inert data in the exported report and its lesson frames passed');
