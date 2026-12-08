'use strict';
// App-wide webContents guard (security audit SA2, hardening ideas): every
// webContents, not only the workspace window's, gets the navigation,
// redirect, webview and window-open rules, plus the WebRTC policy that
// closes what session.webRequest cannot see. The guard module is run with a
// fake app and fake contents; main.cjs is read as text for the wiring checks
// (same pattern as remote-debugging.test.cjs), so a change to the wiring
// fails here.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const { guardWebContents, guardContents } = require('../web-contents-guard.cjs');

const main = fs.readFileSync(path.join(__dirname, '..', 'main.cjs'), 'utf8');
const origin = 'http://127.0.0.1:8123';
const sameOrigin = (url, allowed) => url.startsWith(allowed + '/') || url === allowed;

function fakeApp() {
  const listeners = {};
  return {
    on(name, fn) { (listeners[name] ||= []).push(fn); },
    emit(name, ...args) { for (const fn of listeners[name] || []) fn({}, ...args); },
  };
}

function fakeContents(type = 'window') {
  const listeners = {};
  const fake = {
    prevented: [],
    rtcPolicy: null,
    windowOpenHandler: null,
    on(name, fn) { (listeners[name] ||= []).push(fn); },
    emit(name, ...args) {
      const event = { preventDefault: () => fake.prevented.push(name) };
      for (const fn of listeners[name] || []) fn(event, ...args);
    },
    setWindowOpenHandler(fn) { fake.windowOpenHandler = fn; },
    setWebRTCIPHandlingPolicy(policy) { fake.rtcPolicy = policy; },
    getType() { return type; },
  };
  return fake;
}

test('every new webContents gets the navigation, webview and window-open rules', () => {
  const app = fakeApp();
  guardWebContents(app, { sameOrigin, origin });
  const contents = fakeContents();
  app.emit('web-contents-created', contents);

  assert.equal(contents.windowOpenHandler({ url: 'https://example.com/' }).action, 'deny');
  assert.equal(contents.windowOpenHandler({ url: origin + '/' }).action, 'deny');

  contents.emit('will-attach-webview');
  assert.deepEqual(contents.prevented, ['will-attach-webview']);

  contents.emit('will-navigate', 'https://tracker.example/');
  contents.emit('will-redirect', 'https://tracker.example/');
  assert.deepEqual(contents.prevented.slice(1), ['will-navigate', 'will-redirect']);

  // The workspace origin itself still navigates and redirects.
  const before = contents.prevented.length;
  contents.emit('will-navigate', origin + '/api/session/load');
  contents.emit('will-redirect', origin + '/');
  assert.equal(contents.prevented.length, before);
});

test('the WebRTC policy is set on every webContents, including DevTools', () => {
  const app = fakeApp();
  guardWebContents(app, { sameOrigin, origin });
  const contents = fakeContents();
  const devtools = fakeContents('devtools');
  app.emit('web-contents-created', contents);
  app.emit('web-contents-created', devtools);
  assert.equal(contents.rtcPolicy, 'disable_non_proxied_udp');
  assert.equal(devtools.rtcPolicy, 'disable_non_proxied_udp');
});

test('DevTools contents keep working in an unpackaged run', () => {
  const devtools = fakeContents('devtools');
  guardContents(devtools, sameOrigin, origin);
  // No navigation, redirect, webview or window-open handler is attached:
  // nothing the devtools frontend loads is refused.
  devtools.emit('will-navigate', 'devtools://devtools/bundled/inspector.html');
  devtools.emit('will-attach-webview');
  assert.deepEqual(devtools.prevented, []);
  assert.equal(devtools.windowOpenHandler, null);
});

test('main.cjs wires the guard before the window and keeps its own window-open handler', () => {
  assert.match(main, /require\('\.\/web-contents-guard\.cjs'\)/);
  const guard = main.indexOf('guardWebContents(app, { sameOrigin, origin })');
  const created = main.indexOf('window = new BrowserWindow(');
  assert.ok(guard >= 0 && created > guard, 'the app-wide guard is registered before the window is created');
  // The workspace window's own handler runs after construction, so it
  // replaces the guard's plain deny and keeps opening allowed external links.
  const handler = main.indexOf("contents.setWindowOpenHandler(({ url }) => {");
  assert.ok(handler > created, 'the workspace window keeps its external-link window-open handler');
  assert.match(main, /if \(safe\) void shell\.openExternal\(safe\)/);
});

test('main.cjs disables the WebTransport Blink feature before app startup', () => {
  const marker = "app.commandLine.appendSwitch('disable-blink-features', 'WebTransport')";
  const disabled = main.indexOf(marker);
  const ready = main.indexOf('app.whenReady()');
  assert.ok(disabled >= 0 && ready > disabled, 'the WebTransport switch is appended before app.whenReady()');
});

test('main.cjs smoke origin probe recognizes connect-src CSP blocking alongside webRequest', () => {
  assert.match(main, /document\.addEventListener\('securitypolicyviolation', onViolation\)/);
  assert.match(main, /violatedDirective \|\| ''\)\.startsWith\('connect-src'\)/);
  assert.match(main, /if \(!externalProbe\.blocked \|\| \(!externalProbe\.cspBlocked && blockedSmokeRequests < 1\)\)/);
});
