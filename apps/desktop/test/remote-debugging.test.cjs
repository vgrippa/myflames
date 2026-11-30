'use strict';
// Remote debugging guard (security audit SA2-3): a packaged app started with
// --remote-debugging-port or --remote-debugging-pipe would serve an
// unauthenticated loopback DevTools endpoint. main.cjs refuses to start
// instead, unless the launch sets MYFLAMES_DESKTOP_AUTOMATION, the explicit
// opt-in of the packaged smokes. The rule is read from main.cjs and run as
// written, so a change to it fails here.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const main = fs.readFileSync(path.join(__dirname, '..', 'main.cjs'), 'utf8');

function loadGuard() {
  const start = main.indexOf('function refuseRemoteDebugging(');
  const end = main.indexOf('if (refuseRemoteDebugging(app, process.env))');
  assert.ok(start >= 0 && end > start, 'the refuseRemoteDebugging guard is in main.cjs');
  return vm.runInNewContext(main.slice(start, end) + '\nrefuseRemoteDebugging', {});
}

function fakeApp(packaged, switches = []) {
  return { isPackaged: packaged, commandLine: { hasSwitch: name => switches.includes(name) } };
}

test('a packaged launch with a remote debugging switch is refused', () => {
  const refuse = loadGuard();
  assert.equal(refuse(fakeApp(true, ['remote-debugging-port']), {}), true);
  assert.equal(refuse(fakeApp(true, ['remote-debugging-pipe']), {}), true);
  assert.equal(refuse(fakeApp(true, ['remote-debugging-port', 'remote-debugging-pipe']), {}), true);
  // The switch value does not matter: its presence opens the endpoint.
  assert.equal(refuse(fakeApp(true, ['remote-debugging-port']), { MYFLAMES_DESKTOP_AUTOMATION: '' }), true);
});

test('the automation opt-in, development builds and ordinary launches pass', () => {
  const refuse = loadGuard();
  // The packaged smokes attach through the endpoint with this explicit opt-in.
  assert.equal(refuse(fakeApp(true, ['remote-debugging-port']), { MYFLAMES_DESKTOP_AUTOMATION: '1' }), false);
  assert.equal(refuse(fakeApp(true, ['remote-debugging-pipe']), { MYFLAMES_DESKTOP_AUTOMATION: '1' }), false);
  // Development runs keep --remote-debugging-port for debugging the workspace.
  assert.equal(refuse(fakeApp(false, ['remote-debugging-port']), {}), false);
  // No switch, nothing to refuse.
  assert.equal(refuse(fakeApp(true, []), {}), false);
  assert.equal(refuse(fakeApp(true, ['inspect']), {}), false);
});

test('the guard runs before app.whenReady and the packaged smokes set the opt-in', () => {
  const guard = main.indexOf('refuseRemoteDebugging(app, process.env)');
  const ready = main.indexOf('app.whenReady()');
  assert.ok(guard >= 0 && ready > guard, 'the guard is checked before app.whenReady()');
  assert.match(main, /Refusing to start: the packaged myflames app does not accept remote debugging switches/);
  for (const smoke of ['preferences-smoke.cjs', 'editor-settings-smoke.cjs']) {
    const source = fs.readFileSync(path.join(__dirname, '..', 'scripts', smoke), 'utf8');
    assert.match(source, /MYFLAMES_DESKTOP_AUTOMATION: '1'/, `${smoke} sets the automation opt-in`);
    assert.match(source, /--remote-debugging-port=/, `${smoke} attaches through the debugging endpoint`);
  }
});
