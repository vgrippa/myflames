// Abuse suite for the two SA2 hardening fixes on preview and print frames:
//
// printReport (src/reportTableExport.ts) puts the printable report, built
// from untrusted server metadata, in a srcdoc iframe. The frame is now
// sandboxed with "allow-same-origin allow-modals" and never allow-scripts:
//   - a <script> block and an img onerror handler in the report content can
//     never run (asserts no attribute appears on the parent document),
//   - print() from the parent still reaches the sandboxed frame (spied on
//     the frame's window before onload fires),
//   - the afterprint listener removes the frame (verified by dispatching
//     afterprint on the frame's window; headless Chromium shows no print
//     dialog, so a real print() never fires it here),
//   - a real print() call in headless Chromium neither throws nor reaches
//     the error callback, so the cleanup path is untouched by the sandbox.
//
// safePreview (src/api.ts) inserts a Content-Security-Policy meta that keeps
// previewed report/plan HTML from issuing external requests or submitting
// forms. It must end up in the document head even when the page has no
// <head> tag or carries only a <header> element in the body (the old
// pattern /<head[^>]*>/i also matched "<header ...>", parking the policy in
// the body where browsers ignore it). The preview frames mirror Library.tsx
// (sandbox="allow-scripts"), so a reporter script inside the frame tells the
// parent whether the meta landed in the head, while request interception
// proves no external image fetch ever leaves the page. A form submission
// from a sandboxed srcdoc frame issues no navigation request at all in
// Chromium, so the form check listens for the securitypolicyviolation event
// the blocked submission raises (form-action), which only fires when the
// policy is enforced. No server: the modules are bundled with esbuild and
// run in one page.
import assert from 'node:assert/strict';
import { build } from 'esbuild';
import puppeteer from 'puppeteer';

const bundle = async (entryPoints, expose) => {
  const built = await build({ entryPoints, bundle: true, write: false, format: 'esm', platform: 'browser', loader: { '.css': 'empty' } });
  return built.outputFiles[0].text + '\n' + expose;
};
const printBundle = await bundle(['src/reportTableExport.ts'],
  'window.__printReport = printReport; window.__htmlReport = htmlReport;');
const previewBundle = await bundle(['src/api.ts'], 'window.__safePreview = safePreview;');

const MARK = 'myflames-csp.invalid';
// Two documents per layout: an image probe (run in the app's sandboxed
// preview frame) and a form probe (run unsandboxed; see the frame setup).
// Each reporter names whether the CSP meta parsed as head content.
const reporter = (id, kind) => `<script>
const violations = [];
document.addEventListener('securitypolicyviolation', (event) => violations.push(event.violatedDirective));
${kind === 'form' ? "document.getElementById('f').submit();" : ''}
setTimeout(() => parent.postMessage({ kind: ${JSON.stringify(kind)}, id: ${JSON.stringify(id)},
  headMeta: !!document.querySelector('head meta[http-equiv="Content-Security-Policy"]'),
  violations }, '*'), 200);
</script></body></html>`;
const previewCase = (id, open) => ({
  id,
  probe: `${open}<body><img src="http://${MARK}/pixel-${id}.png" alt="">${reporter(id, 'probe')}`,
  form: `${open}<body><form id="f" action="http://${MARK}/submit-${id}" method="get"><input name="q" value="1"></form>${reporter(id, 'form')}`,
});
const cases = [
  // No <head> tag at all: the old code added no policy here.
  previewCase('no-head', '<!doctype html><html>'),
  // Only a <header> element: the old pattern matched it and parked the meta
  // in the body, where no browser applies it.
  previewCase('header-only', '<!doctype html><html><body><header class="masthead">x</header>'),
  // Controls: a real <head> tag, bare and with attributes.
  previewCase('real-head', '<!doctype html><html><head><title>x</title></head>'),
  previewCase('head-attrs', '<!doctype html><html><head lang="en" data-x="1"><title>x</title></head>'),
];

const hostilePrint = `<!doctype html><html><head><title>report</title></head><body>
<img src="http://${MARK}/print.png" onerror="parent.document.documentElement.setAttribute('data-pwned-img','1')">
<script>parent.document.documentElement.setAttribute('data-pwned-script','1')</script>
<p>Report rows</p></body></html>`;

const browser = await puppeteer.launch({ headless: 'shell' });
try {
  const page = await browser.newPage();
  await page.goto('about:blank');
  await page.addScriptTag({ content: printBundle, type: 'module' });
  await page.addScriptTag({ content: previewBundle, type: 'module' });
  const external = [];
  await page.setRequestInterception(true);
  page.on('request', (request) => {
    // The hostile print content's own <img> load is expected to surface (the
    // sandbox only stops script; the production report content carries its
    // own CSP from htmlReport). Only preview URLs are asserted on below.
    if (request.url().includes(MARK) && !request.url().endsWith('/print.png')) external.push(request.url());
    request.abort().catch(() => {});
  });

  // ---- printReport: no script runs, print is reached, cleanup works -------
  const print = await page.evaluate(async (content) => {
    const out = { printCalls: 0, errors: [] };
    // The frame is appended synchronously and print() runs from its onload,
    // so the observer always wins the race to install the spy.
    const observer = new MutationObserver((mutations) => {
      for (const mutation of mutations) {
        for (const node of mutation.addedNodes) {
          if (node.nodeType === 1 && node.matches?.('iframe[data-report-print]')) {
            const win = node.contentWindow;
            win.print = () => { out.printCalls += 1; };
          }
        }
      }
    });
    observer.observe(document.body, { childList: true });
    window.__printReport(content, (error) => out.errors.push(error));
    await new Promise((resolve) => setTimeout(resolve, 600));
    observer.disconnect();
    const frame = document.querySelector('iframe[data-report-print]');
    out.sandbox = frame ? frame.getAttribute('sandbox') : null;
    out.pwnedImg = document.documentElement.hasAttribute('data-pwned-img');
    out.pwnedScript = document.documentElement.hasAttribute('data-pwned-script');
    if (frame) {
      frame.contentWindow.dispatchEvent(new Event('afterprint'));
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
    out.removedAfterprint = !document.querySelector('iframe[data-report-print]');
    // A real print() in headless Chromium is a no-op: it must neither throw
    // nor report through the error callback, and the frame simply stays.
    out.realErrors = [];
    window.__printReport('<!doctype html><html><body><p>plain</p></body></html>',
      (error) => out.realErrors.push(error));
    await new Promise((resolve) => setTimeout(resolve, 300));
    document.querySelectorAll('iframe[data-report-print]').forEach((f) => f.remove());
    return out;
  }, hostilePrint);
  assert.equal(print.sandbox, 'allow-same-origin allow-modals',
    'the print frame is sandboxed without allow-scripts');
  assert.equal(print.printCalls, 1, 'print() from the parent reaches the sandboxed frame');
  assert.equal(print.pwnedImg, false, 'an img onerror handler never runs in the print frame');
  assert.equal(print.pwnedScript, false, 'a <script> block never runs in the print frame');
  assert.deepEqual(print.errors, [], 'no error callback from the spied print');
  assert.equal(print.removedAfterprint, true, 'the afterprint listener removes the sandboxed frame');
  assert.deepEqual(print.realErrors, [], 'a real headless print() neither throws nor errors');

  // ---- safePreview: the policy is in the head and the network stays shut --
  const preview = await page.evaluate(async (casesJson) => {
    window.__messages = [];
    window.addEventListener('message', (event) => window.__messages.push(event.data));
    for (const item of JSON.parse(casesJson)) {
      // The image case mirrors Library.tsx: previews keep scripts, never
      // same-origin. A CSP-blocked image in such a frame never reaches the
      // network stack, and the block raises an img-src violation.
      const probe = document.createElement('iframe');
      probe.sandbox = 'allow-scripts';
      probe.srcdoc = window.__safePreview(item.probe);
      document.body.append(probe);
      // A form submission from a sandboxed srcdoc frame is inert in Chromium
      // (it never navigates, with or without a policy), so the form case runs
      // without the sandbox: an enforced form-action 'none' raises a
      // form-action violation and issues no request, while a missing or
      // body-parked policy lets the submission reach the network.
      const form = document.createElement('iframe');
      form.srcdoc = window.__safePreview(item.form);
      document.body.append(form);
    }
    await new Promise((resolve) => setTimeout(resolve, 1200));
    return window.__messages;
  }, JSON.stringify(cases));
  const probeById = Object.fromEntries(preview.filter((m) => m.kind === 'probe').map((m) => [m.id, m]));
  const formById = Object.fromEntries(preview.filter((m) => m.kind === 'form').map((m) => [m.id, m]));
  for (const item of cases) {
    assert.equal(probeById[item.id]?.headMeta, true,
      `case ${item.id}: the CSP meta parses as head content`);
    assert.ok(probeById[item.id]?.violations.includes('img-src'),
      `case ${item.id}: the policy is enforced for the external image`);
    assert.equal(formById[item.id]?.headMeta, true,
      `case ${item.id}: the CSP meta parses as head content (form case)`);
    assert.ok(formById[item.id]?.violations.includes('form-action'),
      `case ${item.id}: the policy is enforced for the form submission`);
  }
  assert.deepEqual(external, [],
    'no external image fetch or form submission ever leaves a preview frame');
} finally {
  await browser.close();
}
console.log('Safe frames: the print frame runs no script while print() and afterprint still work, and safePreview puts the CSP in the head (no head, header element, real heads) so external images and form submissions are blocked passed.');
