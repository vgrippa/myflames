#!/usr/bin/env python3
"""Attach the bundled MySQL client's unmodified source archive to a release.

NOTICE promises that every release which bundles the MySQL client carries the
unmodified source archive apps/desktop/mysql-client.lock.json names
(source.archive, mysql-<version>.tar.gz) and its .sha256. The archive is about
480 MB, so the "Release source archive" workflow
(.github/workflows/release-source-archive.yml) runs this script server side:

    python3 scripts/release_source_archive.py --release vX.Y.Z --out <new folder>
    python3 scripts/release_source_archive.py --release vX.Y.Z --out <new folder> --check [--lock FILE]

1. Finds exactly one release with that tag (drafts included).
2. Resolves the release's commit (the tag's commit; for a draft whose tag
   does not exist yet, its target_commitish) to a full SHA that must be on
   master, and reads the lock there: source.archive on cdn.mysql.com must name
   mysql-<version>.tar.gz, and source.sha256 and source.size must pin it.
3. When both files are already attached and match the pin, reports "already
   attached". An attached file that does not match is refused: this script
   never replaces or deletes an asset.
4. Takes the archive from the newest published release whose asset digest
   equals the pin (gh release download), otherwise from cdn.mysql.com over
   HTTPS, and checks its size and SHA-256 against the pin before uploading.
5. Writes "<sha256>  <name>\\n", uploads only the missing files
   (gh release upload, never --clobber), then re-reads the release and checks
   each uploaded asset's digest.

--check runs steps 1 to 3 and uploads nothing; with --lock FILE it takes the
pin from a local lock file that names the same archive as the release's lock
(for releases made before the pin existed). The JSON record goes to
<out>/release-source-archive.json. Exit 0 when the release carries both
files, 1 when refused (or, with --check, when a file is missing), 2 for a
usage error. Stdlib only, Python 3.7+; gh runs through argv lists.
"""
import argparse
import base64
import collections
import hashlib
import http.client
import importlib.util
import json
import os
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

REPOSITORY = "vgrippa/myflames"
LOCK_PATH = "apps/desktop/mysql-client.lock.json"
CDN_HOST = "cdn.mysql.com"
RECORD_NAME = "release-source-archive.json"
SCHEMA_VERSION = "release-source-archive-1.0"
USER_AGENT = "myflames-release-source-archive"

TAG_RE = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")
VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
COMMIT_RE = re.compile(r"[0-9a-f]{40}")
BRANCH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
# The raw lock text, before urlsplit (which drops tab, CR and LF).
ARCHIVE_URL_RE = re.compile(r"https://cdn\.mysql\.com/[A-Za-z0-9._/-]+")

# Time budget. Every bound below ends inside the workflow's timeout-minutes
# (60), so a stuck call is stopped by this script, which then writes its
# record, and not by the runner: at most two transfers (download, upload) of
# TRANSFER_TIMEOUT each, plus one CDN read that stalls past the CDN deadline
# (each socket read ends after CDN_TIMEOUT; the deadline is checked after every
# read, which returns whatever has arrived), at most MAX_API_CALLS gh api calls
# of API_TIMEOUT each, and the re-read pauses:
# 2 * 1200 + 60 + 13 * 60 + 3 * 5 = 3255 s, under 3600 s. A 480 MB transfer
# at 1 MB/s takes 8 minutes.
API_TIMEOUT = 60
TRANSFER_TIMEOUT = 1200
CDN_TIMEOUT = 60
TAG_HOPS = 3
REREAD_ATTEMPTS = 4
REREAD_DELAY = 5
# releases list, tag ref, TAG_HOPS annotated tags (or the commits lookup of a
# draft without a tag), master ref, compare, lock, .sha256 content, re-reads.
MAX_API_CALLS = 1 + 1 + TAG_HOPS + 1 + 1 + 1 + 1 + REREAD_ATTEMPTS
CHUNK = 1 << 20
LOCK_MAX_BYTES = 1 << 20

Pin = collections.namedtuple("Pin", "name url version sha256 size")


def _load_fetch_store_package():
    """scripts/fetch_store_package.py, for its check_on_master rule (no sys.path change)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fetch_store_package.py")
    spec = importlib.util.spec_from_file_location("fetch_store_package", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fetch_store_package = _load_fetch_store_package()


class Refused(Exception):
    """A refusal with a one-line reason and optional detail lines."""

    def __init__(self, message, details=()):
        super(Refused, self).__init__(message)
        self.details = list(details)


def one_line(text):
    """*text* on one line, without control characters (no workflow commands)."""
    return re.sub(r"[\x00-\x1f\x7f]+", " ", str(text or "")).strip()


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def checksum_line(pin):
    """The .sha256 file, in sha256sum format: '<hex>  <name>\\n'."""
    return ("%s  %s\n" % (pin.sha256, pin.name)).encode("ascii")


# --- gh -------------------------------------------------------------------

def default_gh_runner(args, timeout=API_TIMEOUT):
    """Run gh with an argv list; never raises on a non-zero exit. The output is
    decoded without newline translation, so an asset's bytes are read as they are."""
    proc = subprocess.run(["gh"] + list(args), check=False, capture_output=True, timeout=timeout)
    return subprocess.CompletedProcess(proc.args, proc.returncode, proc.stdout.decode("utf-8", "replace"),
                                       proc.stderr.decode("utf-8", "replace"))


def run_gh(gh, args, what, timeout=API_TIMEOUT):
    """stdout of a gh call, or Refused with gh's own first error line."""
    try:
        proc = gh(list(args), timeout=timeout)
    except subprocess.TimeoutExpired:
        raise Refused("%s did not finish within %d s" % (what, timeout)) from None
    except OSError as err:
        raise Refused("cannot run gh: %s" % (err.strerror or err)) from None
    if proc.returncode != 0:
        reason = one_line(proc.stderr or proc.stdout)[:300]
        raise Refused("%s failed: %s" % (what, reason or "exit %d" % proc.returncode))
    return proc.stdout or ""


def gh_not_found(proc):
    """True when a failed `gh api` call was an HTTP 404."""
    return "HTTP 404" in (proc.stderr or "") or "Not Found (HTTP 404)" in (proc.stdout or "")


def api_json(gh, endpoint, allow_not_found=False):
    """The parsed answer of `gh api <endpoint>`; None for a 404 when *allow_not_found*."""
    what = "gh api " + endpoint
    try:
        proc = gh(["api", endpoint], timeout=API_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise Refused("%s did not finish within %d s" % (what, API_TIMEOUT)) from None
    except OSError as err:
        raise Refused("cannot run gh: %s" % (err.strerror or err)) from None
    if proc.returncode != 0:
        if allow_not_found and gh_not_found(proc):
            return None
        reason = one_line(proc.stderr or proc.stdout)[:300]
        raise Refused("%s failed: %s" % (what, reason or "exit %d" % proc.returncode))
    try:
        return json.loads(proc.stdout or "")
    except ValueError as err:
        raise Refused("%s returned invalid JSON: %s" % (what, err)) from None


def json_values(text):
    """Every JSON value in *text*: `gh api --paginate` prints one per page."""
    decoder, values, index = json.JSONDecoder(), [], 0
    while True:
        while index < len(text) and text[index].isspace():
            index += 1
        if index >= len(text):
            return values
        value, index = decoder.raw_decode(text, index)
        values.append(value)


def list_releases(gh):
    endpoint = "repos/%s/releases?per_page=100" % REPOSITORY
    text = run_gh(gh, ["api", "--paginate", endpoint], "gh api " + endpoint)
    try:
        pages = json_values(text)
    except ValueError as err:
        raise Refused("gh api %s returned invalid JSON: %s" % (endpoint, err)) from None
    releases = []
    for page in pages:
        if not isinstance(page, list) or not all(isinstance(item, dict) for item in page):
            raise Refused("gh api %s did not return a list of releases" % endpoint)
        releases.extend(page)
    return releases


def get_release(gh, release_id):
    endpoint = "repos/%s/releases/%d" % (REPOSITORY, release_id)
    release = api_json(gh, endpoint)
    if not isinstance(release, dict):
        raise Refused("gh api %s did not return a release" % endpoint)
    return release


def read_asset_text(gh, asset_id):
    """The content of a small release asset, by its numeric id."""
    endpoint = "repos/%s/releases/assets/%d" % (REPOSITORY, asset_id)
    return run_gh(gh, ["api", "-H", "Accept: application/octet-stream", endpoint], "gh api " + endpoint)


def tag_commit(gh, tag):
    """The commit an existing tag points to (annotated tags peeled), or None when the tag does not exist."""
    ref = api_json(gh, "repos/%s/git/ref/tags/%s" % (REPOSITORY, tag), allow_not_found=True)
    if ref is None:
        return None
    obj = ref.get("object") if isinstance(ref, dict) else None
    if not isinstance(ref, dict) or ref.get("ref") != "refs/tags/" + tag or not isinstance(obj, dict):
        raise Refused("cannot read the tag %s" % tag)
    for _ in range(TAG_HOPS):
        if obj.get("type") != "tag":
            break
        sha = obj.get("sha")
        if not isinstance(sha, str) or not COMMIT_RE.fullmatch(sha):
            raise Refused("the annotated tag %s has an invalid object SHA" % tag)
        data = api_json(gh, "repos/%s/git/tags/%s" % (REPOSITORY, sha))
        obj = data.get("object") if isinstance(data, dict) else None
        if not isinstance(obj, dict):
            raise Refused("the annotated tag %s names no object" % tag)
    sha = obj.get("sha")
    if obj.get("type") != "commit" or not isinstance(sha, str) or not COMMIT_RE.fullmatch(sha):
        raise Refused("the tag %s does not point to a commit (type %r)" % (tag, obj.get("type")))
    return sha


def release_commit(gh, release):
    """(ref, commit): the full SHA whose lock this release ships.

    A published release ships its tag's commit. A draft ships its tag's commit
    when the tag already exists, otherwise its target_commitish resolved
    through the commits API (a branch, a short SHA or another ref)."""
    tag = release["tag_name"]
    commit = tag_commit(gh, tag)
    ref = tag
    if commit is None:
        if not release["draft"]:
            raise Refused("the published release %s has no tag %s in %s" % (tag, tag, REPOSITORY))
        ref = release.get("target_commitish")
        if (not isinstance(ref, str) or not (COMMIT_RE.fullmatch(ref) or BRANCH_RE.fullmatch(ref))
                or ".." in ref):
            raise Refused("draft %s has no usable target_commitish (%r)" % (tag, ref))
        data = api_json(gh, "repos/%s/commits/%s" % (REPOSITORY, urllib.parse.quote(ref, safe="/")))
        commit = data.get("sha") if isinstance(data, dict) else None
        if not isinstance(commit, str) or not COMMIT_RE.fullmatch(commit):
            raise Refused("draft %s: target_commitish %r does not resolve to a commit" % (tag, ref))
    return ref, commit


def require_on_master(gh, tag, commit):
    """Refuse unless *commit* is refs/heads/master or an ancestor of it
    (scripts/fetch_store_package.py check_on_master, the Store workflow's rule)."""
    try:
        fetch_store_package.check_on_master(lambda endpoint: api_json(gh, endpoint), commit)
    except fetch_store_package.Refused as err:
        raise Refused("release %s: %s" % (tag, one_line(err))) from None


def read_lock_at(gh, ref):
    """apps/desktop/mysql-client.lock.json at *ref* (a full commit SHA), parsed."""
    endpoint = "repos/%s/contents/%s?ref=%s" % (REPOSITORY, LOCK_PATH, urllib.parse.quote(ref, safe=""))
    text = run_gh(gh, ["api", endpoint], "gh api " + endpoint)
    try:
        data = json.loads(text)
        if not isinstance(data, dict) or data.get("type") != "file" or data.get("encoding") != "base64":
            raise ValueError("not a base64 file answer")
        raw = base64.b64decode(data["content"])
        if len(raw) > LOCK_MAX_BYTES:
            raise ValueError("larger than %d bytes" % LOCK_MAX_BYTES)
        lock = json.loads(raw.decode("utf-8"))
    except (KeyError, TypeError, ValueError) as err:
        raise Refused("cannot read %s at %s: %s" % (LOCK_PATH, ref, one_line(err))) from None
    return lock


def read_local_lock(path):
    try:
        with open(path, "rb") as handle:
            raw = handle.read(LOCK_MAX_BYTES + 1)
        if len(raw) > LOCK_MAX_BYTES:
            raise ValueError("larger than %d bytes" % LOCK_MAX_BYTES)
        return json.loads(raw.decode("utf-8"))
    except (OSError, ValueError) as err:
        raise Refused("cannot read the local lock %s: %s" % (path, one_line(err))) from None


# --- the pin ----------------------------------------------------------------

def parse_pin(lock, where, require_digest=True):
    """The pinned source archive from a lock; Refused unless it is strict."""
    if not isinstance(lock, dict):
        raise Refused("%s is not a JSON object" % where)
    version = lock.get("version")
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        raise Refused("%s: version must be the bundled MySQL release (X.Y.Z)" % where)
    source = lock.get("source")
    url = source.get("archive") if isinstance(source, dict) else None
    if not isinstance(url, str):
        raise Refused("%s: source.archive must name the unmodified source archive" % where)
    if not ARCHIVE_URL_RE.fullmatch(url):
        raise Refused("%s: source.archive must be a plain https://%s/ address (letters, digits, '.', '_', '/', "
                      "'-')" % (where, CDN_HOST))
    parts = urllib.parse.urlsplit(url)
    name = parts.path.rsplit("/", 1)[-1]
    expected = "mysql-%s.tar.gz" % version
    if (parts.scheme != "https" or parts.netloc != CDN_HOST or parts.query or parts.fragment
            or "?" in url or "#" in url):
        raise Refused("%s: source.archive must be a plain https://%s/ address" % (where, CDN_HOST))
    if name != expected:
        raise Refused("%s: source.archive must name %s for MySQL %s, not %r" % (where, expected, version, name))
    digest, size = source.get("sha256"), source.get("size")
    if digest is None and not require_digest:
        return Pin(name, url, version, None, None)
    if digest is None:
        raise Refused("%s pins no source.sha256 for %s: pin the archive first (record source.sha256 and "
                      "source.size in %s after checking the archive, as its comment describes), then run "
                      "this again" % (where, name, LOCK_PATH))
    if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
        raise Refused("%s: source.sha256 must be 64 lowercase hex digits" % where)
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        raise Refused("%s: source.size must be a positive byte count" % where)
    return Pin(name, url, version, digest, size)


def asset_digest(asset):
    """The hex SHA-256 GitHub reports for an asset ("digest": "sha256:<hex>"), or None."""
    value = asset.get("digest") if isinstance(asset, dict) else None
    if isinstance(value, str) and value.startswith("sha256:") and SHA256_RE.fullmatch(value[7:]):
        return value[7:]
    return None


def assets_by_name(release):
    assets = release.get("assets")
    if not isinstance(assets, list):
        raise Refused("release %s has no assets list" % release.get("tag_name"))
    return {asset["name"]: asset for asset in assets
            if isinstance(asset, dict) and isinstance(asset.get("name"), str)}


def find_release(releases, tag):
    matches = [release for release in releases if release.get("tag_name") == tag]
    if not matches:
        raise Refused("no release (drafts included) has the tag %s" % tag)
    if len(matches) > 1:
        raise Refused("%d releases (drafts included) have the tag %s; keep one of them" % (len(matches), tag))
    release = matches[0]
    if not isinstance(release.get("id"), int) or isinstance(release.get("id"), bool):
        raise Refused("release %s has no numeric id" % tag)
    if not isinstance(release.get("draft"), bool):
        raise Refused("release %s does not say whether it is a draft" % tag)
    return release


def check_attached(gh, release, pin):
    """The missing file names; Refused when an attached file does not match."""
    by_name = assets_by_name(release)
    tag = release["tag_name"]
    problems = []
    archive = by_name.get(pin.name)
    if archive is not None:
        digest = asset_digest(archive)
        if archive.get("state") != "uploaded":
            problems.append("%s on %s is not fully uploaded (state %r)" % (pin.name, tag, archive.get("state")))
        elif digest is None:
            problems.append("GitHub reports no sha256 digest for %s on %s, so it cannot be checked against the pin"
                            % (pin.name, tag))
        elif digest != pin.sha256:
            problems.append("%s on %s has digest sha256:%s, not the pinned sha256:%s" % (pin.name, tag, digest,
                                                                                         pin.sha256))
        elif archive.get("size") != pin.size:
            problems.append("%s on %s is %r bytes, not the pinned %d" % (pin.name, tag, archive.get("size"), pin.size))
    checksum_name = pin.name + ".sha256"
    checksum = by_name.get(checksum_name)
    if checksum is not None:
        expected = checksum_line(pin)
        if checksum.get("state") != "uploaded":
            problems.append("%s on %s is not fully uploaded (state %r)" % (checksum_name, tag, checksum.get("state")))
        elif checksum.get("size") != len(expected):
            problems.append("%s on %s is %r bytes, not the %d bytes of %r" % (checksum_name, tag, checksum.get("size"),
                                                                             len(expected), expected.decode("ascii")))
        elif asset_digest(checksum) is None:
            problems.append("GitHub reports no sha256 digest for %s on %s, so it cannot be checked"
                            % (checksum_name, tag))
        elif asset_digest(checksum) != hashlib.sha256(expected).hexdigest():
            problems.append("%s on %s has digest sha256:%s, not the digest of %r"
                            % (checksum_name, tag, asset_digest(checksum), expected.decode("ascii")))
        elif not isinstance(checksum.get("id"), int) or isinstance(checksum.get("id"), bool):
            problems.append("%s on %s has no numeric asset id" % (checksum_name, tag))
        elif read_asset_text(gh, checksum["id"]).encode("utf-8", "replace") != expected:
            problems.append("%s on %s does not hold %r" % (checksum_name, tag, expected.decode("ascii")))
    if problems:
        raise Refused("%s already carries source files that do not match the pin; this script never replaces or "
                      "deletes an asset, so fix them by hand in the release and run it again" % tag, problems)
    return [name for name, asset in ((pin.name, archive), (checksum_name, checksum)) if asset is None]


def find_copy(releases, target, pin):
    """The newest published release (other than *target*) whose archive matches the pin."""
    found = []
    for release in releases:
        if release.get("draft") is not False or release.get("id") == target["id"]:
            continue
        tag = release.get("tag_name")
        if not isinstance(tag, str) or not TAG_RE.fullmatch(tag):
            continue
        asset = assets_by_name(release).get(pin.name)
        if (asset is not None and asset.get("state") == "uploaded" and asset_digest(asset) == pin.sha256
                and asset.get("size") == pin.size):
            published = release.get("published_at") if isinstance(release.get("published_at"), str) else ""
            found.append((published, release["id"] if isinstance(release.get("id"), int) else 0, tag))
    return max(found)[2] if found else None


# --- getting the bytes ------------------------------------------------------

def verify_file(path, pin):
    """Size and SHA-256 of the file at *path*, which must match the pin."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError as err:
        raise Refused("cannot open %s: %s" % (path, err.strerror or err)) from None
    with os.fdopen(fd, "rb") as handle:
        digest, total = hashlib.sha256(), 0
        while total <= pin.size:
            block = handle.read(min(CHUNK, pin.size + 1 - total))
            if not block:
                break
            total += len(block)
            digest.update(block)
    if total != pin.size:
        raise Refused("%s is %s bytes, not the pinned %d; nothing was uploaded"
                      % (pin.name, "more than %d" % pin.size if total > pin.size else total, pin.size))
    if digest.hexdigest() != pin.sha256:
        raise Refused("%s has sha256 %s, not the pinned %s; nothing was uploaded"
                      % (pin.name, digest.hexdigest(), pin.sha256))
    return digest.hexdigest()


def download_from_release(gh, tag, pin, folder):
    os.mkdir(folder)
    run_gh(gh, ["release", "download", tag, "-R", REPOSITORY, "--pattern", pin.name, "--dir", folder],
           "gh release download %s %s" % (tag, pin.name), timeout=TRANSFER_TIMEOUT)
    entries = sorted(os.listdir(folder))
    if entries != [pin.name]:
        raise Refused("gh release download %s left %r in %s, not just %s" % (tag, entries, folder, pin.name))
    path = os.path.join(folder, pin.name)
    verify_file(path, pin)
    return path


class SameHostRedirect(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to another https address on cdn.mysql.com."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parts = urllib.parse.urlsplit(newurl)
        if parts.scheme != "https" or parts.netloc != CDN_HOST:
            raise Refused("%s redirected to %s://%s; only https://%s is accepted"
                          % (CDN_HOST, one_line(parts.scheme), one_line(parts.netloc), CDN_HOST))
        return urllib.request.HTTPRedirectHandler.redirect_request(self, req, fp, code, msg, headers, newurl)


def default_open_url(url, timeout):
    """HTTPS GET with certificate checks, following redirects only within cdn.mysql.com."""
    opener = urllib.request.OpenerDirector()
    for handler in (urllib.request.UnknownHandler(),
                    urllib.request.HTTPSHandler(context=ssl.create_default_context()),
                    SameHostRedirect(),
                    urllib.request.HTTPDefaultErrorHandler(),
                    urllib.request.HTTPErrorProcessor()):
        opener.add_handler(handler)
    return opener.open(urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), timeout=timeout)


def download_from_cdn(open_url, pin, folder, clock=time.monotonic):
    """The pinned archive from cdn.mysql.com, within TRANSFER_TIMEOUT, checked against the pin."""
    parts = urllib.parse.urlsplit(pin.url)
    if parts.scheme != "https" or parts.netloc != CDN_HOST:
        raise Refused("the pinned archive is not on https://%s" % CDN_HOST)
    os.mkdir(folder)
    path = os.path.join(folder, pin.name)
    deadline = clock() + TRANSFER_TIMEOUT
    try:
        # The socket timeout: a read that receives nothing ends after this.
        response = open_url(pin.url, min(CDN_TIMEOUT, TRANSFER_TIMEOUT))
    except Refused:
        raise
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as err:
        # IncompleteRead, BadStatusLine, LineTooLong: the connection broke mid-answer.
        raise Refused("download from %s failed: %s: %s" % (CDN_HOST, type(err).__name__, one_line(err))) from None
    try:
        status = getattr(response, "status", None)
        if status != 200:
            raise Refused("%s answered HTTP %s for %s" % (CDN_HOST, status, pin.name))
        final = urllib.parse.urlsplit(response.geturl())
        if final.scheme != "https" or final.netloc != CDN_HOST:
            raise Refused("the download ended on %s, not https://%s" % (one_line(final.netloc), CDN_HOST))
        length = response.headers.get("Content-Length") if response.headers is not None else None
        if length is not None and length.strip() != str(pin.size):
            raise Refused("%s announced %s bytes for %s, not the pinned %d; nothing was uploaded"
                          % (CDN_HOST, one_line(length), pin.name, pin.size))
        # read1 returns what has arrived (one socket read) instead of waiting
        # for a full chunk, so a drip-fed answer meets the deadline check.
        read = getattr(response, "read1", None) or response.read
        total = 0
        with open(path, "xb") as out:
            while total <= pin.size:
                block = read(min(CHUNK, pin.size + 1 - total))
                if not block:
                    break
                total += len(block)
                out.write(block)
                if clock() > deadline:
                    raise Refused("download from %s did not finish within %d s; nothing was uploaded"
                                  % (CDN_HOST, TRANSFER_TIMEOUT))
    except (urllib.error.URLError, OSError, http.client.HTTPException) as err:
        raise Refused("download from %s failed: %s: %s" % (CDN_HOST, type(err).__name__, one_line(err))) from None
    finally:
        response.close()
    verify_file(path, pin)
    return path


# --- upload and re-read -----------------------------------------------------

def upload_and_confirm(gh, release, files, sleep):
    """Upload *files* ({name: (path, sha256)}) and check GitHub's digest of each."""
    tag = release["tag_name"]
    names = list(files)
    run_gh(gh, ["release", "upload", tag, "-R", REPOSITORY] + [files[name][0] for name in names],
           "gh release upload %s" % tag, timeout=TRANSFER_TIMEOUT)
    pending = names
    for attempt in range(REREAD_ATTEMPTS):
        if attempt:
            sleep(REREAD_DELAY)
        by_name = assets_by_name(get_release(gh, release["id"]))
        pending = []
        for name in names:
            asset = by_name.get(name)
            digest = asset_digest(asset)
            if asset is None or asset.get("state") != "uploaded" or digest is None:
                pending.append(name)
            elif digest != files[name][1]:
                raise Refused("GitHub reports sha256:%s for the uploaded %s on %s, not the local sha256:%s; "
                              "delete that asset by hand before running this again" % (digest, name, tag,
                                                                                        files[name][1]))
        if not pending:
            return
    raise Refused("after the upload, %s on %s is still missing, not fully uploaded or without a digest"
                  % (", ".join(pending), tag))


# --- main -------------------------------------------------------------------

def run(args, gh, open_url, sleep, record, say, clock=time.monotonic):
    releases = list_releases(gh)
    release = find_release(releases, args.release)
    record["release_id"] = release["id"]
    record["draft"] = release["draft"]
    say("release: %s (%s, id %d)" % (args.release, "draft" if release["draft"] else "published", release["id"]))
    ref, commit = release_commit(gh, release)
    record["lock"] = {"path": LOCK_PATH, "ref": ref, "commit": commit}
    require_on_master(gh, args.release, commit)
    where = "%s at %s (%s, on master)" % (LOCK_PATH, commit, ref)
    if args.lock:
        pin = parse_pin(read_local_lock(args.lock), "the local lock %s" % args.lock)
        at_release = parse_pin(read_lock_at(gh, commit), where, require_digest=False)
        if (at_release.version, at_release.url) != (pin.version, pin.url):
            raise Refused("the local lock pins %s but %s names %s" % (pin.url, where, at_release.url))
        if at_release.sha256 is not None and (at_release.sha256, at_release.size) != (pin.sha256, pin.size):
            raise Refused("the local lock's source.sha256 or source.size differ from %s" % where)
        record["lock"]["local_file"] = os.path.abspath(args.lock)
        say("lock: %s (local file; %s names the same archive%s)"
            % (args.lock, where, "" if at_release.sha256 is None else " with the same pin"))
    else:
        pin = parse_pin(read_lock_at(gh, commit), where)
        say("lock: %s" % where)
    record["archive"] = {"name": pin.name, "url": pin.url, "size": pin.size, "sha256": pin.sha256}
    say("pin: %s, %d bytes, sha256 %s" % (pin.name, pin.size, pin.sha256))

    missing = check_attached(gh, release, pin)
    record["missing"] = missing
    if not missing:
        record["outcome"] = "already-attached"
        say("assets: %s and %s.sha256 match the pin" % (pin.name, pin.name))
        say("outcome: already attached")
        return 0
    say("missing: %s" % ", ".join(missing))
    if release.get("immutable") is True:
        raise Refused("release %s is immutable, so GitHub accepts no new assets on it; the missing files cannot be "
                      "attached" % args.release)
    copy_from = find_copy(releases, release, pin) if pin.name in missing else None
    if args.check:
        plan = ("the attached archive" if pin.name not in missing else
                "release %s" % copy_from if copy_from else CDN_HOST)
        record["source"] = plan
        record["outcome"] = "missing"
        say("outcome: not attached yet; the workflow would take the archive from %s" % plan)
        return 1

    files = collections.OrderedDict()
    if pin.name in missing:
        if copy_from:
            record["source"] = "release %s" % copy_from
            path = download_from_release(gh, copy_from, pin, os.path.join(args.out, "from-release"))
        else:
            record["source"] = CDN_HOST
            path = download_from_cdn(open_url, pin, os.path.join(args.out, "from-cdn"), clock)
        say("source: %s; %d bytes, sha256 %s match the pin" % (record["source"], pin.size, pin.sha256))
        files[pin.name] = (path, pin.sha256)
        folder = os.path.dirname(path)
    else:
        record["source"] = "the attached archive"
        say("source: the archive already attached to %s matches the pin" % args.release)
        folder = os.path.join(args.out, "checksum")
        os.mkdir(folder)
    if pin.name + ".sha256" in missing:
        line = checksum_line(pin)
        path = os.path.join(folder, pin.name + ".sha256")
        with open(path, "xb") as handle:
            handle.write(line)
        files[pin.name + ".sha256"] = (path, hashlib.sha256(line).hexdigest())
    upload_and_confirm(gh, release, files, sleep)
    record["uploaded"] = [{"name": name, "sha256": files[name][1]} for name in files]
    for name in files:
        say("uploaded: %s sha256:%s (GitHub's digest matches)" % (name, files[name][1]))
    record["outcome"] = "attached"
    say("outcome: attached")
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="release_source_archive.py",
                                     description="Attach the bundled MySQL client's source archive and its .sha256 "
                                                 "to a release, checked against the lock's pin.")
    parser.add_argument("--release", required=True, help="release tag, vX.Y.Z (drafts included)")
    parser.add_argument("--out", required=True, help="new folder for the JSON record and downloads")
    parser.add_argument("--check", action="store_true",
                        help="steps 1 to 3 only: report whether the release carries both files; upload nothing")
    parser.add_argument("--lock", help="with --check: take the pin from this local lock file, which must name the "
                                       "same archive as the lock at the release's commit")
    return parser


def main(argv=None, gh=None, open_url=None, sleep=None, out=None, clock=None):
    out = sys.stdout if out is None else out
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    if not TAG_RE.fullmatch(args.release):
        print("usage error: --release must be a tag like v3.7.1", file=sys.stderr)
        return 2
    if args.lock and not args.check:
        print("usage error: --lock is only for --check; uploads always read the lock at the release's commit",
              file=sys.stderr)
        return 2
    if not args.out.strip():
        print("usage error: --out must name a new folder", file=sys.stderr)
        return 2
    args.out = os.path.abspath(args.out)
    try:
        os.makedirs(args.out)
    except FileExistsError:
        print("refused: %s already exists; give a new folder" % one_line(args.out), file=sys.stderr)
        return 1
    except OSError as err:
        print("refused: cannot create %s: %s" % (one_line(args.out), one_line(err.strerror or err)), file=sys.stderr)
        return 1

    def say(line):
        print(one_line(line), file=out)

    record = {"schema_version": SCHEMA_VERSION, "repository": REPOSITORY, "release": args.release,
              "mode": "check" if args.check else "attach", "outcome": None}
    status = 1
    try:
        status = run(args, default_gh_runner if gh is None else gh, default_open_url if open_url is None else open_url,
                     time.sleep if sleep is None else sleep, record, say, time.monotonic if clock is None else clock)
    except Refused as err:
        record["outcome"] = "refused"
        record["reason"] = one_line(err)
        record["details"] = [one_line(detail) for detail in err.details]
        print("refused: %s" % one_line(err), file=sys.stderr)
        for detail in err.details:
            print("  - %s" % one_line(detail), file=sys.stderr)
    except OSError as err:
        record["outcome"] = "refused"
        record["reason"] = one_line(err)
        print("refused: %s" % one_line(err), file=sys.stderr)
    except Exception as err:  # noqa: BLE001 - last resort: the type only, never its text
        status = 1
        record["outcome"] = "error"
        record["error_type"] = type(err).__name__
        print("error: unexpected %s; nothing more was done" % type(err).__name__, file=sys.stderr)
    record["finished_at"] = utc_now()
    try:
        with open(os.path.join(args.out, RECORD_NAME), "w", encoding="utf-8") as handle:
            json.dump(record, handle, indent=2, sort_keys=True)
            handle.write("\n")
    except OSError as err:
        print("refused: cannot write the record: %s" % one_line(err), file=sys.stderr)
        return 1
    return status


if __name__ == "__main__":
    sys.exit(main())
