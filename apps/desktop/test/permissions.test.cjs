'use strict';
// Permission contract: the desktop session refuses every permission request
// except the Fullscreen API for the workspace's own origin (Learn's Full
// screen). The rule is read from main.cjs and run as written, so a change to
// it fails here.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { sameOrigin, externalLink } = require('../backend.cjs');
const { allowFullscreen } = require('../web-contents-guard.cjs');

const main = fs.readFileSync(path.join(__dirname, '..', 'main.cjs'), 'utf8');

test('main.cjs grants only fullscreen, only to the workspace main frame and never to /preview/ URLs or opaque origins', () => {
  const origin = 'http://127.0.0.1:41234';
  const mainFrame = { isMainFrame: true };
  assert.equal(allowFullscreen('fullscreen', `${origin}/`, { isMainFrame: true, requestingUrl: `${origin}/` }, origin, sameOrigin, origin), true);
  assert.equal(allowFullscreen('fullscreen', origin, mainFrame, origin, sameOrigin, origin), true);
  // Requesting contents' main frame origin must equal the workspace origin.
  for (const frameOrigin of ['null', '', null, undefined, 'http://127.0.0.1:9', 'https://example.com', `${origin}/`]) {
    assert.equal(allowFullscreen('fullscreen', `${origin}/`, { isMainFrame: true, requestingUrl: `${origin}/` }, origin, sameOrigin, frameOrigin), false, `frameOrigin ${String(frameOrigin)}`);
    assert.equal(allowFullscreen('fullscreen', origin, mainFrame, origin, sameOrigin, frameOrigin), false, `check frameOrigin ${String(frameOrigin)}`);
  }
  // Subframes (including the workspace origin itself) are refused.
  assert.equal(allowFullscreen('fullscreen', `${origin}/`, { isMainFrame: false, requestingUrl: `${origin}/` }, origin, sameOrigin, origin), false);
  assert.equal(allowFullscreen('fullscreen', origin, { isMainFrame: false }, origin, sameOrigin, origin), false);
  assert.equal(allowFullscreen('fullscreen', `${origin}/`, null, origin, sameOrigin, origin), false);
  assert.equal(allowFullscreen('fullscreen', `${origin}/`, {}, origin, sameOrigin, origin), false);
  // Preview URLs (including leading-slash aliases, as main frame or subframe,
  // via url or details.requestingUrl) and opaque origins are refused.
  for (const previewUrl of [
    `${origin}/preview/abc123`,
    `${origin}/preview/`,
    `${origin}/preview`,
    `${origin}//preview/x`,
    `${origin}///preview/x`,
    `${origin}//preview/`,
    `${origin}//preview`,
    `${origin}/a/../preview/x`,
  ]) {
    assert.equal(allowFullscreen('fullscreen', previewUrl, { isMainFrame: true, requestingUrl: previewUrl }, origin, sameOrigin, origin), false, previewUrl);
    assert.equal(allowFullscreen('fullscreen', origin, { isMainFrame: true, requestingUrl: previewUrl }, origin, sameOrigin, origin), false, `check ${previewUrl}`);
    assert.equal(allowFullscreen('fullscreen', previewUrl, { isMainFrame: false, requestingUrl: previewUrl }, origin, sameOrigin, origin), false, `subframe ${previewUrl}`);
  }
  assert.equal(allowFullscreen('fullscreen', 'null', { isMainFrame: true, requestingUrl: `${origin}/` }, origin, sameOrigin, origin), false, 'opaque url');
  for (const url of ['http://127.0.0.1:9/', 'https://example.com/', '', 'not a url', 'http://user:pw@127.0.0.1:41234/'])
    assert.equal(allowFullscreen('fullscreen', url, mainFrame, origin, sameOrigin, origin), false, url);
  for (const permission of ['media', 'automatic-fullscreen', 'display-capture', 'geolocation', 'notifications', 'clipboard-read', 'openExternal', 'pointerLock'])
    assert.equal(allowFullscreen(permission, `${origin}/`, { isMainFrame: true, requestingUrl: `${origin}/` }, origin, sameOrigin, origin), false, permission);
  // Both handlers pass contents and details through fullscreenOnly; run the
  // expression from main.cjs directly to verify how it reads mainFrame.origin.
  const match = /const fullscreenOnly = (\([\s\S]*?\n  \));/.exec(main);
  assert.ok(match, 'fullscreenOnly is defined in main.cjs');
  const fullscreenOnly = new Function('allowFullscreen', 'origin', 'sameOrigin', `return (${match[1]});`)(allowFullscreen, origin, sameOrigin);
  assert.equal(fullscreenOnly({ mainFrame: { origin } }, 'fullscreen', `${origin}/`, { isMainFrame: true, requestingUrl: `${origin}/` }), true);
  assert.equal(fullscreenOnly({ mainFrame: { origin: 'null' } }, 'fullscreen', `${origin}/`, { isMainFrame: true, requestingUrl: `${origin}/` }), false, 'opaque mainFrame.origin');
  assert.equal(fullscreenOnly({ mainFrame: { origin } }, 'fullscreen', `${origin}//preview/x`, { isMainFrame: true, requestingUrl: `${origin}//preview/x` }), false, 'leading-slash preview alias');
  assert.equal(fullscreenOnly(null, 'fullscreen', `${origin}/`, { isMainFrame: true, requestingUrl: `${origin}/` }), false, 'null contents');
  assert.equal(fullscreenOnly({ isDestroyed: () => true, mainFrame: { origin } }, 'fullscreen', `${origin}/`, { isMainFrame: true, requestingUrl: `${origin}/` }), false, 'destroyed contents');
  assert.match(main, /setPermissionRequestHandler\(\(contents, permission, callback, details\) =>\s*callback\(fullscreenOnly\(contents, permission, details && details\.requestingUrl, details\)\)\)/);
  assert.match(main, /setPermissionCheckHandler\(\(contents, permission, requestingOrigin, details\) =>\s*fullscreenOnly\(contents, permission, requestingOrigin, details\)\)/);
  assert.match(main, /setDevicePermissionHandler\(\(\) => false\)/);
});

test('the window-open handler always denies a new app window', () => {
  // Electron 45 sandboxes allowed window.open children with the parent's
  // session and webPreferences, so the handler must keep denying every open;
  // a permitted HTTPS link only opens in the system browser. The handler is
  // read from main.cjs and run as written, so a change to it fails here.
  const match = /contents\.setWindowOpenHandler\((\(\{ url \}\) => \{[\s\S]*?\n  \})\);/.exec(main);
  assert.ok(match, 'the window-open handler is in main.cjs');
  const opened = [];
  const shell = { openExternal: url => { opened.push(url); return Promise.resolve(); } };
  const handler = new Function('externalLink', 'shell', `return (${match[1]});`)(externalLink, shell);
  assert.deepEqual(handler({ url: 'https://dev.mysql.com/doc/refman/8.4/en/' }), { action: 'deny' });
  assert.deepEqual(opened, ['https://dev.mysql.com/doc/refman/8.4/en/'], 'a permitted link opens only externally');
  for (const url of ['https://dev.mysql.com.evil.test/', 'http://dev.mysql.com/', 'file:///etc/passwd',
    'javascript:alert(1)', 'about:blank', '', 'not a url', 'https://user:pw@dev.mysql.com/']) {
    assert.deepEqual(handler({ url }), { action: 'deny' }, url);
  }
  assert.equal(opened.length, 1, 'no other URL reaches the system browser');
});
