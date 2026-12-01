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

const main = fs.readFileSync(path.join(__dirname, '..', 'main.cjs'), 'utf8');
const rule = /const fullscreenOnly = (\(permission, url\) => [^;]+);/.exec(main);

test('main.cjs grants only fullscreen, only to the workspace origin', () => {
  assert.ok(rule, 'the fullscreenOnly rule is in main.cjs');
  const origin = 'http://127.0.0.1:41234';
  const fullscreenOnly = new Function('sameOrigin', 'origin', `return ${rule[1]};`)(sameOrigin, origin);
  assert.equal(fullscreenOnly('fullscreen', `${origin}/`), true);
  assert.equal(fullscreenOnly('fullscreen', origin), true);
  for (const url of ['http://127.0.0.1:9/', 'https://example.com/', '', 'not a url', `http://user:pw@127.0.0.1:41234/`])
    assert.equal(fullscreenOnly('fullscreen', url), false, url);
  for (const permission of ['media', 'display-capture', 'geolocation', 'notifications', 'clipboard-read', 'openExternal', 'pointerLock'])
    assert.equal(fullscreenOnly(permission, `${origin}/`), false, permission);
  // Both handlers use the rule; the device handler still refuses everything.
  assert.match(main, /setPermissionRequestHandler\(\(_contents, permission, callback, details\) =>\s*callback\(fullscreenOnly\(permission, details && details\.requestingUrl\)\)\)/);
  assert.match(main, /setPermissionCheckHandler\(\(_contents, permission, requestingOrigin\) => fullscreenOnly\(permission, requestingOrigin\)\)/);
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
