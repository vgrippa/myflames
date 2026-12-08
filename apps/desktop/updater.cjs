'use strict';
// In-place application updates. The backend (myflames/app_update.py) downloads
// the release's update asset into the app's private updates folder, checks it
// against the release's .sha256 and writes staged-update.json. This module
// re-reads that manifest from the fixed folder (never a path from the page),
// hashes the file again and hands it to the platform installer: on macOS
// Electron's autoUpdater (Squirrel.Mac), which installs it only when its code
// signature satisfies the running app's designated requirement; on Windows the
// NSIS installer, run silently after the backend has stopped.
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const http = require('node:http');
const { spawn } = require('node:child_process');
const { sameOrigin } = require('./backend.cjs');

const MANIFEST = 'staged-update.json';
const MAX_MANIFEST_BYTES = 4096;
const FEED_LIFETIME = 120000; // how long the page waits for Squirrel.Mac to stage the update
const FEED_CAP = 300000;      // the loopback feed never outlives this, even for a late result
const FILE_NAME = /^myflames-([0-9]+\.[0-9]+\.[0-9]+)-(macos|windows)-(arm64|x64|universal)(-setup)?\.(zip|exe)$/i;
// The backend's partial downloads (app_update.stage_update).
const PART_NAME = /^\.myflames-stage-[^/\\]*\.part$/;
const PLATFORM_FILE = { darwin: name => /-macos-[^-]+\.zip$/i.test(name), win32: name => /-windows-[^-]+-setup\.exe$/i.test(name) };

function versionParts(value) {
  const match = typeof value === 'string' && /^v?([0-9]+)\.([0-9]+)\.([0-9]+)(?:-.+)?$/.exec(value.trim());
  return match ? match.slice(1, 4).map(Number) : null;
}
function isNewer(candidate, current) {
  const a = versionParts(candidate), b = versionParts(current);
  if (!a || !b) return false;
  for (let i = 0; i < 3; i += 1) if (a[i] !== b[i]) return a[i] > b[i];
  return false;
}

// Open a file in the updates folder without following a link at its name.
function openPlain(file) {
  const before = fs.lstatSync(file);
  if (!before.isFile()) throw new Error('The staged update is not a plain file.');
  const fd = fs.openSync(file, fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW || 0));
  const after = fs.fstatSync(fd);
  if (!after.isFile() || after.ino !== before.ino || after.dev !== before.dev) {
    fs.closeSync(fd); throw new Error('The staged update changed while it was read.');
  }
  return { fd, size: after.size };
}

// The updates folder must be a real folder, not a link, and on macOS and
// Linux owned by this user with no access for anyone else: its files are
// installed without another check of who put them there.
function checkFolder(folder, platform = process.platform) {
  let stat;
  try { stat = fs.lstatSync(folder); } catch (error) { if (error.code === 'ENOENT') return false; throw error; }
  if (stat.isSymbolicLink() || !stat.isDirectory()) throw new Error('The updates folder is not a plain folder.');
  if (platform !== 'win32' && typeof process.getuid === 'function' &&
      (stat.uid !== process.getuid() || (stat.mode & 0o077) !== 0)) {
    throw new Error('The updates folder is not private to this user.');
  }
  return true;
}

// staged-update-1.0, as app_update.stage_update writes it; null when absent.
function readManifest(folder, platform = process.platform) {
  if (!checkFolder(folder, platform)) return null;
  const file = path.join(folder, MANIFEST);
  try { fs.lstatSync(file); } catch (error) { if (error.code === 'ENOENT') return null; throw error; }
  const { fd, size } = openPlain(file);
  let text;
  try {
    if (size > MAX_MANIFEST_BYTES) throw new Error('The staged update record is too large.');
    text = fs.readFileSync(fd, 'utf8');
  } finally { fs.closeSync(fd); }
  let record;
  try { record = JSON.parse(text); } catch { throw new Error('The staged update record is unreadable.'); }
  const match = record && typeof record.file === 'string' && FILE_NAME.exec(record.file);
  if (!record || record.schema_version !== 'staged-update-1.0' || !match || record.platform !== platform ||
      !PLATFORM_FILE[platform] || !PLATFORM_FILE[platform](record.file) || record.version !== match[1] ||
      !Number.isSafeInteger(record.size) || record.size <= 0 || typeof record.sha256 !== 'string' ||
      !/^[0-9a-f]{64}$/.test(record.sha256)) {
    throw new Error('The staged update record is not valid.');
  }
  return { version: record.version, file: record.file, size: record.size, sha256: record.sha256 };
}

function sha256(fd) {
  const hash = crypto.createHash('sha256');
  const buffer = Buffer.allocUnsafe(1024 * 1024);
  let position = 0, read;
  while ((read = fs.readSync(fd, buffer, 0, buffer.length, position)) > 0) {
    hash.update(buffer.subarray(0, read)); position += read;
  }
  return hash.digest('hex');
}

// The staged update, checked again here: a newer version, a plain file of the
// recorded size whose SHA-256 matches. Returns its absolute path and version.
function verifyStaged(folder, currentVersion, platform = process.platform) {
  const record = readManifest(folder, platform);
  if (!record) throw new Error('No update has been downloaded.');
  if (!isNewer(record.version, currentVersion)) throw new Error('The downloaded update is not newer than this version.');
  const file = path.join(folder, record.file);
  const { fd, size } = openPlain(file);
  try {
    if (size !== record.size) throw new Error('The downloaded update has the wrong size.');
    if (sha256(fd) !== record.sha256) throw new Error('The downloaded update does not match its checksum.');
  } finally { fs.closeSync(fd); }
  return { version: record.version, file, size: record.size, sha256: record.sha256 };
}

// Only the workspace's own top frame (with the workspace security origin,
// never an opaque "null" origin such as a sandboxed preview) may use the
// update bridge.
function isWorkspaceSender(event, contents, origin) {
  return !!event && event.sender === contents && !!event.senderFrame && event.senderFrame === contents.mainFrame &&
    sameOrigin(event.senderFrame.url, origin) && event.senderFrame.origin === origin;
}

// Unlink only the names the updater writes: the record, staged release files
// and partial downloads. Anything else in the folder stays.
function removeOwnedFiles(folder) {
  let names;
  try { names = fs.readdirSync(folder); } catch { return 0; }
  let removed = 0;
  for (const name of names) {
    if (name !== MANIFEST && !FILE_NAME.test(name) && !PART_NAME.test(name)) continue;
    const file = path.join(folder, name);
    try { if (!fs.lstatSync(file).isDirectory()) { fs.unlinkSync(file); removed += 1; } } catch { /* already gone */ }
  }
  return removed;
}

// Remove a staged update that is no longer newer (it was installed, or a newer
// version was installed by hand) or whose record cannot be read. Only the
// names the updater writes are removed, and never in a folder that fails
// checkFolder (a link or a shared folder is left alone).
function removeStale(folder, currentVersion, platform = process.platform) {
  try { if (!checkFolder(folder, platform)) return false; } catch { return false; }
  let record = null;
  try { record = readManifest(folder, platform); } catch { /* unreadable: remove below */ }
  if (record && isNewer(record.version, currentVersion)) return false;
  return removeOwnedFiles(folder) > 0;
}

// Remove everything the updater owns from a folder it no longer uses: the
// roaming updates folder of Windows installs from before the move to the
// machine-local folder (security audit SA2-4). The files are only unlinked,
// never read or run, and a folder that fails checkFolder is left alone.
function purgeLegacy(folder, platform = process.platform) {
  try { if (!checkFolder(folder, platform)) return false; } catch { return false; }
  return removeOwnedFiles(folder) > 0;
}

// Where the folders the app executes files from live (updates and tools, and
// the runtime folder on POSIX). On Windows the default data folder is the
// roaming AppData, which can be a redirected share another principal can
// write to, and its owner cannot be checked here; with the default root these
// folders move to the machine-local folder instead (security audit SA2-4).
// A custom MYFLAMES_DESKTOP_DATA root keeps them under itself, where in-place
// updates are refused on Windows (unsupportedReason). macOS and Linux keep
// the one root, covered by the owner and mode checks.
// The machine-local folder the app may execute files from, or null: only a
// drive-absolute path (X:\...) without '..' segments. A UNC share, a
// drive-relative or rooted path and an empty value are refused (release
// security gate F2), so the roaming root stays and in-place updates are off.
function trustedLocalAppData(value) {
  if (typeof value !== 'string' || !/^[A-Za-z]:[\\/]/.test(value)) return null;
  if (value.split(/[\\/]+/).some((part) => part === '..')) return null;
  return value;
}

// Whether the machine-local folder, as resolved after it was created, is
// local on Windows: a folder of its own (not the roaming fallback) whose real
// path is drive-absolute. A junction to a UNC share resolves to \\server\...
// and fails, so in-place updates stay off. macOS and Linux keep one root.
function machineFolderLocal({ platform, machineDirectory, dataDirectory }) {
  if (platform !== 'win32') return true;
  return machineDirectory !== dataDirectory && !!trustedLocalAppData(machineDirectory);
}

function machineDataRoot({ platform, dataDirectory, localAppData, folder, customDataFolder = false }) {
  const local = trustedLocalAppData(localAppData);
  if (platform === 'win32' && !customDataFolder && local) return path.join(local, folder);
  return dataDirectory;
}

// Why this copy cannot update itself in place, or null when it can. On
// Windows a data folder chosen with MYFLAMES_DESKTOP_DATA may be shared with
// other users, and its owner cannot be checked here: no silent installs then.
// A copy installed from the Microsoft Store (Electron's process.windowsStore)
// is updated by the Store; the GitHub installer would add a second copy.
function unsupportedReason({ platform, packaged, inApplications, bundleWritable, customDataFolder = false,
  machineLocal = true, windowsStore = false }) {
  if (!packaged) return 'Development builds do not update in place.';
  if (platform === 'darwin') {
    if (!inApplications) return 'Move myflames to the Applications folder to update it in place.';
    if (!bundleWritable) return 'myflames cannot replace itself in this folder.';
    return null;
  }
  if (platform === 'win32') {
    if (windowsStore === true) return 'The Microsoft Store installs updates for this copy of myflames.';
    if (customDataFolder) return 'myflames does not update in place when MYFLAMES_DESKTOP_DATA chooses its data folder.';
    if (!machineLocal) return 'myflames does not update in place without a local %LOCALAPPDATA% folder.';
    return null;
  }
  return 'This system does not update in place.';
}

// Squirrel.Mac reads a JSON feed and then the zip it names. Serve exactly
// those two answers, once, on loopback under an unguessable path.
function serveOnce(file, size, { lifetime = FEED_LIFETIME } = {}) {
  const token = crypto.randomBytes(32).toString('hex');
  let served = false;
  // Exact request lines and Host only: nothing is parsed, so no request can throw here.
  const server = http.createServer((request, response) => {
    try {
      const { port } = server.address();
      if (request.headers.host !== `127.0.0.1:${port}`) { response.writeHead(400); response.end(); return; }
      if (request.method === 'GET' && request.url === `/${token}/feed.json`) {
        const body = JSON.stringify({ url: `http://127.0.0.1:${port}/${token}/update.zip` });
        response.writeHead(200, { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(body) });
        response.end(body); return;
      }
      if (request.method === 'GET' && request.url === `/${token}/update.zip` && !served) {
        served = true;
        response.writeHead(200, { 'Content-Type': 'application/zip', 'Content-Length': size });
        fs.createReadStream(file).on('error', () => response.destroy()).pipe(response); return;
      }
      response.writeHead(404); response.end();
    } catch {
      try { response.writeHead(400); response.end(); } catch { response.destroy(); }
    }
  });
  server.on('clientError', (_error, socket) => { try { socket.end('HTTP/1.1 400 Bad Request\r\n\r\n'); } catch { socket.destroy(); } });
  const timer = setTimeout(() => close(), lifetime);
  timer.unref?.();
  function close() { clearTimeout(timer); server.close(); server.closeAllConnections?.(); }
  return new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', () => resolve({ url: `http://127.0.0.1:${server.address().port}/${token}/feed.json`, close }));
  });
}

// Squirrel.Mac's error in plain words, without the cache paths it names.
function squirrelReason(error) {
  const message = error && typeof error.message === 'string' ? error.message : '';
  if (/code signature|did not pass validation|code requirement/i.test(message)) {
    return 'The update is not signed by the developer of this copy of myflames, so it was not installed.';
  }
  if (/lower version|downgrade/i.test(message)) {
    return 'The update is older than this copy of myflames, so it was not installed.';
  }
  const plain = message.replace(/(?:file|https?):\/\/\S+/g, '').replace(/\s+/g, ' ').trim();
  return plain ? 'The update could not be installed: ' + plain.replace(/[.:]+$/, '') + '.' : 'The update could not be installed.';
}

// Hand a verified zip to Squirrel.Mac; resolves when it has staged the update.
// The page waits *lifetime*; Squirrel.Mac cannot be cancelled, so after that
// its result is still followed (onLate on a late success) and the feed stays
// up until it settles or FEED_CAP passes.
async function prepareMac(autoUpdater, staged, { lifetime = FEED_LIFETIME, cap = FEED_CAP, onLate } = {}) {
  const feed = await serveOnce(staged.file, staged.size, { lifetime: Math.max(cap, lifetime) });
  let waiting = true;
  const settled = new Promise((resolve) => {
    const onDownloaded = () => done(null, true);
    const onError = error => done(new Error(squirrelReason(error)), false);
    const onNone = () => done(new Error('The update could not be installed.'), false);
    function done(error, downloaded) {
      autoUpdater.removeListener('update-downloaded', onDownloaded);
      autoUpdater.removeListener('error', onError);
      autoUpdater.removeListener('update-not-available', onNone);
      feed.close();
      if (!waiting && downloaded && onLate) onLate();
      resolve(error);
    }
    autoUpdater.on('update-downloaded', onDownloaded);
    autoUpdater.on('error', onError);
    autoUpdater.on('update-not-available', onNone);
  });
  autoUpdater.setFeedURL({ url: feed.url, serverType: 'json' });
  autoUpdater.checkForUpdates();
  let timer;
  const timeout = new Promise((resolve) => { timer = setTimeout(() => resolve('timeout'), lifetime); timer.unref?.(); });
  const outcome = await Promise.race([settled, timeout]);
  clearTimeout(timer);
  waiting = false;
  if (outcome === 'timeout') throw new Error('Installing the update took too long. myflames keeps trying; check again in a moment.');
  if (outcome) throw outcome;
}

// The NSIS installer electron-builder makes: /S silent, --updated keeps the
// app's data, --force-run starts the new version when it finishes.
function windowsInstallerArgs(relaunch) {
  return ['--updated', '/S', ...(relaunch ? ['--force-run'] : [])];
}
function launchWindowsInstaller(file, relaunch, run = spawn) {
  // Started from its own folder, never the install folder it replaces.
  const child = run(file, windowsInstallerArgs(relaunch), { cwd: path.dirname(file), detached: true, stdio: 'ignore', windowsHide: true, shell: false });
  child.unref();
  return child;
}

module.exports = { MANIFEST, FILE_NAME, isNewer, checkFolder, readManifest, verifyStaged, removeStale, purgeLegacy, machineDataRoot, trustedLocalAppData, machineFolderLocal,
  unsupportedReason, isWorkspaceSender, serveOnce, prepareMac, windowsInstallerArgs, launchWindowsInstaller };
