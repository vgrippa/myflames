'use strict';
// App-wide webContents guard (security audit SA2, hardening ideas): main.cjs
// wires navigation, redirect, webview and window-open rules on the workspace
// window's own webContents, but those Electron handlers are per-contents, so
// any other webContents ever created (a popup the shell missed, an attached
// guest) would have none of them. This module gives every webContents the
// same rules through the app-wide web-contents-created event.
//
// The workspace window keeps its own handlers in main.cjs: its
// setWindowOpenHandler runs after this guard's and replaces it, so its
// behavior (allowed external links open in the browser) is unchanged, while
// every other webContents gets a plain deny.
//
// DevTools contents are exempt: an unpackaged run must keep its debugger,
// and the devtools frontend does not navigate to the workspace origin.
function isDevtools(contents) {
  return typeof contents.getType === 'function' && contents.getType() === 'devtools';
}

function guardContents(contents, sameOrigin, origin) {
  // WebRTC traffic bypasses session.webRequest, so the request filter cannot
  // see it. With the session proxy at mode 'direct' there is no UDP-capable
  // proxy, and this policy makes WebRTC use only TCP through a proxy: peer
  // connections cannot be established (Electron webContents docs). The
  // workspace uses no WebRTC.
  contents.setWebRTCIPHandlingPolicy('disable_non_proxied_udp');
  if (isDevtools(contents)) return;
  contents.on('will-attach-webview', event => event.preventDefault());
  contents.on('will-navigate', (event, url) => { if (!sameOrigin(url, origin)) event.preventDefault(); });
  contents.on('will-redirect', (event, url) => { if (!sameOrigin(url, origin)) event.preventDefault(); });
  contents.setWindowOpenHandler(() => ({ action: 'deny' }));
}

function guardWebContents(app, { sameOrigin, origin }) {
  app.on('web-contents-created', (event, contents) => guardContents(contents, sameOrigin, origin));
}

module.exports = { guardWebContents, guardContents };
