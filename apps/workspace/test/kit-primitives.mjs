// Shared primitives in a real browser, without a workspace/database server.
// Run after reviewing kit-static.mjs: node test/kit-primitives.mjs.
import assert from 'node:assert/strict';
import { build } from 'esbuild';
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import puppeteer from 'puppeteer';
const here = path.dirname(fileURLToPath(import.meta.url));
const bundle = await build({ stdin: { resolveDir: path.join(here, '../src'), loader: 'tsx', contents: `
  import React, { useState } from 'react';
  import { createRoot } from 'react-dom/client';
  import { SplitButton, SplitPane, FormGrid, FormRow, PendingBar, Fields, DataTable,
    WindowStatusProvider, WindowStatusBar, useWindowStatus, Checkbox, IconButton, ContextMenu, Popover, ConfirmSheet, DialogCloseButton } from './kit';
  import { SchemaPicker } from './PerfShared';
  import { TablePicker } from './DumpTables';
  function Status() {
    useWindowStatus('server:A', { engineVersion: 'MySQL 8.4.0', connectionState: 'Connected', transaction: 'Autocommit', refreshedAt: 1000 });
    useWindowStatus('server:B', { engineVersion: 'MariaDB 11.4', connectionState: 'Disconnected' });
    return <WindowStatusBar scope="server:A" />;
  }
  function Demo() {
    const [runs, setRuns] = useState(0), [pending, setPending] = useState(2), [disabled, setDisabled] = useState(false);
    const [density, setDensity] = useState<'default' | 'compact'>('default');
    const [selection, setSelection] = useState('0');
    const [emptyMenu, setEmptyMenu] = useState(false);
    const [pickersDisabled, setPickersDisabled] = useState(false);
    const [menuPoint, setMenuPoint] = useState<{ x: number; y: number; tall: boolean } | null>(null);
    const [sheet, setSheet] = useState('');
    const [declines, setDeclines] = useState(0);
    const dismissSheet = () => { setDeclines(n => n + 1); setSheet(''); };
    const [flip, setFlip] = useState(false);
    (window as unknown as { closeSheet: () => void; setFlip: (on: boolean) => void }).closeSheet = () => setSheet('');
    (window as unknown as { setFlip: (on: boolean) => void }).setFlip = setFlip;
    return <WindowStatusProvider>
      {['form', 'empty', 'danger', 'review', 'busy', 'busy-solo', 'plain', 'toggle-cancel', 'toggle-tone', 'done'].map(kind =>
        <button key={kind} id={'sheet-' + kind} onClick={() => setSheet(kind)}>Open {kind}</button>)}
      <output id="sheet-declines">{declines}</output>
      {sheet && <ConfirmSheet eyebrow={sheet === 'plain' ? undefined : 'Review'} title={'A long title '.repeat(12) + 'n'.repeat(120)}
        band={<div id="sheet-band">Development</div>}
        confirmTone={sheet === 'danger' || (sheet === 'toggle-tone' && flip) ? 'danger' : 'primary'}
        cancelButton={sheet === 'review' ? true : sheet === 'toggle-cancel' ? flip : undefined}
        confirmLabel="Apply" busy={sheet === 'busy' || sheet === 'busy-solo' || sheet === 'done'}
        doneLabel={sheet === 'done' ? 'Done' : undefined}
        onLeave={sheet === 'busy-solo' ? undefined : () => setSheet('')} onCancel={dismissSheet} onConfirm={() => {}}>
        {sheet === 'form' && <><input disabled aria-label="Unavailable" /><input id="sheet-field" /></>}
      </ConfirmSheet>}

      <dialog id="recovery-heading-fixture" className="cluster-recovery-review">
        <div className="dialog-heading">
          <span className="eyebrow">Run over SSH on {'n'.repeat(120)}</span>
          <DialogCloseButton aria-disabled blockedReason="available when the rename finishes" />
        </div>
      </dialog>
      <section id="portal-fixture">
        <div id="portal-scroll" className="view-main" style={{ height: 260, overflow: 'auto',
          fontFamily: 'var(--font-sans)', '--text-sm': '17px', '--leading-sm': '25px',
          '--font-sans': 'Arial, sans-serif' } as React.CSSProperties}>
          <div style={{ height: 120 }} />
          <Popover label="Portaled options" panelClassName="portal-options" trigger="Options">
            <input id="portal-first" aria-label="First option" />
            <button id="portal-last">Last option</button>
          </Popover>
          <SchemaPicker id="fixture-schemas" value={[]} onChange={() => {}} disabled={pickersDisabled}
            catalog={{ schemas: [{ name: 'app', tables: 1, system: false }], user_tables: 1 }}
            loading={false} error="" onReload={() => {}} />
          <TablePicker id="fixture-tables" schema="app" value={[]} onChange={() => {}} disabled={pickersDisabled}
            tables={{ tables: [{ name: 'orders', type: 'table', engine: 'InnoDB', rows: 1, bytes: 16384 }],
              loading: false, error: '', truncated: false, reload() {}, more() {} }} />
          <div style={{ height: 320 }} />
        </div>
        <button id="portal-outside">Outside options</button>
        <button id="toggle-pickers" onClick={() => setPickersDisabled(disabled => !disabled)}>Toggle picker availability</button>
      </section>
      <SplitButton label="Run" onClick={() => setRuns(runs + 1)} popoverLabel="Run options" primary disabled={disabled}>
        <button onClick={() => setDisabled(true)}>Disable run</button>
      </SplitButton><output id="runs">{runs}</output>
      <FormGrid><FormRow label="Name" htmlFor="name" error="Required"><input id="name" /></FormRow></FormGrid>
      <Fields rows={[["connection_id", 55], ["innodb_buffer_pool_size", "128M"]]} />
      <div style={{ height: 360, width: '100%' }}><SplitPane direction="vertical" initialSize={160} minSize={80} maxSize={240}
        storageKey="test.vertical" first={<input aria-label="First pane" />} second="Results" collapsible /></div>
      <PendingBar count={pending} onReview={() => setRuns(runs + 10)} onDiscard={() => setPending(0)} />
      <button id="density" onClick={() => setDensity(density === 'default' ? 'compact' : 'default')}>Toggle density</button>
      <DataTable label="Numbers" density={density} rows={Array.from({ length: 500 }, (_, i) => ({ id: String(i), value: i }))}
        rowKey={r => r.id} selection={{ key: selection, select: setSelection }} columns={[
          { key: 'id', label: 'Identifier', render: r => r.id },
          { key: 'value', label: 'Count', num: true, render: r => r.value, sort: r => r.value }
        ]} /><Status />
      <div id="menu-fixture">
        <button id="empty-menu" data-requested={emptyMenu} onClick={() => setEmptyMenu(true)}>Empty menu</button>
        {emptyMenu && <ContextMenu x={10} y={10} label="Empty actions" actions={[{ divider: true }]}
          opener={document.getElementById('empty-menu')} onClose={() => setEmptyMenu(false)} />}
        <button id="short-menu" onClick={event => setMenuPoint({ x: window.innerWidth - 2, y: window.innerHeight - 2, tall: false })}>Short menu</button>
        <button id="tall-menu" onClick={event => setMenuPoint({ x: window.innerWidth - 2, y: window.innerHeight - 2, tall: true })}>Tall menu</button>
        {menuPoint && <ContextMenu x={menuPoint.x} y={menuPoint.y} label="Measured actions"
          opener={document.getElementById(menuPoint.tall ? 'tall-menu' : 'short-menu')} onClose={() => setMenuPoint(null)}
          actions={Array.from({ length: menuPoint.tall ? 30 : 1 }, (_, index) => ({ label: 'Action ' + index, onClick() {} }))} />}
        <DataTable label="Custom row actions" rows={[{ id: 'copyable', text: '' }, { id: 'selectable', text: 'SELECT 42' }]} rowKey={r => r.id}
          columns={[{ key: 'text', label: 'Text', render: r => r.text }]} selection={{ key: 'copyable', select() {} }}
          rowContextMenu={() => [{ label: 'Inspect row', onClick() {} }, { label: 'Unavailable action', disabled: true, hint: 'Read-only connection', onClick() {} }]} />
        <DataTable label="Input selection" rows={[{ id: 'input-row' }, { id: 'input-other' }]} rowKey={r => r.id}
          columns={[{ key: 'text', label: 'Text', render: r => r.id === 'input-row' ? <input aria-label="Selectable row input" defaultValue="COPY ME" /> : 'Other row' }]}
          rowContextMenu={() => [{ label: 'Inspect row', onClick() {} }]} />
      </div>
      <section id="gutter-fixture">
        {[false, true].map(actions => <DataTable key={String(actions)} label={'Gutter ' + actions}
          rows={[{id:'duration', value:'906.0 ms'}]} rowKey={r => r.id}
          rowAction={actions ? () => <button className="row-more" aria-label="Duration actions">…</button> : undefined}
          columns={[
            {key:'name',label:'Statement',flex:true,minWidth:160,render:()=> 'SELECT * FROM customer_orders'},
            {key:'duration',label:'Duration',num:true,sort:()=>906,render:r=>r.value}
          ]} />)}
      </section>
      <div id="busy-look">
        <Checkbox className="busy-check" checked={false} busy onChange={() => {}}>Busy switch</Checkbox>
        <Checkbox className="idle-check" checked={false} onChange={() => {}}>Idle switch</Checkbox>
        <IconButton icon="refresh" label="Busy refresh" className="is-busy" aria-disabled />
        <IconButton icon="refresh" label="Gated icon" aria-disabled />
        <button type="button" className="button is-busy" aria-disabled>Busy button</button>
        <button type="button" className="button" aria-disabled title="Denied">Gated button</button>
      </div>
    </WindowStatusProvider>;
  }
  createRoot(document.getElementById('root')).render(<Demo />);
` }, bundle: true, platform: 'browser', format: 'iife', write: false, jsx: 'automatic', loader: { '.css': 'empty' } });
const css = (await Promise.all(['kit.css', 'style.css', 'cluster.css'].map(file => readFile(path.join(here, '../src', file), 'utf8')))).join('\n') + '\n#gutter-fixture { max-width: 1000px; }';
if (process.argv.includes('--compile-only')) { console.log('kit-primitives browser fixture compiled; interactions not run'); process.exit(0); }
const browser = await puppeteer.launch({ headless: 'shell' });
try {
  const page = await browser.newPage();
  const errors = [];
  page.on('pageerror', e => errors.push(String(e)));
  await page.setViewport({ width: 1000, height: 900 });
  // Supply a real origin through interception, so localStorage is available.
  await page.setRequestInterception(true);
  page.on('request', request => request.respond({ status: 200, contentType: 'text/html', body: `<style>${css}</style><div id="root"></div>` }));
  await page.goto('http://kit.test/');
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  await page.waitForSelector('[aria-label="Run options"]');
  // Recovery headings use flex, while ConfirmSheet headings below use grid.
  // Both must retain the close control beside an unbroken server name.
  await page.setViewport({ width: 720, height: 900 });
  await page.$eval('#recovery-heading-fixture', dialog => dialog.showModal());
  const recovery = await page.$eval('#recovery-heading-fixture', dialog => {
    const close = dialog.querySelector('.dialog-close-button');
    const text = dialog.querySelector('.eyebrow');
    const bounds = dialog.getBoundingClientRect(), button = close.getBoundingClientRect();
    return { left: button.left, right: button.right, top: button.top, bottom: button.bottom,
      dialogLeft: bounds.left, dialogRight: bounds.right, dialogTop: bounds.top, dialogBottom: bounds.bottom,
      textRight: text.getBoundingClientRect().right, label: close.getAttribute('aria-label'), title: close.title,
      disabled: close.getAttribute('aria-disabled') };
  });
  assert.ok(recovery.left >= recovery.dialogLeft && recovery.right <= recovery.dialogRight,
    '120-character recovery node name keeps close inside the dialog at 720 px');
  assert.ok(recovery.top >= recovery.dialogTop && recovery.bottom <= recovery.dialogBottom);
  assert.ok(recovery.textRight <= recovery.left, 'recovery heading text wraps beside close');
  assert.equal(recovery.disabled, 'true');
  assert.equal(recovery.label, 'Close (available when the rename finishes)');
  assert.equal(recovery.title, recovery.label, 'blocked close explains availability to pointer and screen reader users');
  await page.$eval('#recovery-heading-fixture', dialog => dialog.close());
  await page.$eval('#recovery-heading-fixture', dialog => dialog.remove());
  // ConfirmSheet uses one dismissal path, with safe initial focus for each mode.
  const sheetClose = 'dialog.confirm-sheet .dialog-heading [aria-label="Close"]';
  const sheetCloseButton = 'dialog.confirm-sheet .dialog-heading .dialog-close-button';
  for (const width of [1440, 720]) {
    await page.setViewport({ width, height: 900 });
    await page.click('#sheet-form');
    await page.waitForFunction(() => document.activeElement?.id === 'sheet-field');
    assert.deepEqual(await page.$$eval('dialog .sheet-actions button', buttons => buttons.map(b => b.textContent)), ['Apply']);
    const layout = await page.$eval(sheetClose, close => {
      const heading = close.parentElement.getBoundingClientRect();
      const button = close.getBoundingClientRect();
      const title = close.parentElement.querySelector('h2').getBoundingClientRect();
      const band = document.querySelector('#sheet-band').getBoundingClientRect();
      return { width: button.width, height: button.height, top: button.top, headingTop: title.top,
        right: button.right, headingRight: heading.right, titleRight: title.right, left: button.left,
        bandBottom: band.bottom, titleHeight: title.height, title: close.title };
    });
    assert.ok(layout.width >= 28 && layout.height >= 28, 'close hit target');
    assert.equal(layout.top, layout.headingTop, 'close aligns with the top of the title');
    assert.equal(layout.right, layout.headingRight, 'close sits at the right edge');
    assert.ok(layout.titleRight <= layout.left && layout.titleHeight > 28, 'long title wraps beside close');
    assert.ok(layout.bandBottom <= layout.top, 'connection band stays above the heading');
    assert.match(layout.title, /Escape/);
    await page.click(sheetClose);
    await page.waitForFunction(() => !document.querySelector('dialog[open]'));
  }
  await page.click('#sheet-empty');
  await page.waitForFunction(() => document.activeElement?.getAttribute('aria-label') === 'Close');
  await page.keyboard.press('Escape');
  await page.waitForFunction(() => !document.querySelector('dialog[open]'));
  await page.click('#sheet-review');
  await page.waitForFunction(() => document.activeElement?.textContent === 'Cancel');
  assert.deepEqual(await page.$$eval('dialog .sheet-actions button', buttons => buttons.map(b => b.textContent)), ['Cancel', 'Apply'],
    'a primary server review explicitly retains Cancel');
  await page.click(sheetClose);
  await page.waitForFunction(() => !document.querySelector('dialog[open]'));
  const declinesBefore = Number(await page.$eval('#sheet-declines', e => e.textContent));
  for (const via of ['cancel', 'close', 'escape']) {
    await page.click('#sheet-danger');
    await page.waitForFunction(() => document.activeElement?.textContent === 'Cancel');
    assert.deepEqual(await page.$$eval('dialog .sheet-actions button', buttons => buttons.map(b => b.textContent)), ['Cancel', 'Apply']);
    if (via === 'escape') await page.keyboard.press('Escape');
    else await page.click(via === 'close' ? sheetClose : 'dialog .sheet-buttons button');
    await page.waitForFunction(() => !document.querySelector('dialog[open]'));
  }
  assert.equal(Number(await page.$eval('#sheet-declines', e => e.textContent)), declinesBefore + 3,
    'Cancel, close and Escape each run onCancel exactly once');
  await page.click('#sheet-busy');
  await page.waitForSelector(sheetCloseButton);
  assert.equal(await page.$eval(sheetCloseButton, e => e.getAttribute('aria-disabled')), 'true');
  assert.equal(await page.$eval(sheetCloseButton, e => e.getAttribute('aria-label')), 'Close (unavailable while the request is pending)');
  assert.equal(await page.$eval(sheetCloseButton, e => e.title), 'Close (unavailable while the request is pending)');
  await page.click(sheetCloseButton);
  await page.keyboard.press('Escape');
  assert.ok(await page.$('dialog[open]'), 'busy close and Escape send nothing');
  await page.waitForFunction(sel => document.querySelector(sel)?.getAttribute('aria-disabled') !== 'true', { timeout: 15000 }, sheetCloseButton);
  assert.equal(await page.$eval(sheetCloseButton, e => e.getAttribute('aria-label')), 'Close');
  assert.equal(await page.$eval(sheetCloseButton, e => e.title), 'Close (Escape)');
  await page.click(sheetCloseButton);
  await page.waitForFunction(() => !document.querySelector('dialog[open]'));
  assert.equal(Number(await page.$eval('#sheet-declines', e => e.textContent)), declinesBefore + 3, 'slow close calls onLeave without decline');
  // Cancel disappearing from an open sheet moves focus to close, never to the page.
  await page.evaluate(() => window.setFlip(true));
  await page.click('#sheet-toggle-cancel');
  await page.waitForFunction(() => document.activeElement?.textContent === 'Cancel');
  await page.evaluate(() => window.setFlip(false));
  await page.waitForFunction(() => document.activeElement?.getAttribute('aria-label') === 'Close' &&
    !!document.activeElement.closest('dialog'));
  await page.evaluate(() => window.closeSheet());
  await page.waitForFunction(() => !document.querySelector('dialog[open]'));
  // A form that turns into a destructive review never leaves focus on the confirm button.
  await page.evaluate(() => window.setFlip(false));
  await page.click('#sheet-toggle-tone');
  await page.waitForFunction(() => document.querySelector('dialog .sheet-actions') && document.activeElement?.closest('dialog'));
  assert.deepEqual(await page.$$eval('dialog .sheet-actions button', buttons => buttons.map(b => b.textContent)), ['Apply']);
  await page.focus('dialog .sheet-actions button');
  await page.evaluate(() => window.setFlip(true));
  await page.waitForFunction(() => document.activeElement?.textContent === 'Cancel');
  await page.evaluate(() => window.closeSheet());
  await page.waitForFunction(() => !document.querySelector('dialog[open]'));
  // Busy without onLeave: the sheet cannot be left, however long it waits.
  await page.click('#sheet-busy-solo');
  await page.waitForSelector(sheetCloseButton);
  await new Promise(resolve => setTimeout(resolve, 11000));
  assert.equal(await page.$eval(sheetCloseButton, e => e.getAttribute('aria-disabled')), 'true', 'busy without onLeave never enables close');
  assert.equal(await page.$eval(sheetCloseButton, e => e.getAttribute('aria-label')), 'Close (unavailable while the request is pending)');
  assert.equal(await page.$('dialog .sheet-leave-note'), null, 'no leave note without onLeave');
  await page.click(sheetCloseButton);
  await page.keyboard.press('Escape');
  assert.ok(await page.$('dialog[open]'), 'busy without onLeave: close and Escape stay inert');
  assert.equal(Number(await page.$eval('#sheet-declines', e => e.textContent)), declinesBefore + 3, 'inert close sends no decline');
  await page.evaluate(() => window.closeSheet());
  await page.waitForFunction(() => !document.querySelector('dialog[open]'));
  // No eyebrow, at the 720x520 minimum window: close shares the title row and the actions stay in view.
  await page.setViewport({ width: 720, height: 520 });
  await page.click('#sheet-plain');
  await page.waitForSelector(sheetClose);
  const plain = await page.$eval(sheetClose, close => {
    const heading = close.parentElement.getBoundingClientRect();
    const title = close.parentElement.querySelector('h2').getBoundingClientRect();
    const button = close.getBoundingClientRect();
    const confirm = [...document.querySelectorAll('dialog .sheet-actions button')].pop().getBoundingClientRect();
    return { top: button.top, titleTop: title.top, right: button.right, headingRight: heading.right, titleRight: title.right,
      left: button.left, eyebrow: !!document.querySelector('dialog .eyebrow'), confirmBottom: confirm.bottom, innerHeight: window.innerHeight };
  });
  assert.equal(plain.eyebrow, false);
  assert.equal(plain.top, plain.titleTop, 'without an eyebrow, close aligns with the top of the title');
  assert.equal(plain.right, plain.headingRight, 'without an eyebrow, close sits at the right edge');
  assert.ok(plain.titleRight <= plain.left, 'without an eyebrow, the title wraps beside close');
  assert.ok(plain.confirmBottom <= plain.innerHeight, 'the actions stay inside a 520 px window');
  await page.click(sheetClose);
  await page.waitForFunction(() => !document.querySelector('dialog[open]'));
  await page.setViewport({ width: 1000, height: 900 });
  // Answered: busy is ignored, so nothing looks pending and focus starts on the done button.
  await page.click('#sheet-done');
  await page.waitForFunction(() => document.activeElement?.textContent === 'Done');
  assert.equal(await page.$eval('dialog', e => e.getAttribute('aria-busy')), null, 'answered sheet is not aria-busy');
  assert.equal(await page.$eval('dialog .sheet-progress', e => e.textContent + (e.getAttribute('data-busy') || '')), '', 'answered sheet shows no progress');
  assert.equal(await page.$('dialog .sheet-leave-note'), null, 'answered sheet has no leave note');
  assert.equal(await page.$eval(sheetClose, e => e.getAttribute('aria-disabled')), null, 'answered close is enabled');
  await page.click(sheetClose);
  await page.waitForFunction(() => !document.querySelector('dialog[open]'));
  assert.equal(Number(await page.$eval('#sheet-declines', e => e.textContent)), declinesBefore + 5, 'answered close uses onCancel');
  await page.setViewport({ width: 1000, height: 900 });
  await page.click('.split-button > button');
  assert.equal(await page.$eval('#runs', e => e.textContent), '1');
  await page.focus('[aria-label="Run options"]');
  await page.keyboard.press('Enter');
  await page.waitForSelector('.popover');
  await page.keyboard.press('Escape');
  assert.equal(await page.$eval('[aria-label="Run options"]', e => e.getAttribute('aria-expanded')), 'false');
  assert.equal(await page.evaluate(() => document.activeElement?.getAttribute('aria-label')), 'Run options');
  await page.click('[aria-label="Run options"]');
  await page.locator('.popover button').click();
  await page.waitForFunction(() => !document.querySelector('.popover'));
  assert.equal(await page.$$eval('.split-button button', els => els.every(e => e.disabled)), true);
  // View content uses the same focus scope after its panel moves to body.
  // Local text tokens and font choices still belong to the opener's surface.
  const portalButton = '#portal-scroll button[aria-label="Portaled options"]';
  const portalPanel = '.popover[aria-label="Portaled options"]';
  await page.evaluate(() => { window.scrollTo(0, 0); document.getElementById('portal-scroll').scrollTop = 0; });
  await page.click(portalButton);
  await page.waitForSelector(portalPanel, { visible: true });
  await page.waitForFunction(() => document.activeElement?.id === 'portal-first');
  const portalLook = await page.$eval(portalPanel, panel => {
    const button = document.querySelector('#portal-scroll button[aria-label="Portaled options"]');
    const style = getComputedStyle(panel);
    return { body: panel.parentElement === document.body, linked: button.getAttribute('aria-controls') === panel.id,
      hook: panel.classList.contains('portal-options'), fontSize: style.fontSize, lineHeight: style.lineHeight,
      fontFamily: style.fontFamily, anchorFont: getComputedStyle(button).fontFamily };
  });
  assert.deepEqual({ body: portalLook.body, linked: portalLook.linked, hook: portalLook.hook },
    { body: true, linked: true, hook: true }, 'the opener identifies its portaled panel');
  assert.equal(portalLook.fontSize, '17px', 'local interface text size reaches the portal');
  assert.equal(portalLook.lineHeight, '25px', 'local interface line height reaches the portal');
  assert.equal(portalLook.fontFamily, portalLook.anchorFont, 'local interface font reaches the portal');
  await page.$eval('#portal-scroll', view => view.style.setProperty('--text-sm', '18px'));
  await page.waitForFunction(selector => getComputedStyle(document.querySelector(selector)).fontSize === '18px', {}, portalPanel);
  await page.$eval('#portal-scroll', view => view.style.setProperty('--text-sm', '17px'));
  await page.waitForFunction(selector => getComputedStyle(document.querySelector(selector)).fontSize === '17px', {}, portalPanel);
  const originalTheme = await page.evaluate(() => {
    const old = document.documentElement.getAttribute('data-theme');
    document.documentElement.dataset.theme = 'dark';
    return old;
  });
  await page.waitForFunction(selector => getComputedStyle(document.querySelector(selector)).color === getComputedStyle(document.body).color, {}, portalPanel);
  await page.evaluate(theme => {
    if (theme === null) document.documentElement.removeAttribute('data-theme');
    else document.documentElement.setAttribute('data-theme', theme);
  }, originalTheme);
  // Opacity and filters compose through view content rather than inheriting
  // as text styles. A portal keeps that appearance as a report turns stale.
  for (const [opacity, filter] of [['0.55', 'grayscale(1)'], ['0.6', 'grayscale(0.85)']]) {
    await page.$eval('#portal-scroll', (view, value, effect) => {
      view.style.opacity = value;
      view.style.filter = effect;
    }, opacity, filter);
    await page.waitForFunction((selector, value, effect) => {
      const style = getComputedStyle(document.querySelector(selector));
      return style.opacity === value && style.filter === effect;
    }, {}, portalPanel, opacity, filter);
  }
  await page.$eval('#portal-scroll', view => { view.style.removeProperty('opacity'); view.style.removeProperty('filter'); });
  await page.waitForFunction(selector => {
    const style = getComputedStyle(document.querySelector(selector));
    return style.opacity === '1' && style.filter === 'none';
  }, {}, portalPanel);
  await page.keyboard.press('Tab');
  assert.equal(await page.evaluate(() => document.activeElement?.id), 'portal-last');
  await page.keyboard.press('Tab');
  assert.equal(await page.evaluate(() => document.activeElement?.id), 'portal-first', 'Tab wraps after the last panel control');
  await page.keyboard.down('Shift'); await page.keyboard.press('Tab'); await page.keyboard.up('Shift');
  assert.equal(await page.evaluate(() => document.activeElement?.id), 'portal-last', 'Shift+Tab wraps before the first control');
  await page.$eval(portalPanel, panel => Promise.allSettled(panel.getAnimations().map(animation => animation.finished)));
  const panelTop = () => page.$eval(portalPanel, panel => panel.getBoundingClientRect().top);
  const beforeViewScroll = await panelTop();
  await page.$eval('#portal-scroll', view => view.scrollTop += 32);
  await page.waitForFunction((selector, before) => Math.abs(document.querySelector(selector).getBoundingClientRect().top - before + 32) < 1,
    {}, portalPanel, beforeViewScroll);
  const beforePageScroll = await panelTop();
  await page.evaluate(() => window.scrollBy(0, 24));
  await page.waitForFunction((selector, before) => Math.abs(document.querySelector(selector).getBoundingClientRect().top - before + 24) < 1,
    {}, portalPanel, beforePageScroll);
  await page.setViewport({ width: 720, height: 600 });
  await page.waitForFunction(selector => {
    const rect = document.querySelector(selector).getBoundingClientRect();
    return rect.left >= 8 && rect.right <= innerWidth - 8 && rect.top >= 8 && rect.bottom <= innerHeight - 8;
  }, {}, portalPanel);
  await page.keyboard.press('Escape');
  await page.waitForFunction(selector => !document.querySelector(selector), {}, portalPanel);
  assert.equal(await page.$eval(portalButton, button => button === document.activeElement), true, 'Escape returns focus to the portaled opener');
  await page.click(portalButton);
  await page.waitForSelector(portalPanel, { visible: true });
  await page.click('#portal-outside');
  await page.waitForFunction(selector => !document.querySelector(selector), {}, portalPanel);
  assert.equal(await page.evaluate(() => document.activeElement?.id), 'portal-outside', 'outside dismissal keeps the clicked control focused');
  for (const picker of ['#fixture-schemas', '#fixture-tables']) {
    await page.click(picker);
    await page.waitForSelector('.popover', { visible: true });
    // A programmatic click changes availability without the outside-mousedown
    // dismissal, so this specifically exercises each picker's disabled prop.
    await page.$eval('#toggle-pickers', button => button.click());
    await page.waitForFunction(() => !document.querySelector('.popover'));
    assert.equal(await page.$eval(picker, summary => summary.closest('button').disabled), true,
      'disabling the picker closes its portaled panel');
    await page.$eval('#toggle-pickers', button => button.click());
  }
  await page.click(portalButton);
  await page.waitForSelector(portalPanel, { visible: true });
  await page.$eval('#portal-scroll', view => view.hidden = true);
  await page.waitForFunction(selector => !document.querySelector(selector), {}, portalPanel);
  await page.$eval('#portal-scroll', view => view.hidden = false);
  assert.equal(await page.$eval(portalButton, button => button.getAttribute('aria-expanded')), 'false',
    'hiding a view closes its portaled panel');
  // The permanent Columns gutter is disjoint from the scroll viewport at
  // every scroll offset. At the right end, both the last header and its
  // right-aligned unit fit before the menu. Exercise row actions too.
  for (const theme of ['light', 'dark']) for (const width of [1440, 720]) {
    await page.emulateMediaFeatures([{name:'prefers-color-scheme',value:theme}]);
    await page.setViewport({width,height:width===1440?900:600});
    for (const actions of [false,true]) {
      const region = '[aria-label="Gutter ' + actions + '"]';
      const selector = region + ' th[data-col="name"] [role="separator"]';
      for (const wide of [false,true]) {
        await page.focus(selector);
        await page.keyboard.press(wide ? 'End' : 'Home');
        await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
        const measurements = await page.$eval(region, wrap => {
          const frame=wrap.closest('.data-table-frame'), menu=frame.querySelector('.table-columns-cell');
          const last=wrap.querySelector('th[data-col="duration"]'), value=wrap.querySelector('td[data-col="duration"]');
          const end=wrap.scrollWidth-wrap.clientWidth, samples=[];
          for (const offset of [0,end/2,end]) {
            wrap.scrollLeft=offset;
            samples.push({viewportRight:wrap.getBoundingClientRect().right,menuLeft:menu.getBoundingClientRect().left});
          }
          const range=document.createRange();range.selectNodeContents(value);
          return {end,samples,lastRight:last.getBoundingClientRect().right,menuLeft:menu.getBoundingClientRect().left,
            valueRight:range.getBoundingClientRect().right,cellRight:value.getBoundingClientRect().right,
            clipped:value.scrollWidth>value.clientWidth};
        });
        assert.equal(measurements.end>0,wide,JSON.stringify({width,actions,wide,measurements}));
        for (const sample of measurements.samples) assert.ok(sample.viewportRight<=sample.menuLeft+1,JSON.stringify(sample));
        assert.ok(measurements.lastRight<=measurements.menuLeft+1,JSON.stringify(measurements));
        assert.ok(measurements.valueRight<=measurements.cellRight+1,JSON.stringify(measurements));
        assert.equal(measurements.clipped,false,'the duration keeps its ms unit');
      }
    }
  }
  await page.setViewport({width:1000,height:900});
  const handle = '.split-pane-handle';
  await page.focus(handle);
  await page.keyboard.press('ArrowDown');
  assert.equal(await page.$eval(handle, e => e.getAttribute('aria-valuenow')), '168');
  await page.keyboard.press('End');
  assert.equal(await page.$eval(handle, e => e.getAttribute('aria-valuenow')), '240');
  await page.keyboard.press('Enter');
  assert.equal(await page.$eval('.split-pane-first', e => e.hidden), true);
  await page.click('[aria-label="Expand first pane"]');
  assert.equal(await page.$eval('.split-pane-first', e => e.hidden), false);
  assert.equal(await page.evaluate(() => JSON.parse(localStorage.getItem('myflames.split.test.vertical')).size), 240);
  const handleBox = await page.$eval(handle, e => { const r = e.getBoundingClientRect(); return { x: r.x + 50, y: r.y + 4 }; });
  await page.mouse.move(handleBox.x, handleBox.y);
  await page.mouse.down();
  await page.mouse.move(handleBox.x, handleBox.y - 32);
  await page.mouse.up();
  assert.equal(await page.$eval(handle, e => e.getAttribute('aria-valuenow')), '208');
  assert.equal(await page.$eval('#name', e => e.getAttribute('aria-describedby')), 'name-error');
  assert.equal(await page.$$eval('.inspector-fields .is-long-label', els => els.length), 1);
  await page.locator('.pending-bar button ::-p-text(Review changes)').click();
  assert.equal(await page.$eval('#runs', e => e.textContent), '11');
  await page.locator('.pending-bar button ::-p-text(Discard)').click();
  assert.equal(await page.$('.pending-bar'), null);
  await page.click('#density');
  await page.focus('.data-table tbody tr[data-row-key="0"]');
  await page.keyboard.press('End');
  await page.waitForSelector('.data-table tbody tr[data-row-key="499"]');
  assert.equal(await page.$eval('.data-table-frame', e => e.dataset.density), 'compact');
  assert.equal(await page.evaluate(() => document.activeElement?.dataset.rowKey), '499');
  // The trailing sortable header remains operable next to the Columns menu.
  await page.click('.data-table th[data-col="value"] .sort-button');
  assert.equal(await page.$eval('.data-table th[data-col="value"]', e => e.getAttribute('aria-sort')), 'descending');
  await page.click('.table-columns-button');
  await page.waitForSelector('[role="dialog"][aria-label="Columns of Numbers"]');
  await page.keyboard.press('Escape');
  assert.equal(await page.$('[role="dialog"][aria-label="Columns of Numbers"]'), null);
  // The busy look (dimmed, still focusable) belongs to controls that say they
  // are busy (is-busy); a privilege-gated aria-disabled button or icon button
  // keeps its own look.
  const look = await page.evaluate(() => {
    const of = (selector) => { const s = getComputedStyle(document.querySelector(selector)); return [s.opacity, s.cursor]; };
    return {
      busyCheck: of('#busy-look .busy-check input'), busyCheckLabel: getComputedStyle(document.querySelector('#busy-look .busy-check')).cursor,
      busyCheckDisabled: document.querySelector('#busy-look .busy-check input').disabled,
      idleCheck: of('#busy-look .idle-check input'),
      busyIcon: of('#busy-look [aria-label="Busy refresh"]'), gatedIcon: of('#busy-look [aria-label="Gated icon"]'),
      busyButton: of('#busy-look .button.is-busy'), gatedButton: of('#busy-look .button[title="Denied"]'),
    };
  });
  assert.deepEqual(look.busyCheck, ['0.5', 'default'], 'a busy Checkbox is dimmed');
  assert.equal(look.busyCheckLabel, 'default');
  assert.equal(look.busyCheckDisabled, false, 'a busy Checkbox stays focusable');
  assert.equal(look.idleCheck[0], '1');
  assert.deepEqual(look.busyIcon, ['0.5', 'default'], 'a busy icon button is dimmed');
  assert.deepEqual(look.busyButton, ['0.5', 'default'], 'a busy button is dimmed');
  assert.deepEqual(look.gatedIcon, ['1', 'pointer'], 'an aria-disabled icon button without is-busy keeps its look');
  assert.deepEqual(look.gatedButton, ['1', 'pointer'], 'a privilege-gated button keeps its look');
  // The same menu owns placement and keyboard focus for row and cell actions.
  // Copy is available after custom actions, including a cell whose text is empty.
  await page.focus('#empty-menu');
  await page.keyboard.press('Enter');
  await page.waitForFunction(() => document.querySelector('#empty-menu')?.getAttribute('data-requested') === 'true');
  assert.equal(await page.$('[aria-label="Empty actions"]'), null, 'the actual empty ContextMenu draws no surface');
  assert.equal(await page.evaluate(() => document.activeElement?.id), 'empty-menu', 'empty menus do not capture focus');
  await page.keyboard.press('Escape');
  assert.equal(await page.evaluate(() => document.activeElement?.id), 'empty-menu', 'Escape cannot move focus into an empty menu');
  const customRow = '#menu-fixture [data-row-key="copyable"]';
  await page.focus(customRow);
  await page.keyboard.down('Shift');
  await page.keyboard.press('F10');
  await page.keyboard.up('Shift');
  await page.waitForSelector('[role="menu"][aria-label="Row actions"]');
  assert.deepEqual(await page.$$eval('[aria-label="Row actions"] [role="menuitem"]', els => els.map(e => e.textContent)),
    ['Inspect row', 'Unavailable actionRead-only connection', 'Copy cell']);
  await page.keyboard.press('ArrowDown');
  assert.equal(await page.evaluate(() => document.activeElement?.getAttribute('aria-disabled')), 'true');
  await page.keyboard.press('Escape');
  await page.waitForFunction(() => !document.querySelector('[aria-label="Row actions"]'));
  assert.equal(await page.evaluate(() => document.activeElement?.dataset.rowKey), 'copyable');
  await page.$eval(customRow, el => el.dispatchEvent(new KeyboardEvent('keydown', { key: 'ContextMenu', bubbles: true })));
  await page.waitForSelector('[role="menu"][aria-label="Row actions"]');
  await page.keyboard.press('Escape');
  await page.waitForFunction(() => !document.querySelector('[aria-label="Row actions"]'));
  assert.equal(await page.evaluate(() => document.activeElement?.dataset.rowKey), 'copyable');
  // Right-clicking a row that intersects a text selection leaves the native menu alone;
  // another row and keyboard Shift+F10 still open the row menu.
  const selectableRow = '#menu-fixture [data-row-key="selectable"]';
  const selectionContextPrevented = await page.$eval(`${selectableRow} td[data-col="text"]`, cell => {
    const range = document.createRange();
    range.selectNodeContents(cell);
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
    const event = new MouseEvent('contextmenu', { bubbles: true, cancelable: true, button: 2, clientX: 20, clientY: 20 });
    cell.dispatchEvent(event);
    return event.defaultPrevented;
  });
  assert.equal(selectionContextPrevented, false, 'selected text inside a DataTable row keeps the native context menu');
  assert.equal(await page.$('[role="menu"][aria-label="Row actions"]'), null, 'no app row menu opens over selected text');
  const inputRowPrevented = await page.$eval('[data-row-key="input-row"] input', input => {
    input.focus();
    input.setSelectionRange(0, 4);
    const event = new MouseEvent('contextmenu', { bubbles: true, cancelable: true, button: 2, clientX: 20, clientY: 20 });
    input.dispatchEvent(event);
    return event.defaultPrevented;
  });
  assert.equal(inputRowPrevented, false, 'selected input text inside a row keeps the native context menu');
  assert.equal(await page.$('[role="menu"][aria-label="Row actions"]'), null, 'no app row menu opens over selected input text');
  const otherInputRowPrevented = await page.$eval('[data-row-key="input-other"]', row => {
    const event = new MouseEvent('contextmenu', { bubbles: true, cancelable: true, button: 2, clientX: 20, clientY: 20 });
    row.dispatchEvent(event);
    return event.defaultPrevented;
  });
  assert.equal(otherInputRowPrevented, true, 'right-clicking another row opens its app menu');
  await page.waitForSelector('[role="menu"][aria-label="Row actions"]');
  await page.keyboard.press('Escape');
  const otherRowPrevented = await page.$eval(`${customRow} td[data-col="text"]`, cell => {
    const event = new MouseEvent('contextmenu', { bubbles: true, cancelable: true, button: 2, clientX: 20, clientY: 20 });
    cell.dispatchEvent(event);
    return event.defaultPrevented;
  });
  assert.equal(otherRowPrevented, true, 'right-clicking a different row still opens the row menu');
  await page.waitForSelector('[role="menu"][aria-label="Row actions"]');
  await page.keyboard.press('Escape');
  await page.waitForFunction(() => !document.querySelector('[aria-label="Row actions"]'));
  await page.$eval(`${selectableRow} td[data-col="text"]`, cell => {
    const range = document.createRange();
    range.selectNodeContents(cell);
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
    cell.closest('tr').focus();
  });
  await page.keyboard.down('Shift');
  await page.keyboard.press('F10');
  await page.keyboard.up('Shift');
  await page.waitForSelector('[role="menu"][aria-label="Row actions"]');
  await page.keyboard.press('Escape');
  await page.waitForFunction(() => !document.querySelector('[aria-label="Row actions"]'));
  await page.evaluate(() => window.getSelection()?.removeAllRanges());
  for (const viewport of [{ width: 1000, height: 900 }, { width: 390, height: 320 }]) {
    await page.setViewport(viewport);
    for (const id of ['short-menu', 'tall-menu']) {
      await page.click('#' + id);
      await page.waitForSelector('[aria-label="Measured actions"]');
      const box = await page.$eval('[aria-label="Measured actions"]', el => {
        const rect = el.getBoundingClientRect();
        return { top: rect.top, left: rect.left, bottom: rect.bottom, right: rect.right,
          height: rect.height, scroll: el.scrollHeight > el.clientHeight };
      });
      assert.ok(box.left >= 8 && box.top >= 8 && box.right <= viewport.width - 8 && box.bottom <= viewport.height - 8,
        `${id} stays inside ${viewport.width} x ${viewport.height}: ${JSON.stringify(box)}`);
      if (id === 'short-menu') assert.ok(box.height < 80 && box.top > viewport.height - 100, 'short menus stay near the pointer');
      if (id === 'tall-menu' && viewport.height === 320) assert.equal(box.scroll, true, 'tall menus scroll inside the viewport');
      await page.keyboard.press('Escape');
      await page.waitForFunction(() => !document.querySelector('[aria-label="Measured actions"]'));
      assert.equal(await page.evaluate(() => document.activeElement?.id), id);
    }
  }
  const status = await page.$eval('.window-statusbar', e => e.textContent);
  assert.match(status, /MySQL 8.4.0ConnectedAutocommit/);
  assert.doesNotMatch(status, /MariaDB|Disconnected/);
  await page.setViewport({ width: 390, height: 844 });
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
  assert.deepEqual(errors, []);
  console.log('Kit primitive browser checks passed.');
} finally { await browser.close(); }
