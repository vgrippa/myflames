#!/usr/bin/env python3
"""Submit a verified Windows Store package to Microsoft Partner Center.

Validates the GitHub release, tag and commit metadata through gh, reuses
scripts/fetch_store_package.py to download and verify the unsigned Store
package, converts the release notes to Store plain text, and drives the
Microsoft Store submission REST API and Azure Blob Storage REST API using
only the Python standard library.

    python3 scripts/store_submit.py submit --commit <40 hex> --version X.Y.Z \\
        --out <new folder> [--publish-mode manual|immediate] \\
        [--replace-pending] [--dry-run]
    python3 scripts/store_submit.py status --out <new folder>

Exit 0 on success, 1 when refused or failed, 2 for a usage error.
"""
import argparse
import base64
import copy
from dataclasses import dataclass
from datetime import datetime, timezone
import email.utils
import hashlib
import http.client
import importlib.util
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile


def _load_fetch_store_package():
    """Load sibling scripts/fetch_store_package.py without altering sys.path."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fetch_store_package.py")
    spec = importlib.util.spec_from_file_location("fetch_store_package", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load fetch_store_package.py from %s" % path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fetch_store_package = _load_fetch_store_package()

REPOSITORY = fetch_store_package.REPOSITORY
WORKFLOW_FILE = fetch_store_package.WORKFLOW_FILE
ARTIFACT = fetch_store_package.ARTIFACT

# Artifact the store-wack job of windows-desktop.yml uploads (report at its root).
WACK_ARTIFACT = "windows-store-wack-report"
WACK_REPORT_FILE = "wack-report.xml"
WACK_ACCEPTED_RESULTS = ("PASS", "WARNING")
MAX_WACK_REPORT_BYTES = 32 * 1024 * 1024
CERTIFICATION_REPORT_NOTE = "certification report available in Partner Center"

# Store ID from Partner Center for myflames.
STORE_APP_ID = "9NS0NZGL63LF"

# Source: https://learn.microsoft.com/en-us/windows/uwp/monetize/create-and-manage-submissions-using-windows-store-services
TOKEN_HOST = "login.microsoftonline.com"
TOKEN_PATH_TEMPLATE = "/%s/oauth2/token"
TOKEN_RESOURCE = "https://manage.devcenter.microsoft.com"

# Source: https://learn.microsoft.com/en-us/windows/uwp/monetize/manage-app-submissions
STORE_API_HOST = "manage.devcenter.microsoft.com"
STORE_API_BASE = "https://manage.devcenter.microsoft.com/v1.0/my/"

# Source: https://learn.microsoft.com/en-us/windows/uwp/monetize/manage-app-submissions
PUBLISH_MODES = {
    "manual": "Manual",
    "immediate": "Immediate",
}

# Source: https://learn.microsoft.com/en-us/windows/apps/publish/publish-your-app/msix/add-and-edit-store-listing-info
MAX_RELEASE_NOTES_CHARS = 1500
# The Markdown source is converted only up to this size (fails closed on huge input).
MAX_RELEASE_NOTES_SOURCE_CHARS = 200000

# Source: https://learn.microsoft.com/en-us/windows/uwp/monetize/update-an-app-submission
CERTIFICATION_NOTES_FIELD = "notesForCertification"
CERTIFICATION_NOTES_REPO_PATH = "apps/desktop/store/notes-for-certification.txt"

# Source: https://learn.microsoft.com/en-us/windows/uwp/monetize/manage-app-submissions
FILE_STATUS_PENDING_DELETE = "PendingDelete"
FILE_STATUS_PENDING_UPLOAD = "PendingUpload"
PACKAGE_DEFAULTS = {
    "minimumDirectXVersion": "None",
    "minimumSystemRam": "None",
}

# Source: https://learn.microsoft.com/en-us/windows/uwp/monetize/get-status-for-an-app-submission
STATUS_COMMIT_STARTED = "CommitStarted"
CLEANUP_NONE_COMMIT_SENT = "none (commit sent)"
ACCEPTED_SUBMISSION_STATUSES = frozenset((
    "PreProcessing",
    "Certification",
    "Release",
    "PendingPublication",
    "Publishing",
    "Published",
))
# Statuses that show a commit request reached the Store (CommitStarted or later).
COMMIT_REACHED_STATUSES = ACCEPTED_SUBMISSION_STATUSES | frozenset((
    STATUS_COMMIT_STARTED,
    "CommitFailed",
    "PreProcessingFailed",
    "CertificationFailed",
    "ReleaseFailed",
    "PublishFailed",
))

# Source: https://learn.microsoft.com/en-us/rest/api/storageservices/put-block
# Source: https://learn.microsoft.com/en-us/rest/api/storageservices/put-block-list
AZURE_STORAGE_VERSION = "2019-12-12"
UPLOAD_BLOCK_SIZE = 4 * 1024 * 1024
MAX_BLOB_BLOCKS = 50000
BLOB_HOST_SUFFIX = ".blob.core.windows.net"

HTTP_TIMEOUT_SECONDS = 60
HTTP_MAX_RETRIES = 3
POLL_INTERVAL_SECONDS = 30
POLL_TIMEOUT_SECONDS = 20 * 60

ENV_TENANT_ID = "MYFLAMES_STORE_TENANT_ID"
ENV_CLIENT_ID = "MYFLAMES_STORE_CLIENT_ID"
ENV_CLIENT_SECRET = "MYFLAMES_STORE_CLIENT_SECRET"

_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
_VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_PKG_VERSION_RE = re.compile(r"[0-9]+(?:\.[0-9]+){3}")
_GUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_SAFE_ID_RE = re.compile(r"[A-Za-z0-9_-]+")
_BLOB_HOST_RE = re.compile(r"[a-z0-9][a-z0-9.-]*\.blob\.core\.windows\.net")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_ACCESS_TOKEN_RE = re.compile(r"[A-Za-z0-9._~+/=-]+")
_HEADING_RE = re.compile(r"#{1,6}(?=\s)")


class Refused(Exception):
    """Submission refused or failed; message is one line, details hold Store codes."""

    def __init__(self, message, details=()):
        super().__init__(message)
        self.details = list(details)


class TransportError(Exception):
    """Connection-level error from the HTTP transport seam."""


class RequestLost(Refused):
    """A non-idempotent request got no usable answer (transport error or 5xx)."""


@dataclass(frozen=True)
class HttpResponse:
    """Single HTTP response returned by a transport callable."""

    status: int
    headers: dict
    body: bytes


class Redactor:
    """Scrub credentials, tokens and SAS URLs from messages and files."""

    def __init__(self):
        self._secrets = set()

    def add(self, value):
        if not value:
            return
        text = str(value)
        if not text:
            return
        self._secrets.add(text)
        for variant in (
            urllib.parse.quote(text, safe=""),
            urllib.parse.quote_plus(text),
            json.dumps(text)[1:-1],
        ):
            if variant:
                self._secrets.add(variant)

    def add_identifier(self, value):
        """Add an identifier (client ID, tenant ID) in its given, lower and upper case."""
        if not value:
            return
        text = str(value)
        for variant in (text, text.lower(), text.upper()):
            self.add(variant)

    def add_sas_url(self, url):
        if not isinstance(url, str) or not url:
            return
        self.add(url)
        # Plain string splitting: a link urlsplit cannot parse is still redacted.
        query = url.split("#", 1)[0].partition("?")[2]
        if query:
            self.add(query)
            for item in query.split("&"):
                key, sep, raw_val = item.partition("=")
                if sep and urllib.parse.unquote(key).lower() == "sig" and raw_val:
                    # Raw, percent-decoded and "+"-as-space forms of the signature.
                    self.add(raw_val)
                    self.add(urllib.parse.unquote(raw_val))
                    self.add(urllib.parse.unquote_plus(raw_val))

    def scrub(self, text):
        result = str(text)
        for secret in sorted(self._secrets, key=len, reverse=True):
            result = result.replace(secret, "[REDACTED]")
        return result

    def scrub_json(self, value):
        if isinstance(value, str):
            return self.scrub(value)
        if isinstance(value, list):
            return [self.scrub_json(item) for item in value]
        if isinstance(value, dict):
            return {self.scrub(str(k)): self.scrub_json(v) for k, v in value.items()}
        return value


def sanitize_line(text):
    """Collapse control characters and newlines into single spaces."""
    return " ".join(_CONTROL_RE.sub(" ", str(text)).split())


def utc_now_iso():
    """Current UTC timestamp in RFC 3339 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_upload_url(url):
    """Verify fileUploadUrl is HTTPS on a host ending in .blob.core.windows.net."""
    if not isinstance(url, str) or not url or _CONTROL_RE.search(url) or any(ch.isspace() for ch in url):
        raise Refused("fileUploadUrl is missing or malformed")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https":
        raise Refused("fileUploadUrl must use https")
    if parts.username is not None or parts.password is not None:
        raise Refused("fileUploadUrl must not contain userinfo")
    if parts.fragment:
        raise Refused("fileUploadUrl must not contain a fragment")
    try:
        port = parts.port
    except ValueError:
        raise Refused("fileUploadUrl has an invalid port") from None
    if port is not None and port != 443:
        raise Refused("fileUploadUrl must use the default HTTPS port")
    host = (parts.hostname or "").lower()
    if not host or ".." in host or not _BLOB_HOST_RE.fullmatch(host):
        raise Refused("fileUploadUrl host must end in %s" % BLOB_HOST_SUFFIX)
    if not parts.path or parts.path == "/":
        raise Refused("fileUploadUrl must include a blob path")
    return parts


def append_query(url, extra_query):
    """Append query parameters keeping the given URL (and its SAS query) byte for byte."""
    base = url.split("#", 1)[0]
    _, sep, query = base.partition("?")
    if not sep:
        return base + "?" + extra_query
    if not query or query.endswith("&"):
        return base + extra_query
    return base + "&" + extra_query


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all HTTP 3xx redirects rather than following them."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise Refused("HTTP redirect (%d) refused" % code)

    def http_error_302(self, req, fp, code, msg, headers):
        if fp is not None:
            try:
                fp.close()
            except OSError:
                pass
        raise Refused("HTTP redirect (%d) refused" % code)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


class UrllibTransport:
    """Default HTTPS-only, no-redirect transport backed by urllib."""

    def __init__(self, ssl_context=None):
        context = ssl_context if ssl_context is not None else ssl.create_default_context()
        opener = urllib.request.OpenerDirector()
        for handler in (
            urllib.request.UnknownHandler(),
            urllib.request.HTTPSHandler(context=context),
            _NoRedirectHandler(),
            urllib.request.HTTPDefaultErrorHandler(),
            urllib.request.HTTPErrorProcessor(),
        ):
            opener.add_handler(handler)
        self._opener = opener

    def __call__(self, method, url, headers, body, timeout):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "https":
            raise Refused("non-HTTPS request refused")
        req = urllib.request.Request(url=url, data=body, headers=dict(headers), method=method)
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                resp_headers = dict(resp.headers.items()) if resp.headers else {}
                return HttpResponse(status=resp.status, headers=resp_headers, body=resp.read())
        except Refused:
            raise
        except urllib.error.HTTPError as err:
            try:
                if 300 <= err.code < 400:
                    raise Refused("HTTP redirect (%d) refused" % err.code) from None
                resp_headers = dict(err.headers.items()) if err.headers else {}
                try:
                    err_body = err.read()
                except http.client.HTTPException as read_err:
                    raise TransportError("%s: %s" % (type(read_err).__name__, read_err)) from read_err
                except (urllib.error.URLError, TimeoutError, OSError) as read_err:
                    raise TransportError(str(read_err)) from read_err
                return HttpResponse(status=err.code, headers=resp_headers, body=err_body)
            finally:
                err.close()
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            raise TransportError(str(err)) from err
        except http.client.HTTPException as err:
            # IncompleteRead, BadStatusLine, LineTooLong: the connection broke mid-answer.
            raise TransportError("%s: %s" % (type(err).__name__, err)) from err


def _retry_delay(attempt, headers):
    """Compute retry backoff in seconds, honoring numeric Retry-After when valid."""
    if headers:
        for key, value in headers.items():
            if key.lower() == "retry-after":
                text = str(value).strip()
                if re.fullmatch(r"[0-9]{1,6}", text):
                    return min(max(int(text), 1), 60)
                break
    return float(1 << attempt)


class HttpClient:
    """Enforce HTTPS, host isolation, header boundaries, no redirects, and retries."""

    def __init__(self, transport, redactor, sleep=time.sleep, timeout=HTTP_TIMEOUT_SECONDS, max_retries=HTTP_MAX_RETRIES):
        self._transport = transport
        self._redactor = redactor
        self._sleep = sleep
        self._timeout = timeout
        self._max_retries = max_retries

    def request(self, method, url, *, host_kind, headers=None, body=None, retry=True):
        """Send one request with host/header enforcement and bounded retries.

        retry=False is for non-idempotent requests (create, commit): one attempt
        only; a transport error raises RequestLost and a 5xx is returned as is.
        """
        if not isinstance(url, str) or not url or _CONTROL_RE.search(url) or any(ch.isspace() for ch in url):
            raise Refused("malformed request URL")
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "https":
            raise Refused("HTTPS is required for all requests")
        if parts.username is not None or parts.password is not None:
            raise Refused("URL must not contain userinfo")
        host = (parts.hostname or "").lower()

        req_headers = dict(headers or {})
        has_auth = any(k.lower() == "authorization" for k in req_headers)

        if host_kind == "token":
            if host != TOKEN_HOST:
                raise Refused("token request must target %s" % TOKEN_HOST)
            if has_auth:
                raise Refused("Authorization header must not be sent to the token host")
        elif host_kind == "api":
            if host != STORE_API_HOST:
                raise Refused("Store API request must target %s" % STORE_API_HOST)
        elif host_kind == "blob":
            validate_upload_url(url)
            if has_auth:
                raise Refused("Authorization header must not be sent to the blob host")
        else:
            raise Refused("unknown host kind %r" % (host_kind,))

        if has_auth and host != STORE_API_HOST:
            raise Refused("Authorization header is allowed only for %s" % STORE_API_HOST)

        last_error = None
        attempts = self._max_retries + 1 if retry else 1
        for attempt in range(attempts):
            try:
                response = self._transport(method, url, req_headers, body, self._timeout)
            except Refused:
                raise
            except (TransportError, urllib.error.URLError, TimeoutError, OSError) as err:
                last_error = self._redactor.scrub(str(err))
                if not retry:
                    raise RequestLost(
                        "%s %s got no answer: %s" % (method, host, sanitize_line(last_error))
                    ) from None
                if attempt < self._max_retries:
                    self._sleep(_retry_delay(attempt, None))
                    continue
                raise Refused(
                    "%s %s failed after %d retries: %s"
                    % (method, host, self._max_retries, sanitize_line(last_error))
                ) from None

            if 300 <= response.status < 400:
                raise Refused("HTTP redirect (%d) refused" % response.status)

            if response.status == 429 or 500 <= response.status < 600:
                if retry and attempt < self._max_retries:
                    self._sleep(_retry_delay(attempt, response.headers))
                    continue
            return response

        raise Refused("%s %s failed: %s" % (method, host, sanitize_line(last_error or "unknown error")))


def _gh_environment():
    """os.environ without any MYFLAMES_STORE_* variable (gh never needs Store secrets)."""
    return {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith("MYFLAMES_STORE_")
    }


def default_gh_runner(args):
    """Run gh with args and return CompletedProcess without raising on non-zero exit."""
    return subprocess.run(
        ["gh", *args], check=False, capture_output=True, text=True, env=_gh_environment()
    )


def _is_gh_not_found(proc):
    """Return True when a gh api call failed specifically with HTTP 404."""
    stderr = proc.stderr or ""
    if "HTTP 404" in stderr or "404 Not Found" in stderr:
        return True
    try:
        payload = json.loads(proc.stdout or "")
    except ValueError:
        return False
    if isinstance(payload, dict):
        if str(payload.get("status", "")) == "404":
            return True
        if payload.get("message") == "Not Found":
            return True
    return False


def _gh_api_json(gh_runner, endpoint, *, allow_not_found=False):
    """Run `gh api <endpoint>` and parse its JSON stdout."""
    try:
        proc = gh_runner(["api", endpoint])
    except OSError as err:
        raise Refused("cannot run gh: %s" % (err.strerror or err)) from None
    if proc.returncode != 0:
        if allow_not_found and _is_gh_not_found(proc):
            return None
        reason = sanitize_line((proc.stderr or proc.stdout or "").strip())[:300]
        raise Refused("gh api %s failed: %s" % (endpoint, reason or "exit %d" % proc.returncode))
    try:
        return json.loads(proc.stdout)
    except ValueError as err:
        raise Refused("gh api %s returned invalid JSON: %s" % (endpoint, err)) from None


def _gh_file_text(gh_runner, repo_path, commit, *, optional=False):
    """Fetch a UTF-8 file from REPOSITORY at commit through GitHub's contents API."""
    endpoint = "repos/%s/contents/%s?ref=%s" % (REPOSITORY, repo_path, commit)
    data = _gh_api_json(gh_runner, endpoint, allow_not_found=optional)
    if data is None:
        return None
    if not isinstance(data, dict) or data.get("type") != "file" or data.get("encoding") != "base64":
        raise Refused("unexpected GitHub contents response for %s at %s" % (repo_path, commit))
    try:
        raw = base64.b64decode(data["content"])
        return raw.decode("utf-8")
    except (KeyError, ValueError, UnicodeDecodeError) as err:
        raise Refused("cannot decode %s at %s: %s" % (repo_path, commit, err)) from None


def verify_github_release(gh_runner, commit, version):
    """Verify release v<version>, its tag commit, and apps/desktop/package.json."""
    tag = "v%s" % version
    release = _gh_api_json(gh_runner, "repos/%s/releases/tags/%s" % (REPOSITORY, tag))
    if not isinstance(release, dict) or release.get("tag_name") != tag:
        raise Refused("GitHub release %s not found" % tag)
    if release.get("draft"):
        raise Refused("GitHub release %s is a draft" % tag)
    if release.get("prerelease"):
        raise Refused("GitHub release %s is a prerelease" % tag)

    ref_data = _gh_api_json(gh_runner, "repos/%s/git/ref/tags/%s" % (REPOSITORY, tag))
    if not isinstance(ref_data, dict) or ref_data.get("ref") != "refs/tags/%s" % tag:
        raise Refused("tag %s not found in %s" % (tag, REPOSITORY))
    obj = ref_data.get("object")
    if not isinstance(obj, dict):
        raise Refused("tag %s returned no git object" % tag)
    hops = 0
    while obj.get("type") == "tag":
        hops += 1
        if hops > 5:
            raise Refused("tag %s has too many tag indirections" % tag)
        tag_sha = obj.get("sha")
        if not isinstance(tag_sha, str) or not _COMMIT_RE.fullmatch(tag_sha):
            raise Refused("annotated tag %s has invalid object SHA" % tag)
        tag_data = _gh_api_json(gh_runner, "repos/%s/git/tags/%s" % (REPOSITORY, tag_sha))
        obj = tag_data.get("object") if isinstance(tag_data, dict) else None
        if not isinstance(obj, dict):
            raise Refused("annotated tag %s returned no target object" % tag)
    if obj.get("type") != "commit":
        raise Refused("tag %s does not point to a commit (type=%r)" % (tag, obj.get("type")))
    resolved = obj.get("sha")
    if resolved != commit:
        raise Refused("tag %s resolves to %s, expected %s" % (tag, resolved, commit))

    # A run with head_branch "master" can come from a tag named master: require the
    # commit to be an ancestor of (or equal to) refs/heads/master itself.
    try:
        fetch_store_package.check_on_master(lambda endpoint: _gh_api_json(gh_runner, endpoint), commit)
    except fetch_store_package.Refused as err:
        raise Refused(str(err)) from None

    pkg_text = _gh_file_text(gh_runner, "apps/desktop/package.json", commit)
    try:
        pkg_json = json.loads(pkg_text)
    except ValueError as err:
        raise Refused("apps/desktop/package.json at %s is not valid JSON: %s" % (commit, err)) from None
    pkg_version = pkg_json.get("version") if isinstance(pkg_json, dict) else None
    if pkg_version != version:
        raise Refused(
            "apps/desktop/package.json at %s has version %r, expected %r"
            % (commit, pkg_version, version)
        )
    return {
        "tag_name": tag,
        "html_url": release.get("html_url", "https://github.com/%s/releases/tag/%s" % (REPOSITORY, tag)),
        "draft": False,
        "prerelease": False,
    }


def _parse_wack_report(path, again):
    """Parse wack-report.xml and return (OVERALL_RESULT, names of FAIL tests)."""
    if os.path.getsize(path) > MAX_WACK_REPORT_BYTES:
        raise Refused("%s is larger than %d bytes; %s" % (WACK_REPORT_FILE, MAX_WACK_REPORT_BYTES, again))
    with open(path, "rb") as handle:
        data = handle.read()
    # Refuse DTDs and entity declarations in any byte encoding (UTF-16 included).
    probe = data.replace(b"\x00", b"").lower()
    if b"<!doctype" in probe or b"<!entity" in probe:
        raise Refused("%s declares a DOCTYPE or entities; refused" % WACK_REPORT_FILE)
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, LookupError, ValueError) as err:
        raise Refused(
            "%s is not readable XML (%s); %s" % (WACK_REPORT_FILE, sanitize_line(type(err).__name__), again)
        ) from None
    if root.tag != "REPORT":
        raise Refused("%s has root element %r, expected REPORT; %s" % (WACK_REPORT_FILE, sanitize_line(root.tag)[:80], again))
    overall = root.get("OVERALL_RESULT")
    failed = []
    for test in root.iter("TEST"):
        result_node = test.find("RESULT")
        if result_node is not None:
            result = "".join(result_node.itertext())
        else:
            result = test.get("RESULT") or ""
        if result.strip() == "FAIL":
            failed.append(sanitize_line(test.get("NAME") or test.get("INDEX") or "unnamed test")[:200])
    return overall, failed


def _wack_package_digest(wack_dir, version, again):
    """The package SHA-256 the store-wack job recorded beside its report."""
    name = "myflames-%s-windows-x64-store.appx" % version
    path = os.path.join(wack_dir, name + ".sha256")
    if os.path.islink(path) or not os.path.isfile(path) or os.path.getsize(path) > 4096:
        raise Refused("artifact %s does not name the package WACK tested (%s.sha256 missing); %s"
                      % (WACK_ARTIFACT, name, again))
    with open(path, "rb") as handle:
        text = handle.read().decode("ascii", "replace")
    match = re.fullmatch(r"([0-9a-f]{64})  %s\r?\n?" % re.escape(name), text)
    if not match:
        raise Refused("%s.sha256 in artifact %s is malformed; %s" % (name, WACK_ARTIFACT, again))
    return match.group(1)


def check_wack_report(gh_runner, run_id, wack_dir, version):
    """Download the run's WACK report artifact and refuse unless OVERALL_RESULT is PASS or WARNING."""
    again = "run store-wack again for run %d" % run_id
    os.makedirs(wack_dir, exist_ok=False)
    try:
        proc = gh_runner(["run", "download", str(run_id), "-R", REPOSITORY, "-n", WACK_ARTIFACT, "-D", wack_dir])
    except OSError as err:
        raise Refused("cannot run gh: %s" % (err.strerror or err)) from None
    if proc.returncode != 0:
        reason = sanitize_line((proc.stderr or proc.stdout or "").strip())[:300]
        raise Refused(
            "artifact %s of run %d could not be downloaded (%s); %s"
            % (WACK_ARTIFACT, run_id, reason or "exit %d" % proc.returncode, again)
        )
    path = os.path.join(wack_dir, WACK_REPORT_FILE)
    if os.path.islink(path) or not os.path.isfile(path):
        raise Refused("artifact %s of run %d has no %s; %s" % (WACK_ARTIFACT, run_id, WACK_REPORT_FILE, again))
    overall, failed = _parse_wack_report(path, again)
    if overall not in WACK_ACCEPTED_RESULTS:
        shown = sanitize_line(overall)[:40] if overall is not None else "missing"
        raise Refused(
            "WACK OVERALL_RESULT of run %d is %s, expected PASS or WARNING%s"
            % (run_id, shown, ("; failed tests: %s" % ", ".join(failed)) if failed else "")
        )
    package_sha256 = _wack_package_digest(wack_dir, version, again)
    return {"run_id": run_id, "overall_result": overall, "failed_tests": failed, "package_sha256": package_sha256}


def fetch_and_check_package(gh_runner, commit, version, out_dir):
    """Reuse fetch_store_package to select, download and verify the Store package.

    The WACK report of the same run must say PASS or WARNING first.
    """
    runs_endpoint = (
        "repos/%s/actions/workflows/%s/runs?head_sha=%s&event=push&branch=master&per_page=100"
        % (REPOSITORY, WORKFLOW_FILE, commit)
    )
    runs_data = _gh_api_json(gh_runner, runs_endpoint)
    runs = runs_data.get("workflow_runs") if isinstance(runs_data, dict) else None
    if not isinstance(runs, list):
        raise Refused("unexpected workflow_runs response for %s" % commit)
    try:
        run = fetch_store_package.select_run(runs, commit)
    except fetch_store_package.Refused as err:
        raise Refused(str(err)) from None

    run_id = run.get("id")
    if not isinstance(run_id, int) or run_id <= 0:
        raise Refused("selected workflow run has invalid id %r" % (run_id,))

    os.makedirs(out_dir, exist_ok=False)
    pkg_dir = os.path.join(out_dir, "package")
    wack_dir = os.path.join(out_dir, "wack")
    try:
        wack = check_wack_report(gh_runner, run_id, wack_dir, version)
        os.makedirs(pkg_dir, exist_ok=False)
        try:
            proc = gh_runner(["run", "download", str(run_id), "-R", REPOSITORY, "-n", ARTIFACT, "-D", pkg_dir])
        except OSError as err:
            raise Refused("cannot run gh: %s" % (err.strerror or err)) from None
        if proc.returncode != 0:
            reason = sanitize_line((proc.stderr or proc.stdout or "").strip())[:300]
            raise Refused("gh run download %s failed: %s" % (run_id, reason or "exit %d" % proc.returncode))
        try:
            package_path, digest = fetch_store_package.check_package(pkg_dir, version)
        except fetch_store_package.Refused as err:
            raise Refused(str(err)) from None
        if wack["package_sha256"] != digest:
            raise Refused(
                "the WACK report of run %d tested another package (sha256 %s, downloaded %s); run store-wack again"
                % (run_id, wack["package_sha256"][:16], digest[:16])
            )
    except Exception:
        shutil.rmtree(pkg_dir, ignore_errors=True)
        shutil.rmtree(wack_dir, ignore_errors=True)
        try:
            os.rmdir(out_dir)
        except OSError:
            pass
        raise
    return package_path, digest, run_id, wack


def _strip_inline_markdown(text):
    """Convert inline Markdown links, code spans and emphasis to plain text."""
    # Images and links: keep only the visible text.
    text = re.sub(r"!?\[([^\]]+)\]\((?:[^()\n]|\([^()\n]*\))+\)", r"\1", text)
    # Reference links: [text][id] -> text.
    text = re.sub(r"!?\[([^\]]+)\]\[[^\]]*\]", r"\1", text)
    # Inline code spans.
    text = re.sub(r"``([^`\n]+)``", r"\1", text)
    text = re.sub(r"`([^`\n]+)`", r"\1", text)
    # Strikethrough.
    text = re.sub(r"~~([^~\n]+)~~", r"\1", text)
    # Asterisk emphasis.
    text = re.sub(r"\*\*\*([^\*\n]+)\*\*\*", r"\1", text)
    text = re.sub(r"\*\*([^\*\n]+)\*\*", r"\1", text)
    text = re.sub(r"\*([^\*\s][^\*\n]*?[^\*\s]|[^\*\s])\*", r"\1", text)
    # Underscore emphasis only at non-word boundaries so snake_case stays intact.
    text = re.sub(r"(?<!\w)___([^_\n]+)___(?!\w)", r"\1", text)
    text = re.sub(r"(?<!\w)__([^_\n]+)__(?!\w)", r"\1", text)
    text = re.sub(r"(?<!\w)_([^_\s][^_\n]*?[^_\s]|[^_\s])_(?!\w)", r"\1", text)
    return text


def format_release_notes(markdown_text, version, limit=MAX_RELEASE_NOTES_CHARS):
    """Convert release notes Markdown to plain text within the Store character limit."""
    footer = "Full release notes: https://github.com/%s/releases/tag/v%s" % (REPOSITORY, version)
    if len(footer) > limit:
        raise Refused("release notes footer exceeds Store limit of %d characters" % limit)

    raw_lines = markdown_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    plain_lines = []
    for raw in raw_lines:
        stripped = raw.strip()
        if not stripped:
            if plain_lines and plain_lines[-1] != "":
                plain_lines.append("")
            continue
        if stripped.startswith("```"):
            continue
        if re.fullmatch(r"[-*_]{3,}", stripped):
            if plain_lines and plain_lines[-1] != "":
                plain_lines.append("")
            continue
        # Drop link reference definitions like [id]: https://...
        if re.match(r"^\[[^\]]+\]:\s+\S+", stripped):
            continue
        # Strip blockquote prefixes.
        line = re.sub(r"^\s*(?:>\s*)+", "", raw)
        # Drop heading markers (str methods keep this linear on long runs of spaces).
        lead = line.lstrip()
        heading = _HEADING_RE.match(lead)
        if heading:
            content = lead[heading.end():].strip().rstrip("#").rstrip()
            clean = _strip_inline_markdown(content).strip()
            if clean:
                plain_lines.append(clean)
            continue
        # Normalize bullets to "- ".
        bullet = re.match(r"^\s*[-*+]\s+(.*)$", line)
        if bullet:
            clean = _strip_inline_markdown(bullet.group(1)).strip()
            if clean:
                plain_lines.append("- " + clean)
            continue
        # Continuation line for an indented wrapped bullet.
        if plain_lines and plain_lines[-1].startswith("- ") and raw[:1].isspace():
            clean = _strip_inline_markdown(stripped)
            if clean:
                plain_lines[-1] = plain_lines[-1] + " " + clean
            continue
        clean = _strip_inline_markdown(stripped)
        if clean:
            plain_lines.append(clean)

    while plain_lines and plain_lines[-1] == "":
        plain_lines.pop()

    if not plain_lines:
        return footer

    full_body = "\n".join(plain_lines)
    if len(full_body) + 2 + len(footer) <= limit:
        return full_body + "\n\n" + footer

    budget = limit - 2 - len(footer)
    if budget <= 0:
        return footer

    kept = []
    for line in plain_lines:
        candidate = "\n".join(kept + [line])
        if len(candidate) > budget:
            break
        kept.append(line)

    while kept and kept[-1] == "":
        kept.pop()

    # Cut cleanly at the last complete bullet when any bullet fits.
    last_bullet = -1
    for idx, line in enumerate(kept):
        if line.startswith("- "):
            last_bullet = idx
    if last_bullet >= 0:
        kept = kept[: last_bullet + 1]

    while kept and kept[-1] == "":
        kept.pop()

    if kept:
        body = "\n".join(kept)
    else:
        first = plain_lines[0]
        if len(first) <= budget:
            body = first
        else:
            sliced = first[:budget]
            if " " in sliced:
                sliced = sliced.rsplit(" ", 1)[0]
            body = sliced.rstrip()

    return (body + "\n\n" + footer) if body else footer


def _read_store_credentials(env, redactor):
    """Read and validate Store credentials strictly from environment variables."""
    tenant_id = (env.get(ENV_TENANT_ID) or "").strip()
    client_id = (env.get(ENV_CLIENT_ID) or "").strip()
    client_secret = (env.get(ENV_CLIENT_SECRET) or "").strip()
    redactor.add(client_secret)
    redactor.add_identifier(client_id)
    redactor.add_identifier(tenant_id)
    missing = [
        name
        for name, value in (
            (ENV_TENANT_ID, tenant_id),
            (ENV_CLIENT_ID, client_id),
            (ENV_CLIENT_SECRET, client_secret),
        )
        if not value
    ]
    if missing:
        raise Refused("missing required Store environment variables: %s" % ", ".join(missing))
    if not _GUID_RE.fullmatch(tenant_id):
        raise Refused("%s must be a valid GUID" % ENV_TENANT_ID)
    return tenant_id, client_id, client_secret


def _extract_error_details(body_bytes, redactor):
    """Extract Store error codes/details from a JSON or text error body."""
    text = body_bytes.decode("utf-8", "replace").strip() if body_bytes else ""
    if not text:
        return "", []
    details = []
    summary = ""
    try:
        payload = json.loads(text)
    except ValueError:
        return sanitize_line(redactor.scrub(text))[:400], []
    if isinstance(payload, dict):
        if payload.get("error") or payload.get("error_description"):
            parts = []
            if payload.get("error"):
                parts.append(str(payload["error"]))
            if payload.get("error_description"):
                parts.append(str(payload["error_description"]))
            summary = sanitize_line(redactor.scrub(": ".join(parts)))[:400]
        elif payload.get("code") or payload.get("message"):
            code = sanitize_line(redactor.scrub(str(payload.get("code", ""))))
            msg = sanitize_line(redactor.scrub(str(payload.get("message", ""))))
            if code and msg:
                summary = "%s: %s" % (code, msg)
                details.append("%s: %s" % (code, msg))
            elif code:
                summary = code
                details.append(code)
            else:
                summary = msg[:400]
        status_details = payload.get("statusDetails")
        if isinstance(status_details, dict):
            for entry in status_details.get("errors") or []:
                if isinstance(entry, dict):
                    code = sanitize_line(redactor.scrub(str(entry.get("code", ""))))
                    detail = sanitize_line(redactor.scrub(str(entry.get("details", ""))))
                    line = ("%s: %s" % (code, detail)) if (code and detail) else (code or detail)
                    if line:
                        details.append(line)
        if not summary:
            summary = sanitize_line(redactor.scrub(text))[:400]
    else:
        summary = sanitize_line(redactor.scrub(text))[:400]
    return summary, details


def request_access_token(client, tenant_id, client_id, client_secret, redactor):
    """Obtain an Azure AD OAuth 2.0 client-credentials bearer token."""
    url = "https://%s%s" % (TOKEN_HOST, TOKEN_PATH_TEMPLATE % tenant_id)
    form = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "client_id": client_id,
        "client_secret": client_secret,
        "resource": TOKEN_RESOURCE,
    }).encode("utf-8")
    resp = client.request(
        "POST",
        url,
        host_kind="token",
        headers={
            "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
            "Content-Length": str(len(form)),
        },
        body=form,
    )
    if not (200 <= resp.status < 300):
        summary, details = _extract_error_details(resp.body, redactor)
        raise Refused(
            "token request failed (HTTP %d): %s" % (resp.status, summary or "no details"),
            details=details,
        )
    try:
        payload = json.loads(resp.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as err:
        raise Refused("token endpoint returned invalid JSON: %s" % err) from None
    token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token:
        raise Refused("token endpoint response did not include access_token")
    redactor.add(token)
    if not _ACCESS_TOKEN_RE.fullmatch(token):
        raise Refused("token endpoint returned a malformed access_token")
    return token


def _store_api_request(
    client, token, redactor, method, relative_path, json_body=None, *, retry=True, allow_not_found=False
):
    """Send a JSON request to the Microsoft Store submission API.

    retry=False (create, commit) makes one attempt and raises RequestLost on a
    transport error, 5xx, or unreadable/non-object 2xx JSON body;
    allow_not_found returns None on 404.
    """
    url = STORE_API_BASE + relative_path.lstrip("/")
    headers = {
        "Authorization": "Bearer %s" % token,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    body = None
    if json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        headers["Content-Length"] = str(len(body))
    elif method in ("POST", "PUT"):
        body = b""
        headers["Content-Length"] = "0"

    resp = client.request(method, url, host_kind="api", headers=headers, body=body, retry=retry)
    if allow_not_found and resp.status == 404:
        return None
    if not (200 <= resp.status < 300):
        summary, details = _extract_error_details(resp.body, redactor)
        message = "Store API %s %s failed (HTTP %d): %s" % (
            method, relative_path, resp.status, summary or "no details"
        )
        if not retry and 500 <= resp.status < 600:
            raise RequestLost(message, details=details)
        raise Refused(message, details=details)
    if not resp.body or not resp.body.strip():
        if not retry:
            raise RequestLost(
                "Store API %s %s returned an empty body (HTTP %d)" % (method, relative_path, resp.status)
            )
        return None
    try:
        payload = json.loads(resp.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as err:
        message = "Store API %s %s returned invalid JSON: %s" % (method, relative_path, err)
        if not retry:
            raise RequestLost(message) from None
        raise Refused(message) from None
    if not retry and not isinstance(payload, dict):
        raise RequestLost("Store API %s %s returned a non-object JSON body" % (method, relative_path))
    return payload


def _require_en_us_base_listing(submission, label):
    """Refuse unless submission has listings["en-us"].baseListing (the edit sets its releaseNotes)."""
    listings = submission.get("listings") if isinstance(submission, dict) else None
    en_us = listings.get("en-us") if isinstance(listings, dict) else None
    if not isinstance(en_us, dict) or not isinstance(en_us.get("baseListing"), dict):
        raise Refused("%s has no en-us listing with a baseListing" % label)


def _require_safe_id(value, label):
    text = str(value) if value is not None else ""
    if not text or not _SAFE_ID_RE.fullmatch(text):
        raise Refused("invalid %s returned by Store API: %r" % (label, value))
    return text


def _parse_package_version(version_str):
    if not isinstance(version_str, str) or not _PKG_VERSION_RE.fullmatch(version_str):
        raise Refused("published package has unexpected version %r" % (version_str,))
    return tuple(int(part) for part in version_str.split("."))


def check_version_higher_than_published(last_published_submission, target_version):
    """Refuse if the highest published package version is >= <target_version>.0."""
    target_tuple = tuple(int(part) for part in target_version.split(".")) + (0,)
    packages = last_published_submission.get("applicationPackages")
    if not isinstance(packages, list):
        raise Refused("last published submission has no applicationPackages list")
    versions = []
    for entry in packages:
        if not isinstance(entry, dict):
            continue
        ver = entry.get("version")
        if ver is not None:
            versions.append((_parse_package_version(ver), ver))
    if not versions:
        raise Refused("last published submission has no package versions")
    highest_tuple, highest_str = max(versions, key=lambda item: item[0])
    if highest_tuple >= target_tuple:
        raise Refused(
            "last published package version %s is not lower than %s.0"
            % (highest_str, target_version)
        )


def edit_submission(submission, package_filename, release_notes, cert_notes, publish_mode):
    """Apply Store submission edits while leaving all other copied fields intact."""
    if not isinstance(submission, dict):
        raise Refused("Store API returned an invalid submission object")
    edited = copy.deepcopy(submission)
    listings = edited.get("listings")
    if not isinstance(listings, dict) or not isinstance(listings.get("en-us"), dict):
        raise Refused("copied submission has no en-us listing")
    base_listing = listings["en-us"].get("baseListing")
    if not isinstance(base_listing, dict):
        raise Refused("copied submission en-us listing has no baseListing")

    base_listing["releaseNotes"] = release_notes

    existing = edited.get("applicationPackages")
    if existing is None:
        packages = []
    elif isinstance(existing, list):
        packages = existing
    else:
        raise Refused("copied submission has invalid applicationPackages")

    for pkg in packages:
        if isinstance(pkg, dict):
            pkg["fileStatus"] = FILE_STATUS_PENDING_DELETE
    packages.append({
        "fileName": package_filename,
        "fileStatus": FILE_STATUS_PENDING_UPLOAD,
        "minimumDirectXVersion": PACKAGE_DEFAULTS["minimumDirectXVersion"],
        "minimumSystemRam": PACKAGE_DEFAULTS["minimumSystemRam"],
    })
    edited["applicationPackages"] = packages

    if cert_notes is not None:
        edited[CERTIFICATION_NOTES_FIELD] = cert_notes
    edited["targetPublishMode"] = PUBLISH_MODES[publish_mode]
    return edited


def upload_package_zip(client, redactor, file_upload_url, package_path, block_size=UPLOAD_BLOCK_SIZE):
    """Zip the .appx at the archive root and upload via Azure Blob Put Block + Put Block List."""
    validate_upload_url(file_upload_url)
    package_filename = os.path.basename(package_path)

    with tempfile.TemporaryDirectory(prefix="myflames-store-upload-") as tmpdir:
        zip_path = os.path.join(tmpdir, "submission.zip")
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
            archive.write(package_path, arcname=package_filename)

        block_ids = []
        with open(zip_path, "rb") as handle:
            index = 0
            while True:
                chunk = handle.read(block_size)
                if not chunk:
                    break
                if index >= MAX_BLOB_BLOCKS:
                    raise Refused("upload zip exceeds Azure Blob %d-block limit" % MAX_BLOB_BLOCKS)
                block_id = base64.b64encode(("block-%08d" % index).encode("ascii")).decode("ascii")
                block_ids.append(block_id)
                index += 1

                block_url = append_query(
                    file_upload_url,
                    "comp=block&blockid=%s" % urllib.parse.quote(block_id, safe=""),
                )
                content_md5 = base64.b64encode(hashlib.md5(chunk).digest()).decode("ascii")
                resp = client.request(
                    "PUT",
                    block_url,
                    host_kind="blob",
                    headers={
                        "x-ms-version": AZURE_STORAGE_VERSION,
                        "x-ms-date": email.utils.formatdate(usegmt=True),
                        "Content-Length": str(len(chunk)),
                        "Content-Type": "application/octet-stream",
                        "Content-MD5": content_md5,
                    },
                    body=chunk,
                )
                if not (200 <= resp.status < 300):
                    summary, _ = _extract_error_details(resp.body, redactor)
                    raise Refused(
                        "Azure Blob Put Block %d failed (HTTP %d): %s"
                        % (index, resp.status, summary or "no details")
                    )

        if not block_ids:
            raise Refused("upload zip is empty")

        xml_lines = ['<?xml version="1.0" encoding="utf-8"?>', "<BlockList>"]
        for block_id in block_ids:
            xml_lines.append("  <Latest>%s</Latest>" % block_id)
        xml_lines.append("</BlockList>")
        xml_body = "\n".join(xml_lines).encode("utf-8")

        commit_url = append_query(file_upload_url, "comp=blocklist")
        resp = client.request(
            "PUT",
            commit_url,
            host_kind="blob",
            headers={
                "x-ms-version": AZURE_STORAGE_VERSION,
                "x-ms-date": email.utils.formatdate(usegmt=True),
                "Content-Type": "application/xml; charset=utf-8",
                "Content-Length": str(len(xml_body)),
                "x-ms-blob-content-type": "application/zip",
            },
            body=xml_body,
        )
        if not (200 <= resp.status < 300):
            summary, _ = _extract_error_details(resp.body, redactor)
            raise Refused(
                "Azure Blob Put Block List failed (HTTP %d): %s"
                % (resp.status, summary or "no details")
            )


def sanitize_status_details(raw_details, redactor, *, include_reports=False):
    """Return scrubbed status details with error/warning codes and optional reports."""
    details = raw_details if isinstance(raw_details, dict) else {}

    def _clean_items(items):
        cleaned = []
        if not isinstance(items, list):
            return cleaned
        for item in items:
            if not isinstance(item, dict):
                continue
            cleaned.append({
                "code": sanitize_line(redactor.scrub(str(item.get("code", "")))),
                "details": sanitize_line(redactor.scrub(str(item.get("details", "")))),
            })
        return cleaned

    result = {
        "errors": _clean_items(details.get("errors")),
        "warnings": _clean_items(details.get("warnings")),
    }
    if include_reports:
        reports = []
        raw_reports = details.get("certificationReports")
        if isinstance(raw_reports, list):
            for report in raw_reports:
                if not isinstance(report, dict):
                    continue
                reports.append({
                    "date": sanitize_line(redactor.scrub(str(report.get("date", "")))),
                    # reportUrl is a signed link and the Actions log is public: never kept.
                    "note": CERTIFICATION_REPORT_NOTE,
                })
        result["certification_reports"] = reports
    return result


def _format_status_error_lines(status_details):
    lines = []
    for entry in status_details.get("errors") or []:
        code = entry.get("code", "")
        detail = entry.get("details", "")
        line = ("%s: %s" % (code, detail)) if (code and detail) else (code or detail)
        if line:
            lines.append(line)
    return lines


def _write_json(path, payload, redactor):
    scrubbed = redactor.scrub_json(payload)
    text = json.dumps(scrubbed, indent=2, sort_keys=False) + "\n"
    text = redactor.scrub(text)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def _write_partial_record(path, record, redactor):
    """Write the partial submission record; a write failure is reported, not raised."""
    try:
        _write_json(path, record, redactor)
    except OSError as err:
        print(
            "could not write %s: %s" % (os.path.basename(path), sanitize_line(err.strerror or type(err).__name__)),
            file=sys.stderr,
        )


def _create_submission(client, token, redactor, record_base, record_path):
    """POST one new submission (never retried); reconcile a lost answer through GET application."""
    lost_reason = "the Store returned an unreadable submission"
    try:
        submission = _store_api_request(
            client, token, redactor, "POST", "applications/%s/submissions" % STORE_APP_ID, retry=False
        )
    except RequestLost as err:
        submission = None
        lost_reason = sanitize_line(redactor.scrub(str(err)))
    if isinstance(submission, dict) and _SAFE_ID_RE.fullmatch(str(submission.get("id") or "")):
        submission["id"] = str(submission["id"])
        return submission

    # The create may or may not have happened: look, and never create again.
    try:
        app_after = _store_api_request(client, token, redactor, "GET", "applications/%s" % STORE_APP_ID)
    except Refused as err:
        raise Refused(
            "creating the submission got no usable answer (%s) and the check that followed failed (%s); "
            "check Partner Center before running again" % (lost_reason, sanitize_line(redactor.scrub(str(err))))
        ) from None
    pending_after = app_after.get("pendingApplicationSubmission") if isinstance(app_after, dict) else None
    if isinstance(pending_after, dict) and pending_after.get("id"):
        created_id = _require_safe_id(pending_after.get("id"), "pending submission id")
        partial = dict(
            record_base,
            submission_id=created_id,
            failed_step="create",
            error=lost_reason,
            cleanup="not attempted: the answer was lost; check Partner Center",
            status="unknown",
            finished_at=utc_now_iso(),
        )
        _write_partial_record(record_path, partial, redactor)
        raise Refused("created submission %s but lost the answer; check Partner Center" % created_id)
    raise Refused(
        "creating the submission failed (%s); no pending submission exists, so nothing was created"
        % lost_reason
    )


def _commit_submission(client, token, redactor, submission_id, known_status):
    """POST commit once (never retried); after a lost answer, continue only if the commit started."""
    try:
        payload = _store_api_request(
            client,
            token,
            redactor,
            "POST",
            "applications/%s/submissions/%s/commit" % (STORE_APP_ID, submission_id),
            retry=False,
        )
        raw_status = payload.get("status") if isinstance(payload, dict) else None
        if isinstance(raw_status, str):
            clean = sanitize_line(redactor.scrub(raw_status))
            if clean:
                return clean
        return known_status
    except RequestLost as err:
        lost_reason = sanitize_line(redactor.scrub(str(err)))
    try:
        payload = _store_api_request(
            client,
            token,
            redactor,
            "GET",
            "applications/%s/submissions/%s/status" % (STORE_APP_ID, submission_id),
        )
    except Refused as status_err:
        raise Refused(
            "commit of submission %s may have started; check Partner Center; nothing was deleted "
            "(%s; status check failed: %s)"
            % (submission_id, lost_reason, sanitize_line(redactor.scrub(str(status_err))))
        ) from None
    raw_status = payload.get("status") if isinstance(payload, dict) else None
    status = sanitize_line(redactor.scrub(raw_status)) if isinstance(raw_status, str) else ""
    if status not in COMMIT_REACHED_STATUSES:
        err = Refused(
            "commit of submission %s may have started; check Partner Center; nothing was deleted "
            "(%s; status is %s)"
            % (submission_id, lost_reason, status or "unknown")
        )
        if status:
            err.observed_status = status
        raise err
    print("commit answer lost; submission %s is %s, continuing" % (submission_id, status), flush=True)
    return status


def _cleanup_created_submission(client, token, redactor, submission_id):
    """Best-effort DELETE of the submission this run created; prints one line with the result."""
    try:
        _store_api_request(
            client,
            token,
            redactor,
            "DELETE",
            "applications/%s/submissions/%s" % (STORE_APP_ID, submission_id),
            allow_not_found=True,
        )
    except Exception as err:  # noqa: BLE001 - cleanup must never hide the original failure
        reason = (
            sanitize_line(redactor.scrub(str(err))) if isinstance(err, Refused) else type(err).__name__
        )
        print(
            "cleanup failed: could not delete submission %s that this run created (%s); "
            "delete it in Partner Center" % (submission_id, reason),
            file=sys.stderr,
        )
        return "failed"
    print("cleanup: deleted submission %s that this run created" % submission_id, file=sys.stderr)
    return "deleted"


def run_submit(
    args,
    *,
    env,
    gh_runner,
    transport,
    sleep,
    monotonic,
    block_size,
    poll_interval,
    poll_timeout,
    redactor,
):
    """Execute the `submit` subcommand workflow."""
    if os.path.lexists(args.out):
        raise Refused("output folder %s already exists; give a new folder" % args.out)

    created_at = utc_now_iso()
    release_info = verify_github_release(gh_runner, args.commit, args.version)
    package_path, package_sha256, run_id, wack = fetch_and_check_package(
        gh_runner, args.commit, args.version, args.out
    )
    package_filename = os.path.basename(package_path)

    notes_md = _gh_file_text(gh_runner, "docs/release-notes/%s.md" % args.version, args.commit)
    if len(notes_md) > MAX_RELEASE_NOTES_SOURCE_CHARS:
        raise Refused("docs/release-notes/%s.md is longer than %d characters" % (args.version, MAX_RELEASE_NOTES_SOURCE_CHARS))
    release_notes = format_release_notes(notes_md, args.version)

    cert_notes_raw = _gh_file_text(
        gh_runner, CERTIFICATION_NOTES_REPO_PATH, args.commit, optional=True
    )
    cert_notes = cert_notes_raw.strip() if cert_notes_raw is not None else None

    if args.dry_run:
        plan = {
            "dry_run": True,
            "store_id": STORE_APP_ID,
            "commit": args.commit,
            "version": args.version,
            "package_version": "%s.0" % args.version,
            "release": release_info,
            "package": {
                "file": package_filename,
                "sha256": package_sha256,
                "run_id": run_id,
            },
            "wack": {
                "overall_result": wack["overall_result"],
                "failed_tests": wack["failed_tests"],
            },
            "publish_mode": PUBLISH_MODES[args.publish_mode],
            "release_notes": release_notes,
            "release_notes_chars": len(release_notes),
            "certification_notes": cert_notes,
            "submission_changes": {
                "targetPublishMode": PUBLISH_MODES[args.publish_mode],
                "listings.en-us.baseListing.releaseNotes": release_notes,
                CERTIFICATION_NOTES_FIELD: cert_notes,
                "applicationPackages": {
                    "existing_fileStatus": FILE_STATUS_PENDING_DELETE,
                    "append": {
                        "fileName": package_filename,
                        "fileStatus": FILE_STATUS_PENDING_UPLOAD,
                        "minimumDirectXVersion": PACKAGE_DEFAULTS["minimumDirectXVersion"],
                        "minimumSystemRam": PACKAGE_DEFAULTS["minimumSystemRam"],
                    },
                },
            },
        }
        plan_path = os.path.join(args.out, "plan.json")
        _write_json(plan_path, plan, redactor)
        print("dry run: wrote %s (package %s, %d release-note chars)" % (plan_path, package_filename, len(release_notes)))
        return 0

    tenant_id, client_id, client_secret = _read_store_credentials(env, redactor)
    client = HttpClient(transport, redactor, sleep=sleep)
    token = request_access_token(client, tenant_id, client_id, client_secret, redactor)

    app_data = _store_api_request(client, token, redactor, "GET", "applications/%s" % STORE_APP_ID)
    if not isinstance(app_data, dict):
        raise Refused("Store API returned an invalid application response")

    pending = app_data.get("pendingApplicationSubmission")
    pending_id = None
    if isinstance(pending, dict) and pending.get("id"):
        pending_id = _require_safe_id(pending.get("id"), "pending submission id")
        if not args.replace_pending:
            raise Refused(
                "a pending submission %s exists in Partner Center; finish or delete it there, "
                "or run again with --replace-pending" % pending_id
            )

    last_published_ref = app_data.get("lastPublishedApplicationSubmission")
    if not isinstance(last_published_ref, dict) or not last_published_ref.get("id"):
        raise Refused(
            "application %s has no lastPublishedApplicationSubmission; complete one submission "
            "in Partner Center first" % STORE_APP_ID
        )
    last_published_id = _require_safe_id(last_published_ref.get("id"), "last published submission id")
    last_published = _store_api_request(
        client,
        token,
        redactor,
        "GET",
        "applications/%s/submissions/%s" % (STORE_APP_ID, last_published_id),
    )
    if not isinstance(last_published, dict):
        raise Refused("Store API returned an invalid last published submission")
    check_version_higher_than_published(last_published, args.version)
    # Everything checkable without changing the Store is checked before any DELETE.
    _require_en_us_base_listing(last_published, "last published submission %s" % last_published_id)

    if pending_id is not None and args.replace_pending:
        # A 404 means the pending submission is already gone.
        _store_api_request(
            client,
            token,
            redactor,
            "DELETE",
            "applications/%s/submissions/%s" % (STORE_APP_ID, pending_id),
            allow_not_found=True,
        )

    record_base = {
        "version": args.version,
        "commit": args.commit,
        "package": {
            "file": package_filename,
            "sha256": package_sha256,
        },
        "wack": {
            "overall_result": wack["overall_result"],
            "failed_tests": wack["failed_tests"],
        },
        "store_id": STORE_APP_ID,
        "publish_mode": PUBLISH_MODES[args.publish_mode],
        "release_notes_chars": len(release_notes),
        "created_at": created_at,
    }
    record_path = os.path.join(args.out, "store-submission-%s.json" % args.version)

    submission = _create_submission(client, token, redactor, record_base, record_path)
    submission_id = submission["id"]
    file_upload_url = submission.get("fileUploadUrl")
    known_status = "PendingCommit"

    step = "upload_url_check"
    try:
        redactor.add_sas_url(file_upload_url)
        known_status = sanitize_line(redactor.scrub(str(submission.get("status") or "PendingCommit")))
        validate_upload_url(file_upload_url)
        step = "edit"
        edited = edit_submission(submission, package_filename, release_notes, cert_notes, args.publish_mode)
        step = "put"
        _store_api_request(
            client,
            token,
            redactor,
            "PUT",
            "applications/%s/submissions/%s" % (STORE_APP_ID, submission_id),
            json_body=edited,
        )
        step = "upload"
        upload_package_zip(client, redactor, file_upload_url, package_path, block_size=block_size)
    except Exception as err:
        cleanup = _cleanup_created_submission(client, token, redactor, submission_id)
        failure = (
            sanitize_line(redactor.scrub(str(err))) if isinstance(err, Refused)
            else "unexpected error (%s)" % type(err).__name__
        )
        partial = dict(
            record_base,
            submission_id=submission_id,
            failed_step=step,
            error=failure,
            cleanup=cleanup,
            status=known_status,
            finished_at=utc_now_iso(),
        )
        _write_partial_record(record_path, partial, redactor)
        raise

    # Once the commit POST is sent, never DELETE the submission.
    status_details = {"errors": [], "warnings": []}
    step = "commit"
    try:
        known_status = _commit_submission(client, token, redactor, submission_id, known_status)

        step = "poll"
        start_time = monotonic()
        last_status = None
        current_status = ""
        while True:
            status_payload = _store_api_request(
                client,
                token,
                redactor,
                "GET",
                "applications/%s/submissions/%s/status" % (STORE_APP_ID, submission_id),
            )
            if not isinstance(status_payload, dict):
                raise Refused("Store API returned an invalid status payload")
            raw_status = status_payload.get("status")
            current_status = sanitize_line(redactor.scrub(raw_status)) if isinstance(raw_status, str) else ""
            status_details = sanitize_status_details(status_payload.get("statusDetails"), redactor)
            if current_status:
                known_status = current_status
            if current_status != last_status:
                print("submission %s status: %s" % (submission_id, current_status), flush=True)
                last_status = current_status
            if current_status != STATUS_COMMIT_STARTED:
                break
            if monotonic() - start_time >= poll_timeout:
                raise Refused(
                    "timed out waiting for submission %s to finish committing (still %s)"
                    % (submission_id, current_status),
                    details=_format_status_error_lines(status_details),
                )
            sleep(poll_interval)

        if current_status.endswith("Failed") or current_status not in ACCEPTED_SUBMISSION_STATUSES:
            raise Refused(
                "submission %s failed with status %s" % (submission_id, current_status or "unknown"),
                details=_format_status_error_lines(status_details),
            )
    except Exception as err:
        if isinstance(err, Refused) and getattr(err, "observed_status", None):
            known_status = err.observed_status
        failure = (
            sanitize_line(redactor.scrub(str(err))) if isinstance(err, Refused)
            else "unexpected error (%s)" % type(err).__name__
        )
        partial = dict(
            record_base,
            submission_id=submission_id,
            status=known_status,
            status_details=status_details,
            failed_step=step,
            error=failure,
            cleanup=CLEANUP_NONE_COMMIT_SENT,
            finished_at=utc_now_iso(),
        )
        _write_partial_record(record_path, partial, redactor)
        raise

    finished_at = utc_now_iso()
    record = dict(
        record_base,
        submission_id=submission_id,
        status=current_status,
        status_details=status_details,
        finished_at=finished_at,
    )
    _write_json(record_path, record, redactor)

    print("in certification; Microsoft emails the result")
    return 0


def run_status(args, *, env, transport, sleep, redactor):
    """Execute the `status` subcommand workflow."""
    if os.path.lexists(args.out):
        raise Refused("output folder %s already exists; give a new folder" % args.out)

    tenant_id, client_id, client_secret = _read_store_credentials(env, redactor)
    client = HttpClient(transport, redactor, sleep=sleep)
    token = request_access_token(client, tenant_id, client_id, client_secret, redactor)

    app_data = _store_api_request(client, token, redactor, "GET", "applications/%s" % STORE_APP_ID)
    if not isinstance(app_data, dict):
        raise Refused("Store API returned an invalid application response")

    pending = app_data.get("pendingApplicationSubmission")
    last_published = app_data.get("lastPublishedApplicationSubmission")
    if isinstance(pending, dict) and pending.get("id"):
        submission_kind = "pending"
        submission_id = _require_safe_id(pending.get("id"), "pending submission id")
    elif isinstance(last_published, dict) and last_published.get("id"):
        submission_kind = "last_published"
        submission_id = _require_safe_id(last_published.get("id"), "last published submission id")
    else:
        raise Refused("application %s has no pending or published submission" % STORE_APP_ID)

    status_payload = _store_api_request(
        client,
        token,
        redactor,
        "GET",
        "applications/%s/submissions/%s/status" % (STORE_APP_ID, submission_id),
    )
    if not isinstance(status_payload, dict):
        raise Refused("Store API returned an invalid status payload")

    current_status = sanitize_line(redactor.scrub(str(status_payload.get("status", ""))))
    status_details = sanitize_status_details(
        status_payload.get("statusDetails"), redactor, include_reports=True
    )

    os.makedirs(args.out, exist_ok=False)
    record = {
        "store_id": STORE_APP_ID,
        "submission_kind": submission_kind,
        "submission_id": submission_id,
        "status": current_status,
        "status_details": status_details,
        "checked_at": utc_now_iso(),
    }
    _write_json(os.path.join(args.out, "store-status.json"), record, redactor)

    print("submission %s (%s): %s" % (submission_id, submission_kind, current_status))
    for entry in status_details["errors"]:
        print("  error %s: %s" % (entry["code"], entry["details"]))
    for entry in status_details["warnings"]:
        print("  warning %s: %s" % (entry["code"], entry["details"]))
    for report in status_details["certification_reports"]:
        print("  %s (%s)" % (CERTIFICATION_REPORT_NOTE, report["date"] or "no date"))
    return 0


def _build_parser():
    parser = argparse.ArgumentParser(
        prog="store_submit.py",
        description="Submit or inspect myflames Microsoft Store submissions.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    submit_p = sub.add_parser("submit", help="Verify and submit a release package to the Microsoft Store.")
    submit_p.add_argument("--commit", required=True, help="40-character lowercase hex release commit SHA.")
    submit_p.add_argument("--version", required=True, help="Release version X.Y.Z.")
    submit_p.add_argument("--out", required=True, help="New output folder (must not exist).")
    submit_p.add_argument(
        "--publish-mode",
        choices=("manual", "immediate"),
        default="manual",
        help="Store targetPublishMode (default: manual).",
    )
    submit_p.add_argument(
        "--replace-pending",
        action="store_true",
        help="Delete an existing pending submission before creating a new one.",
    )
    submit_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Verify GitHub release and package, write plan.json, and make no Store requests.",
    )

    status_p = sub.add_parser("status", help="Show the pending or last published Store submission status.")
    status_p.add_argument("--out", required=True, help="New output folder (must not exist).")
    return parser


def main(
    argv=None,
    *,
    env=None,
    gh_runner=None,
    transport=None,
    sleep=None,
    monotonic=None,
    block_size=UPLOAD_BLOCK_SIZE,
    poll_interval=POLL_INTERVAL_SECONDS,
    poll_timeout=POLL_TIMEOUT_SECONDS,
):
    """CLI entry point with injectable seams for unit tests."""
    parser = _build_parser()
    try:
        args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.command == "submit":
        if not _COMMIT_RE.fullmatch(args.commit):
            print("usage error: --commit must be 40 lowercase hex characters", file=sys.stderr)
            return 2
        if not _VERSION_RE.fullmatch(args.version):
            print("usage error: --version must match X.Y.Z", file=sys.stderr)
            return 2
    if not args.out or not args.out.strip():
        print("usage error: --out must be a non-empty folder path", file=sys.stderr)
        return 2

    active_env = os.environ if env is None else env
    active_gh = default_gh_runner if gh_runner is None else gh_runner
    active_transport = UrllibTransport() if transport is None else transport
    active_sleep = time.sleep if sleep is None else sleep
    active_monotonic = time.monotonic if monotonic is None else monotonic
    redactor = Redactor()

    try:
        if args.command == "submit":
            return run_submit(
                args,
                env=active_env,
                gh_runner=active_gh,
                transport=active_transport,
                sleep=active_sleep,
                monotonic=active_monotonic,
                block_size=block_size,
                poll_interval=poll_interval,
                poll_timeout=poll_timeout,
                redactor=redactor,
            )
        return run_status(
            args,
            env=active_env,
            transport=active_transport,
            sleep=active_sleep,
            redactor=redactor,
        )
    except Refused as err:
        print("refused: %s" % sanitize_line(redactor.scrub(str(err))), file=sys.stderr)
        for detail in err.details:
            print("  detail: %s" % sanitize_line(redactor.scrub(detail)), file=sys.stderr)
        return 1
    except FileExistsError:
        print("refused: output folder %s already exists; give a new folder" % sanitize_line(args.out), file=sys.stderr)
        return 1
    except OSError as err:
        print("refused: %s" % sanitize_line(redactor.scrub(str(err))), file=sys.stderr)
        return 1
    except Exception as err:  # noqa: BLE001 - last resort: one line, never a traceback
        # The text of an unexpected exception may hold a token or a SAS URL: type only.
        print("refused: unexpected error (%s)" % type(err).__name__, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
