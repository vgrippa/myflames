import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';

/** Race `promise` against `deadline`, disposing any late handle on timeout. */
export function withinDeadline(promise, deadline, label) {
  let settled = false;
  let timedOut = false;
  let timer;
  promise.then(
    (value) => {
      if (timedOut && value && typeof value.dispose === 'function') {
        Promise.resolve(value.dispose()).catch(() => {});
      }
    },
    () => {},
  );
  const remaining = deadline - Date.now();
  if (remaining <= 0) {
    timedOut = true;
    return Promise.reject(Object.assign(new Error(`Timed out waiting for ${label}`), { name: 'TimeoutError' }));
  }
  const timeoutPromise = new Promise((_, reject) => {
    const check = () => {
      if (settled) return;
      const left = deadline - Date.now();
      if (left <= 0) {
        timedOut = true;
        settled = true;
        reject(Object.assign(new Error(`Timed out waiting for ${label}`), { name: 'TimeoutError' }));
        return;
      }
      timer = setTimeout(check, left);
    };
    timer = setTimeout(check, remaining);
  });
  return Promise.race([promise, timeoutPromise]).finally(() => {
    settled = true;
    clearTimeout(timer);
  });
}

/** Sleep up to `ms` without exceeding `deadline`. */
export function sleepWithin(deadline, ms = 50) {
  const delayMs = Math.min(ms, deadline - Date.now());
  if (delayMs <= 0) return Promise.resolve();
  return new Promise((resolve) => setTimeout(resolve, delayMs));
}

/** Return the iframe's current frame only after its real document is ready. */
export async function readyFrame(page, iframeSelector, documentSelector, timeout = 15000) {
  const deadline = Date.now() + timeout;
  let lastError;
  while (true) {
    const remaining = deadline - Date.now();
    if (remaining <= 0) break;
    let element;
    let documentElement;
    try {
      element = await withinDeadline(
        page.waitForSelector(iframeSelector, { timeout: Math.max(1, Math.min(1000, remaining)) }),
        deadline,
        `iframe ${iframeSelector}`,
      );
      const frameRemaining = deadline - Date.now();
      if (frameRemaining <= 0) break;
      const frame = await withinDeadline(element.contentFrame(), deadline, `content frame for ${iframeSelector}`);
      if (!frame) {
        lastError = new Error('iframe has no content frame yet');
        await sleepWithin(deadline);
        continue;
      }
      const documentRemaining = deadline - Date.now();
      if (documentRemaining <= 0) break;
      documentElement = await withinDeadline(
        frame.waitForSelector(documentSelector, { timeout: Math.max(1, Math.min(1000, documentRemaining)) }),
        deadline,
        `document selector ${documentSelector}`,
      );
      return frame;
    } catch (error) {
      lastError = error;
      let retryable = error?.name === 'TimeoutError';
      let cause = error;
      for (let level = 0; cause && level < 3; level += 1) {
        const message = String(cause?.message || cause);
        if (/execution context was destroyed|cannot find context with specified id|detached|does not belong to the document|no node with given id found/i.test(message)) {
          retryable = true;
          break;
        }
        cause = cause.cause;
      }
      if (!retryable) throw error;
      await sleepWithin(deadline);
    } finally {
      documentElement?.dispose()?.catch(() => {});
      element?.dispose()?.catch(() => {});
    }
  }
  throw new Error(`Timed out waiting for iframe ${iframeSelector} document selector ${documentSelector}`, { cause: lastError });
}

// Interact with the visible connection popover, never a hidden place's picker.
export async function openConnectionPicker(page) {
  const trigger = '.window-toolbar .connection-pill';
  if (await page.$eval(trigger, (e) => e.getAttribute('aria-expanded') !== 'true'))
    await page.click(trigger);
  await page.waitForSelector('.window-toolbar .picker-panel', { visible: true });
}
export async function chooseConnection(page, id) {
  await openConnectionPicker(page);
  await page.locator(`.window-toolbar .picker-choice[data-profile-id="${id}"]`).click();
  await page.keyboard.press('Escape');
  await page.waitForFunction(() => !document.querySelector('.window-toolbar .picker-panel'));
}
export async function connectionOption(page, name) {
  await openConnectionPicker(page);
  return page.$$eval('.window-toolbar .picker-choice[data-profile-id]',
    (options, text) => options.find(e => e.querySelector('.picker-choice-name')?.textContent === text)?.dataset.profileId, name);
}
// Account and privileges: the picker's footer button.
export async function openAccountSheet(page) {
  await openConnectionPicker(page);
  await page.click('.window-toolbar .picker-account-button');
  await page.waitForSelector('dialog.account-sheet[open]', { visible: true });
}
export async function closeAccountSheet(page) {
  await page.keyboard.press('Escape');
  await page.waitForFunction(() => !document.querySelector('dialog.account-sheet'));
}

// The Server and Workload list of views: docked beside the view, or floating
// (the default), opened from the view's title button.
const shown = (page, selector) =>
  page.$eval(selector, (e) => !e.closest('[hidden]') && e.offsetParent !== null).catch(() => false);
/** Open the floating list of views from the title of the view on screen. */
export async function openViewList(page) {
  if (await page.$('.view-switcher-popover')) return;
  await page.waitForFunction(() => [...document.querySelectorAll('.server-place:not(.is-tuning-place) .server-view .view-switcher')]
    .some((e) => !e.closest('[hidden]') && e.offsetParent !== null));
  for (const button of await page.$$('.server-place .server-view .view-switcher')) {
    if (await button.evaluate((e) => !e.closest('[hidden]') && e.offsetParent !== null)) { await button.click(); break; }
  }
  await page.waitForSelector('.view-switcher-popover .source-list [aria-current=page]');
}
/** Choose a view of the place on screen from its list of views (docked or floating). */
export async function chooseView(page, kind) {
  await page.waitForFunction(() => [...document.querySelectorAll('.server-place:not(.is-tuning-place) :is(.source-list, .view-switcher)')]
    .some((e) => !e.closest('[hidden]') && e.offsetParent !== null));
  if (!(await shown(page, `#server-nav-${kind}`))) await openViewList(page);
  await page.locator(`#server-nav-${kind}`).click();
  await page.waitForSelector(`.server-view[data-view="${kind}"]`, { visible: true });
}
/**
 * Wait until the open Kill sheet shows the reviewed statement for the mode
 * chosen now. Until /api/live/kill/prepare answers (and again after a switch
 * between Kill query and Kill connection), the confirm button is only
 * aria-disabled with the reason "Preparing the action for review.": a click
 * opens that reason and sends nothing, and neither page.click nor a locator
 * click (which checks the disabled attribute only) waits for it. Call this
 * right before confirming a Kill, or before asserting the confirm's reason.
 */
export async function killReviewed(page, dialog = 'dialog.kill-dialog[open]') {
  await page.waitForFunction((scope) => {
    const sheet = document.querySelector(scope);
    const label = [...(sheet?.querySelectorAll('.lock-sql-label') || [])].find((e) => e.textContent === 'Statement to send');
    const statement = label?.parentElement?.querySelector('code')?.textContent || '';
    const mode = sheet?.querySelector('input[name="kill-mode"]:checked')?.value || 'connection';
    return new RegExp(`\\bKILL ${mode === 'query' ? 'QUERY' : 'CONNECTION'} \\d+\\b`).test(statement);
  }, {}, dialog);
}

/** The Server or Workload view on screen ("" when none is). */
export const currentView = (page) => page.evaluate(() =>
  [...document.querySelectorAll('.server-place .server-view')].find((v) => v.offsetParent !== null)?.dataset.view || '');

/** Open the wider refresh scope from the visible view's split button. */
export async function openRefreshMenu(page) {
  if (await page.$('.view-refresh-menu [data-action="refresh-all"]')) return;
  await page.waitForFunction(() => [...document.querySelectorAll('.server-place .view-refresh button[aria-label="Refresh options"]')]
    .some((e) => !e.closest('[hidden]') && e.offsetParent !== null));
  for (const button of await page.$$('.server-place .view-refresh button[aria-label="Refresh options"]')) {
    if (await button.evaluate((e) => !e.closest('[hidden]') && e.offsetParent !== null)) {
      await button.click();
      break;
    }
  }
  await page.waitForSelector('.view-refresh-menu [data-action="refresh-all"]', { visible: true });
}

/**
 * For widths 1440 and 720 and themes light and dark, sets the viewport and
 * theme, asserts no horizontal page scroll and (when `frame` is given) that the
 * element does not overflow sideways, and writes `<name>-<width>-<theme>.png`.
 */
export async function layoutMatrix(page, shotsDir, name, { frame } = {}) {
  const height = page.viewport()?.height || 900;
  const written = [];
  const settleFrame = () => page.evaluate(async () => {
    // Finish finite motion without blocking on continuous topology animations.
    let timer;
    try {
      await Promise.race([
        Promise.all(document.getAnimations()
          .filter((animation) => {
            const timing = animation.effect?.getComputedTiming?.();
            return timing && timing.iterations !== Infinity;
          })
          .map((animation) => animation.finished.catch(() => {}))),
        new Promise((resolve) => { timer = setTimeout(resolve, 2000); }),
      ]);
    } finally {
      clearTimeout(timer);
    }
    await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  });
  for (const width of [1440, 720]) {
    await page.setViewport({ width, height });
    for (const theme of ['light', 'dark']) {
      await page.evaluate((t) => {
        document.documentElement.dataset.theme = t;
        try {
          localStorage.setItem('myflames.theme', t);
        } catch {}
      }, theme);
      await settleFrame();
      const metrics = await page.evaluate((selector) => {
        const doc = document.documentElement;
        const pageScrollWidth = doc.scrollWidth;
        const pageClientWidth = doc.clientWidth;
        if (!selector) {
          return { pageScrollWidth, pageClientWidth, frame: null };
        }
        const el = document.querySelector(selector);
        if (!el) {
          return { pageScrollWidth, pageClientWidth, frame: { missing: true } };
        }
        const rect = el.getBoundingClientRect();
        return {
          pageScrollWidth,
          pageClientWidth,
          frame: {
            missing: false,
            scrollWidth: el.scrollWidth,
            clientWidth: el.clientWidth,
            left: Math.round(rect.left),
            right: Math.round(rect.right),
          },
        };
      }, frame || null);
      assert.ok(
        metrics.pageScrollWidth <= metrics.pageClientWidth,
        `${name} at ${width}px (${theme}) has horizontal page scroll: ${metrics.pageScrollWidth} > ${metrics.pageClientWidth}`,
      );
      if (frame) {
        assert.ok(
          metrics.frame && !metrics.frame.missing,
          `${name} at ${width}px (${theme}): frame ${frame} not found`,
        );
        assert.ok(
          metrics.frame.scrollWidth <= metrics.frame.clientWidth + 1 &&
            metrics.frame.left >= -1 &&
            metrics.frame.right <= metrics.pageClientWidth + 1,
          `${name} at ${width}px (${theme}): frame ${frame} overflows sideways (${JSON.stringify(metrics.frame)}, clientWidth=${metrics.pageClientWidth})`,
        );
      }
      const file = path.join(shotsDir, `${name}-${width}-${theme}.png`);
      await settleFrame();
      await page.screenshot({ path: file });
      written.push(file);
    }
  }
  return written;
}

/** The text of a file the browser downloads. Chrome creates the file before it
 * writes the text, so a file that exists can still be empty or cut short. */
export async function downloadedText(file, timeout = 10000) {
  const deadline = Date.now() + timeout;
  let previous = "";
  while (Date.now() < deadline) {
    const text = await fs.readFile(file, "utf8").catch(() => "");
    if (text && text === previous) return text;
    previous = text;
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  throw new Error(`${path.basename(file)} was not downloaded in ${timeout} ms.`);
}
