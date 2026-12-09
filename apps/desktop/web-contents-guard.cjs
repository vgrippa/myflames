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

// Session webRequest.onBeforeRequest predicate: allow only the workspace
// origin, same-origin blob: URLs, and non-main-frame data:/about:blank loads.
function allowSessionRequest(details, origin, sameOrigin) {
  if (!details || typeof details.url !== 'string' || !details.url) return false;
  const url = details.url;
  if (sameOrigin(url, origin)) return true;
  if (url.startsWith(`blob:${origin}/`)) return true;
  return !!details.resourceType && details.resourceType !== 'mainFrame' &&
    (url.startsWith('data:') || url === 'about:blank');
}

function isPreviewPath(url) {
  try {
    const pathname = new URL(url).pathname.replace(/^\/+/, '/');
    return pathname === '/preview' || pathname.startsWith('/preview/');
  } catch {
    return true;
  }
}

// Permission predicate: only Fullscreen API, only for the workspace's own
// main frame whose mainFrame.origin equals the workspace origin (never
// subframes, never /preview/ URLs or leading-slash aliases, never opaque origins).
function allowFullscreen(permission, url, details, origin, sameOrigin, frameOrigin) {
  if (permission !== 'fullscreen' || !details || details.isMainFrame !== true) return false;
  if (typeof origin !== 'string' || !origin || typeof frameOrigin !== 'string' || frameOrigin !== origin) return false;
  if (!sameOrigin(url || '', origin) || isPreviewPath(url || '')) return false;
  if (details.requestingUrl && (!sameOrigin(details.requestingUrl, origin) || isPreviewPath(details.requestingUrl))) {
    return false;
  }
  return true;
}

module.exports = { guardWebContents, guardContents, allowSessionRequest, allowFullscreen };
