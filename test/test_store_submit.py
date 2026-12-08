"""Tests for scripts/store_submit.py (stdlib unittest; no network calls)."""
import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("store_submit", str(ROOT / "scripts" / "store_submit.py"))
submit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(submit)

COMMIT = "a" * 40
OTHER_COMMIT = "b" * 40
TAG_SHA = "c" * 40
VERSION = "3.7.1"
TENANT_ID = "11111111-2222-3333-4444-555555555555"
CLIENT_ID = "client-id-secret-9999"
CLIENT_SECRET = "s3cr3t+value/with=chars&more"
ACCESS_TOKEN = "eyJ0eXAiOiJKV1QiLCJhbGciOiJSUzI1NiJ9.fake-access-token-value"
SAS_SIG_RAW = "abc%2Bdef%2Fghi%3D"
SAS_URL = (
    "https://productingestionbin1.blob.core.windows.net/ingestion/"
    "387a9ea8-a412-43a9-8fb3-a38d03eb483d"
    "?sv=2019-12-12&sr=b&sig=%s&se=2026-12-09T00:00:00Z&sp=rwl" % SAS_SIG_RAW
)
REPO = {"full_name": "vgrippa/myflames"}
MANIFEST = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<Package xmlns="http://schemas.microsoft.com/appx/manifest/foundation/windows10">'
    '<Identity Name="{name}" ProcessorArchitecture="x64" '
    'Publisher="CN=35BCFD17-431E-4B7E-96F0-26EA1AB52B4E" Version="{version}" />'
    "</Package>"
)


def _b64_content(text):
    return {
        "type": "file",
        "encoding": "base64",
        "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
    }


def _make_appx_bytes(version=VERSION + ".0", name="ViniciusGrippa.myflames", payload_size=2048):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("AppxManifest.xml", MANIFEST.format(name=name, version=version))
        archive.writestr("payload.bin", b"M" * payload_size)
    return buf.getvalue()


def _base_submission(sub_id="200", file_upload_url=SAS_URL, include_en_us=True, pkg_version="3.7.0.0"):
    listings = {}
    if include_en_us:
        listings["en-us"] = {
            "baseListing": {
                "title": "myflames",
                "description": "MySQL and MariaDB performance workspace",
                "releaseNotes": "Old release notes",
                "images": [
                    {
                        "fileName": "screen1.png",
                        "fileStatus": "Uploaded",
                        "id": "img-1",
                        "imageType": "Screenshot",
                    }
                ],
            }
        }
    return {
        "id": sub_id,
        "applicationCategory": "DeveloperTools",
        "pricing": {"trialPeriod": "NoFreeTrial", "priceId": "Free", "marketSpecificPricings": {}, "sales": []},
        "visibility": "Public",
        "targetPublishMode": "Manual",
        "targetPublishDate": "1601-01-01T00:00:00Z",
        "listings": listings,
        "notesForCertification": "Previous notes",
        "status": "PendingCommit",
        "statusDetails": {"errors": [], "warnings": [], "certificationReports": []},
        "fileUploadUrl": file_upload_url,
        "applicationPackages": [
            {
                "fileName": "myflames-3.7.0-windows-x64-store.appx",
                "fileStatus": "Uploaded",
                "id": "pkg-old-1",
                "version": pkg_version,
                "architecture": "x64",
                "minimumDirectXVersion": "None",
                "minimumSystemRam": "None",
            }
        ],
        "allowTargetFutureDeviceFamilies": {"Desktop": True, "Xbox": False},
    }


class FakeGitHub:
    """Fake gh CLI runner backing GitHub API and artifact download calls."""

    def __init__(
        self,
        *,
        version=VERSION,
        commit=COMMIT,
        tag_commit=COMMIT,
        annotated_tag=True,
        draft=False,
        prerelease=False,
        pkg_json_version=VERSION,
        release_notes_md="# myflames 3.7.1\n\n## Release highlights\n\n- Improved **Store** upload.\n- See [docs](https://myflames.io/docs).\n",
        cert_notes="myflames desktop app.\nNo account required.\n",
        appx_version=None,
        appx_name="ViniciusGrippa.myflames",
        bad_checksum=False,
    ):
        self.version = version
        self.commit = commit
        self.tag_commit = tag_commit
        self.annotated_tag = annotated_tag
        self.draft = draft
        self.prerelease = prerelease
        self.pkg_json_version = pkg_json_version
        self.release_notes_md = release_notes_md
        self.cert_notes = cert_notes
        self.appx_bytes = _make_appx_bytes(
            version=appx_version or (version + ".0"),
            name=appx_name,
        )
        self.bad_checksum = bad_checksum
        self.calls = []

    def __call__(self, args):
        self.calls.append(list(args))
        if args[0] == "api":
            endpoint = args[1]
            tag = "v%s" % self.version
            if endpoint == "repos/vgrippa/myflames/releases/tags/%s" % tag:
                body = {
                    "tag_name": tag,
                    "html_url": "https://github.com/vgrippa/myflames/releases/tag/%s" % tag,
                    "draft": self.draft,
                    "prerelease": self.prerelease,
                }
                return subprocess.CompletedProcess(["gh", *args], 0, stdout=json.dumps(body), stderr="")
            if endpoint == "repos/vgrippa/myflames/git/ref/tags/%s" % tag:
                if self.annotated_tag:
                    body = {"ref": "refs/tags/%s" % tag, "object": {"type": "tag", "sha": TAG_SHA}}
                else:
                    body = {"ref": "refs/tags/%s" % tag, "object": {"type": "commit", "sha": self.tag_commit}}
                return subprocess.CompletedProcess(["gh", *args], 0, stdout=json.dumps(body), stderr="")
            if endpoint == "repos/vgrippa/myflames/git/tags/%s" % TAG_SHA:
                body = {"sha": TAG_SHA, "tag": tag, "object": {"type": "commit", "sha": self.tag_commit}}
                return subprocess.CompletedProcess(["gh", *args], 0, stdout=json.dumps(body), stderr="")
            if endpoint == "repos/vgrippa/myflames/contents/apps/desktop/package.json?ref=%s" % self.commit:
                content = _b64_content(json.dumps({"version": self.pkg_json_version}))
                return subprocess.CompletedProcess(["gh", *args], 0, stdout=json.dumps(content), stderr="")
            if endpoint.startswith("repos/vgrippa/myflames/actions/workflows/windows-desktop.yml/runs?"):
                runs = [
                    {
                        "id": 42,
                        "run_number": 100,
                        "run_attempt": 1,
                        "head_sha": self.commit,
                        "event": "push",
                        "head_branch": "master",
                        "status": "completed",
                        "conclusion": "success",
                        "repository": REPO,
                        "head_repository": REPO,
                    }
                ]
                return subprocess.CompletedProcess(["gh", *args], 0, stdout=json.dumps({"workflow_runs": runs}), stderr="")
            if endpoint == "repos/vgrippa/myflames/contents/docs/release-notes/%s.md?ref=%s" % (self.version, self.commit):
                content = _b64_content(self.release_notes_md)
                return subprocess.CompletedProcess(["gh", *args], 0, stdout=json.dumps(content), stderr="")
            if endpoint == "repos/vgrippa/myflames/contents/apps/desktop/store/notes-for-certification.txt?ref=%s" % self.commit:
                if self.cert_notes is None:
                    return subprocess.CompletedProcess(
                        ["gh", *args],
                        1,
                        stdout=json.dumps({"message": "Not Found", "status": "404"}),
                        stderr="gh: Not Found (HTTP 404)",
                    )
                content = _b64_content(self.cert_notes)
                return subprocess.CompletedProcess(["gh", *args], 0, stdout=json.dumps(content), stderr="")
            raise AssertionError("unexpected gh api endpoint: %s" % endpoint)

        if args[:2] == ["run", "download"]:
            folder = args[args.index("-D") + 1]
            fname = "myflames-%s-windows-x64-store.appx" % self.version
            pkg_path = os.path.join(folder, fname)
            with open(pkg_path, "wb") as handle:
                handle.write(self.appx_bytes)
            digest = hashlib.sha256(self.appx_bytes).hexdigest()
            if self.bad_checksum:
                digest = "0" * 64
            with open(pkg_path + ".sha256", "w", encoding="ascii", newline="") as handle:
                handle.write("%s  %s\n" % (digest, fname))
            return subprocess.CompletedProcess(["gh", *args], 0, stdout="", stderr="")

        raise AssertionError("unexpected gh command: %r" % (args,))


class FakeStoreTransport:
    """Fake HTTP transport recording every request and simulating Store + Azure Blob."""

    def __init__(
        self,
        *,
        pending_id=None,
        last_published_version="3.7.0.0",
        file_upload_url=SAS_URL,
        include_en_us=True,
        status_sequence=None,
        token_response=None,
        blob_error=None,
        redirect_on=None,
    ):
        self.pending_id = pending_id
        self.last_published_version = last_published_version
        self.file_upload_url = file_upload_url
        self.include_en_us = include_en_us
        self.status_sequence = list(
            status_sequence
            if status_sequence is not None
            else [
                {"status": "CommitStarted", "statusDetails": {"errors": [], "warnings": [], "certificationReports": []}},
                {"status": "CommitStarted", "statusDetails": {"errors": [], "warnings": [], "certificationReports": []}},
                {"status": "PreProcessing", "statusDetails": {"errors": [], "warnings": [], "certificationReports": []}},
            ]
        )
        self.token_response = token_response
        self.blob_error = blob_error
        self.redirect_on = redirect_on
        self.requests = []
        self.blocks = {}
        self.block_list_xml = None
        self.put_submission_body = None
        self.deleted_pending = False

    def __call__(self, method, url, headers, body, timeout):
        self.requests.append({
            "method": method,
            "url": url,
            "headers": dict(headers),
            "body": body,
            "timeout": timeout,
        })
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower()

        if self.redirect_on == host:
            return submit.HttpResponse(302, {"Location": "https://evil.example.com/steal"}, b"")

        if host == submit.TOKEN_HOST:
            if self.token_response is not None:
                return self.token_response
            return submit.HttpResponse(
                200,
                {"Content-Type": "application/json"},
                json.dumps({"access_token": ACCESS_TOKEN, "expires_in": "3600"}).encode("utf-8"),
            )

        if host == submit.STORE_API_HOST:
            path = parts.path
            base = "/v1.0/my/applications/%s" % submit.STORE_APP_ID
            if method == "GET" and path == base:
                payload = {
                    "id": submit.STORE_APP_ID,
                    "lastPublishedApplicationSubmission": {
                        "id": "100",
                        "resourceLocation": "applications/%s/submissions/100" % submit.STORE_APP_ID,
                    },
                }
                if self.pending_id and not self.deleted_pending:
                    payload["pendingApplicationSubmission"] = {
                        "id": self.pending_id,
                        "resourceLocation": "applications/%s/submissions/%s" % (submit.STORE_APP_ID, self.pending_id),
                    }
                return submit.HttpResponse(200, {"Content-Type": "application/json"}, json.dumps(payload).encode("utf-8"))

            if method == "GET" and path == base + "/submissions/100":
                payload = _base_submission(sub_id="100", pkg_version=self.last_published_version)
                return submit.HttpResponse(200, {"Content-Type": "application/json"}, json.dumps(payload).encode("utf-8"))

            if method == "DELETE" and self.pending_id and path == base + "/submissions/%s" % self.pending_id:
                self.deleted_pending = True
                return submit.HttpResponse(200, {}, b"")

            if method == "POST" and path == base + "/submissions":
                payload = _base_submission(
                    sub_id="200",
                    file_upload_url=self.file_upload_url,
                    include_en_us=self.include_en_us,
                    pkg_version=self.last_published_version,
                )
                return submit.HttpResponse(201, {"Content-Type": "application/json"}, json.dumps(payload).encode("utf-8"))

            if method == "PUT" and path == base + "/submissions/200":
                self.put_submission_body = json.loads(body.decode("utf-8"))
                return submit.HttpResponse(200, {"Content-Type": "application/json"}, body)

            if method == "POST" and path == base + "/submissions/200/commit":
                return submit.HttpResponse(202, {"Content-Type": "application/json"}, json.dumps({"status": "CommitStarted"}).encode("utf-8"))

            if method == "GET" and path.endswith("/status"):
                if len(self.status_sequence) > 1:
                    item = self.status_sequence.pop(0)
                else:
                    item = self.status_sequence[0]
                return submit.HttpResponse(200, {"Content-Type": "application/json"}, json.dumps(item).encode("utf-8"))

            raise AssertionError("unexpected Store API call: %s %s" % (method, path))

        if host.endswith(submit.BLOB_HOST_SUFFIX):
            if self.blob_error is not None:
                return self.blob_error
            qs = urllib.parse.parse_qs(parts.query)
            comp = (qs.get("comp") or [""])[0]
            if method == "PUT" and comp == "block":
                block_id = qs["blockid"][0]
                self.blocks[block_id] = body
                return submit.HttpResponse(201, {}, b"")
            if method == "PUT" and comp == "blocklist":
                self.block_list_xml = body
                return submit.HttpResponse(201, {}, b"")
            raise AssertionError("unexpected blob request: %s %s" % (method, url))

        raise AssertionError("unexpected host contacted: %s %s" % (method, url))

    def reassemble_uploaded_zip(self):
        root = ET.fromstring(self.block_list_xml)
        chunks = []
        for elem in root.findall("Latest"):
            chunks.append(self.blocks[elem.text])
        return b"".join(chunks)


def _valid_env():
    return {
        submit.ENV_TENANT_ID: TENANT_ID,
        submit.ENV_CLIENT_ID: CLIENT_ID,
        submit.ENV_CLIENT_SECRET: CLIENT_SECRET,
    }


def _collect_all_out_text(out_dir):
    """Read text content of every non-.appx file under out_dir plus filenames."""
    texts = []
    if not os.path.exists(out_dir):
        return ""
    for root, dirs, files in os.walk(out_dir):
        for name in dirs + files:
            texts.append(name)
        for name in files:
            if name.endswith(".appx"):
                continue
            full = os.path.join(root, name)
            with open(full, "rb") as handle:
                texts.append(handle.read().decode("utf-8", "replace"))
    return "\n".join(texts)


class ReleaseNotesFormattingTest(unittest.TestCase):
    def test_markdown_conversion_and_footer(self):
        md = (
            "# myflames 3.7.1 (2026-12-08)\n\n"
            "## Release highlights\n\n"
            "- Improved **Store** flow and _italic_ text with `my_var_name`.\n"
            "* Second bullet with [myflames.io](https://myflames.io) link.\n"
            "  Continuation of second bullet.\n"
        )
        out = submit.format_release_notes(md, "3.7.1")
        self.assertNotIn("#", out)
        self.assertNotIn("**", out)
        self.assertNotIn("https://myflames.io", out)
        self.assertIn("my_var_name", out)
        self.assertIn("- Improved Store flow and italic text with my_var_name.", out)
        self.assertIn("- Second bullet with myflames.io link. Continuation of second bullet.", out)
        self.assertTrue(out.endswith("Full release notes: https://github.com/vgrippa/myflames/releases/tag/v3.7.1"))
        self.assertLessEqual(len(out), submit.MAX_RELEASE_NOTES_CHARS)

    def test_long_notes_cut_at_bullet_boundary_within_limit(self):
        bullets = ["- Bullet %02d: %s." % (i, "word " * 25) for i in range(30)]
        md = "# myflames 3.7.1\n\n## Release highlights\n\n" + "\n".join(bullets[:5]) + "\n\n## Bug fixes\n\n" + "\n".join(bullets[5:])
        out = submit.format_release_notes(md, "3.7.1")
        footer = "Full release notes: https://github.com/vgrippa/myflames/releases/tag/v3.7.1"
        self.assertLessEqual(len(out), submit.MAX_RELEASE_NOTES_CHARS)
        self.assertTrue(out.endswith(footer))
        body = out[: -len(footer)].strip()
        last_line = body.splitlines()[-1]
        self.assertTrue(last_line.startswith("- "), "expected cut at bullet boundary, got %r" % last_line)
        self.assertTrue(last_line.endswith("."), "expected complete bullet, got %r" % last_line)

    def test_real_release_notes_file_fits_limit(self):
        md = (ROOT / "docs" / "release-notes" / "3.7.0.md").read_text(encoding="utf-8")
        out = submit.format_release_notes(md, "3.7.0")
        self.assertLessEqual(len(out), submit.MAX_RELEASE_NOTES_CHARS)
        self.assertTrue(out.endswith("Full release notes: https://github.com/vgrippa/myflames/releases/tag/v3.7.0"))
        body = out.rsplit("\n\n", 1)[0]
        self.assertTrue(body.splitlines()[-1].startswith("- "))


class UploadUrlAndHttpClientTest(unittest.TestCase):
    def test_validate_upload_url_accepts_blob_https_and_rejects_bad_urls(self):
        submit.validate_upload_url(SAS_URL)
        bad_urls = (
            "",
            None,
            "http://productingestionbin1.blob.core.windows.net/ingestion/id?sig=x",
            "https://evil.example.com/ingestion/id?sig=x",
            "https://evilblob.core.windows.net/ingestion/id?sig=x",
            "https://blob.core.windows.net/ingestion/id?sig=x",
            "https://a.blob.core.windows.net.evil.com/ingestion/id?sig=x",
            "https://a.blob.core.windows.net@evil.com/ingestion/id?sig=x",
            "https://a.blob.core.windows.net:8443/ingestion/id?sig=x",
            "https://a.blob.core.windows.net/ingestion/id#frag",
            "https://a.blob.core.windows.net/",
        )
        for bad in bad_urls:
            with self.subTest(url=bad):
                with self.assertRaises(submit.Refused):
                    submit.validate_upload_url(bad)

    def test_http_client_enforces_hosts_headers_redirects_and_retries(self):
        redactor = submit.Redactor()
        sleeps = []

        # Authorization must never go to blob or token hosts.
        client = submit.HttpClient(lambda *a: submit.HttpResponse(200, {}, b""), redactor, sleep=sleeps.append)
        with self.assertRaises(submit.Refused):
            client.request("PUT", SAS_URL, host_kind="blob", headers={"Authorization": "Bearer x"}, body=b"a")
        with self.assertRaises(submit.Refused):
            client.request("PUT", SAS_URL, host_kind="blob", headers={"authorization": "Bearer x"}, body=b"a")
        with self.assertRaises(submit.Refused):
            client.request("POST", "https://login.microsoftonline.com/%s/oauth2/token" % TENANT_ID, host_kind="token", headers={"Authorization": "Bearer x"}, body=b"")
        with self.assertRaises(submit.Refused):
            client.request("POST", "https://evil.example.com/oauth2/token", host_kind="token", body=b"")
        with self.assertRaises(submit.Refused):
            client.request("GET", "http://manage.devcenter.microsoft.com/v1.0/my/applications/x", host_kind="api")

        # Redirects are refused immediately without retry.
        attempts = []

        def redirect_transport(method, url, headers, body, timeout):
            attempts.append(url)
            return submit.HttpResponse(302, {"Location": "https://manage.devcenter.microsoft.com/other"}, b"")

        redir_client = submit.HttpClient(redirect_transport, redactor, sleep=sleeps.append)
        with self.assertRaises(submit.Refused):
            redir_client.request("GET", "https://manage.devcenter.microsoft.com/v1.0/my/applications/x", host_kind="api")
        self.assertEqual(len(attempts), 1)
        self.assertEqual(sleeps, [])

        # Retries on 429 (with Retry-After), 503, and TransportError up to 3 retries.
        responses = [
            submit.TransportError("connection reset"),
            submit.HttpResponse(429, {"Retry-After": "2"}, b"slow down"),
            submit.HttpResponse(503, {}, b"unavailable"),
            submit.HttpResponse(200, {}, b'{"ok":true}'),
        ]

        def flaky_transport(method, url, headers, body, timeout):
            nxt = responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

        retry_client = submit.HttpClient(flaky_transport, redactor, sleep=sleeps.append)
        resp = retry_client.request("GET", "https://manage.devcenter.microsoft.com/v1.0/my/applications/x", host_kind="api")
        self.assertEqual(resp.status, 200)
        self.assertEqual(sleeps, [1.0, 2, 4.0])

        # Exhausting retries on connection error raises Refused after 3 retries (4 attempts).
        err_sleeps = []
        err_attempts = []

        def always_fail(method, url, headers, body, timeout):
            err_attempts.append(1)
            raise submit.TransportError("network down")

        fail_client = submit.HttpClient(always_fail, redactor, sleep=err_sleeps.append)
        with self.assertRaises(submit.Refused):
            fail_client.request("GET", "https://manage.devcenter.microsoft.com/v1.0/my/applications/x", host_kind="api")
        self.assertEqual(len(err_attempts), 4)
        self.assertEqual(err_sleeps, [1.0, 2.0, 4.0])

    def test_urllib_transport_refuses_http_and_redirects(self):
        transport = submit.UrllibTransport()
        self.assertEqual(sorted(transport._opener.handle_open.keys()), ["https", "unknown"])
        with self.assertRaises(submit.Refused):
            transport("GET", "http://manage.devcenter.microsoft.com/v1.0/my/applications/x", {}, None, 5)

        handler = submit._NoRedirectHandler()
        for code in (301, 302, 303, 307, 308):
            fp = io.BytesIO(b"")
            with self.assertRaises(submit.Refused):
                getattr(handler, "http_error_%d" % code)(None, fp, code, "Found", {"Location": "https://evil.example.com"})
            self.assertTrue(fp.closed)


class StoreSubmitTestBase(unittest.TestCase):
    def setUp(self):
        self.parent = tempfile.mkdtemp(prefix="store-submit-test-")
        self.addCleanup(shutil.rmtree, self.parent, True)
        self.out_dir = os.path.join(self.parent, "out")

    def run_cli(
        self,
        argv,
        *,
        env=None,
        gh=None,
        transport=None,
        block_size=512,
        poll_interval=30,
        poll_timeout=1200,
        monotonic=None,
    ):
        sleeps = []
        clock = [0.0]

        def fake_sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds

        fake_monotonic = monotonic if monotonic is not None else (lambda: clock[0])
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = submit.main(
                argv,
                env=_valid_env() if env is None else env,
                gh_runner=gh,
                transport=transport,
                sleep=fake_sleep,
                monotonic=fake_monotonic,
                block_size=block_size,
                poll_interval=poll_interval,
                poll_timeout=poll_timeout,
            )
        return code, out.getvalue(), err.getvalue(), sleeps


class SubmitHappyPathTest(StoreSubmitTestBase):
    def test_happy_path_order_edits_chunks_commit_poll_and_json(self):
        gh = FakeGitHub(annotated_tag=True)
        store = FakeStoreTransport()

        code, stdout, stderr, sleeps = self.run_cli(
            ["submit", "--commit", COMMIT, "--version", VERSION, "--out", self.out_dir],
            gh=gh,
            transport=store,
            block_size=512,
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(stderr, "")
        self.assertIn("in certification; Microsoft emails the result", stdout)
        # Duplicate CommitStarted should only print once.
        self.assertEqual(stdout.count("CommitStarted"), 1)
        self.assertIn("PreProcessing", stdout)
        self.assertEqual(sleeps, [30, 30])

        # Verify request ordering and hosts.
        req_summary = []
        for req in store.requests:
            parts = urllib.parse.urlsplit(req["url"])
            qs = urllib.parse.parse_qs(parts.query)
            comp = (qs.get("comp") or [""])[0]
            label = "%s %s%s%s" % (
                req["method"],
                parts.hostname,
                parts.path,
                ("?comp=" + comp) if comp else "",
            )
            req_summary.append(label)

        base_api = "manage.devcenter.microsoft.com/v1.0/my/applications/%s" % submit.STORE_APP_ID
        self.assertEqual(req_summary[0], "POST login.microsoftonline.com/%s/oauth2/token" % TENANT_ID)
        self.assertEqual(req_summary[1], "GET %s" % base_api)
        self.assertEqual(req_summary[2], "GET %s/submissions/100" % base_api)
        self.assertEqual(req_summary[3], "POST %s/submissions" % base_api)
        self.assertEqual(req_summary[4], "PUT %s/submissions/200" % base_api)
        block_reqs = [r for r in req_summary if "?comp=block" in r and "?comp=blocklist" not in r]
        self.assertGreater(len(block_reqs), 1, "expected multi-chunk upload")
        blocklist_idx = req_summary.index(
            "PUT productingestionbin1.blob.core.windows.net/ingestion/387a9ea8-a412-43a9-8fb3-a38d03eb483d?comp=blocklist"
        )
        self.assertEqual(req_summary[5:blocklist_idx], block_reqs)
        self.assertEqual(req_summary[blocklist_idx + 1], "POST %s/submissions/200/commit" % base_api)
        self.assertEqual(
            req_summary[blocklist_idx + 2 :],
            [
                "GET %s/submissions/200/status" % base_api,
                "GET %s/submissions/200/status" % base_api,
                "GET %s/submissions/200/status" % base_api,
            ],
        )

        # Verify token request body & headers.
        token_req = store.requests[0]
        self.assertNotIn("authorization", {k.lower() for k in token_req["headers"]})
        token_form = urllib.parse.parse_qs(token_req["body"].decode("utf-8"))
        self.assertEqual(token_form["grant_type"], ["client_credentials"])
        self.assertEqual(token_form["client_id"], [CLIENT_ID])
        self.assertEqual(token_form["client_secret"], [CLIENT_SECRET])
        self.assertEqual(token_form["resource"], [submit.TOKEN_RESOURCE])

        # Verify PUT submission edits preserve other fields.
        put_body = store.put_submission_body
        self.assertEqual(put_body["targetPublishMode"], "Manual")
        self.assertEqual(put_body["applicationCategory"], "DeveloperTools")
        self.assertEqual(put_body["pricing"]["priceId"], "Free")
        self.assertEqual(put_body["allowTargetFutureDeviceFamilies"], {"Desktop": True, "Xbox": False})
        self.assertEqual(put_body["notesForCertification"], "myflames desktop app.\nNo account required.")
        notes = put_body["listings"]["en-us"]["baseListing"]["releaseNotes"]
        self.assertLessEqual(len(notes), submit.MAX_RELEASE_NOTES_CHARS)
        self.assertTrue(notes.endswith("Full release notes: https://github.com/vgrippa/myflames/releases/tag/v3.7.1"))
        self.assertEqual(len(put_body["listings"]["en-us"]["baseListing"]["images"]), 1)
        pkgs = put_body["applicationPackages"]
        self.assertEqual(len(pkgs), 2)
        self.assertEqual(pkgs[0]["fileStatus"], "PendingDelete")
        self.assertEqual(
            pkgs[1],
            {
                "fileName": "myflames-3.7.1-windows-x64-store.appx",
                "fileStatus": "PendingUpload",
                "minimumDirectXVersion": "None",
                "minimumSystemRam": "None",
            },
        )

        # Verify Authorization header never sent to blob host and Azure headers present.
        blob_reqs = [r for r in store.requests if (urllib.parse.urlsplit(r["url"]).hostname or "").endswith(submit.BLOB_HOST_SUFFIX)]
        self.assertGreater(len(blob_reqs), 2)
        block_id_lens = set()
        for req in blob_reqs:
            lower_headers = {k.lower(): v for k, v in req["headers"].items()}
            self.assertNotIn("authorization", lower_headers)
            self.assertEqual(lower_headers["x-ms-version"], submit.AZURE_STORAGE_VERSION)
            self.assertIn("x-ms-date", lower_headers)
            self.assertEqual(lower_headers["content-length"], str(len(req["body"])))
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(req["url"]).query)
            if qs["comp"] == ["block"]:
                block_id = qs["blockid"][0]
                raw_id = base64.b64decode(block_id)
                self.assertLessEqual(len(raw_id), 64)
                block_id_lens.add(len(raw_id))
                expected_md5 = base64.b64encode(hashlib.md5(req["body"]).digest()).decode("ascii")
                self.assertEqual(lower_headers["content-md5"], expected_md5)
        self.assertEqual(len(block_id_lens), 1, "all Azure block IDs must have identical length")

        # Verify uploaded zip contains only the .appx at the zip root with exact bytes.
        uploaded_zip = store.reassemble_uploaded_zip()
        with zipfile.ZipFile(io.BytesIO(uploaded_zip)) as archive:
            self.assertEqual(archive.namelist(), ["myflames-3.7.1-windows-x64-store.appx"])
            self.assertEqual(archive.read("myflames-3.7.1-windows-x64-store.appx"), gh.appx_bytes)

        # Verify output JSON and no stray zip in --out.
        out_json_path = os.path.join(self.out_dir, "store-submission-%s.json" % VERSION)
        self.assertTrue(os.path.isfile(out_json_path))
        for root, _, files in os.walk(self.out_dir):
            for name in files:
                self.assertFalse(name.endswith(".zip"), "upload zip must not be left in --out")
        record = json.loads(Path(out_json_path).read_text(encoding="utf-8"))
        self.assertEqual(record["version"], VERSION)
        self.assertEqual(record["commit"], COMMIT)
        self.assertEqual(record["store_id"], submit.STORE_APP_ID)
        self.assertEqual(record["submission_id"], "200")
        self.assertEqual(record["publish_mode"], "Manual")
        self.assertEqual(record["status"], "PreProcessing")
        self.assertEqual(record["status_details"], {"errors": [], "warnings": []})
        self.assertEqual(record["package"]["file"], "myflames-3.7.1-windows-x64-store.appx")
        self.assertEqual(record["package"]["sha256"], hashlib.sha256(gh.appx_bytes).hexdigest())
        self.assertEqual(record["release_notes_chars"], len(notes))
        self.assertIn("created_at", record)
        self.assertIn("finished_at", record)

        # Verify secrets, token, client ID and SAS URL never appear in stdout, stderr, or --out.
        all_output = stdout + "\n" + stderr + "\n" + _collect_all_out_text(self.out_dir)
        for sensitive in (CLIENT_SECRET, CLIENT_ID, ACCESS_TOKEN, SAS_URL, SAS_SIG_RAW, "abc+def/ghi="):
            self.assertNotIn(sensitive, all_output)

    def test_immediate_publish_mode_and_missing_cert_notes(self):
        gh = FakeGitHub(annotated_tag=False, cert_notes=None)
        store = FakeStoreTransport(status_sequence=[{"status": "Certification", "statusDetails": {}}])

        code, _, stderr, _ = self.run_cli(
            ["submit", "--commit", COMMIT, "--version", VERSION, "--out", self.out_dir, "--publish-mode", "immediate"],
            gh=gh,
            transport=store,
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(store.put_submission_body["targetPublishMode"], "Immediate")
        self.assertEqual(store.put_submission_body["notesForCertification"], "Previous notes")


class SubmitRefusalsTest(StoreSubmitTestBase):
    def test_github_mismatches_refused_before_any_store_request(self):
        cases = {
            "tag points at another commit": FakeGitHub(tag_commit=OTHER_COMMIT, annotated_tag=False),
            "annotated tag points at another commit": FakeGitHub(tag_commit=OTHER_COMMIT, annotated_tag=True),
            "draft release": FakeGitHub(draft=True),
            "prerelease": FakeGitHub(prerelease=True),
            "package.json version mismatch": FakeGitHub(pkg_json_version="3.7.0"),
            "bad package checksum": FakeGitHub(bad_checksum=True),
            "bad package identity": FakeGitHub(appx_name="Evil.myflames"),
        }
        for label, gh in cases.items():
            with self.subTest(label):
                out_dir = os.path.join(self.parent, label.replace(" ", "_"))
                store = FakeStoreTransport()
                code, _, stderr, _ = self.run_cli(
                    ["submit", "--commit", COMMIT, "--version", VERSION, "--out", out_dir],
                    gh=gh,
                    transport=store,
                )
                self.assertEqual(code, 1)
                self.assertEqual(store.requests, [], "must refuse before any Store request")
                self.assertIn("refused:", stderr)
                self.assertFalse(os.path.exists(os.path.join(out_dir, "package")))

    def test_pending_submission_refused_without_replace_and_deleted_with_replace(self):
        gh = FakeGitHub()
        store = FakeStoreTransport(pending_id="199")
        code, _, stderr, _ = self.run_cli(
            ["submit", "--commit", COMMIT, "--version", VERSION, "--out", self.out_dir],
            gh=gh,
            transport=store,
        )
        self.assertEqual(code, 1)
        self.assertIn("199", stderr)
        self.assertIn("--replace-pending", stderr)
        methods = [(r["method"], urllib.parse.urlsplit(r["url"]).path) for r in store.requests]
        self.assertFalse(any(m == "DELETE" for m, _ in methods))
        self.assertFalse(any(m == "POST" and p.endswith("/submissions") for m, p in methods))

        # With --replace-pending: DELETE happens before POST.
        out2 = os.path.join(self.parent, "out2")
        store2 = FakeStoreTransport(pending_id="199")
        code2, _, stderr2, _ = self.run_cli(
            ["submit", "--commit", COMMIT, "--version", VERSION, "--out", out2, "--replace-pending"],
            gh=gh,
            transport=store2,
        )
        self.assertEqual(code2, 0, stderr2)
        api_calls = [
            (r["method"], urllib.parse.urlsplit(r["url"]).path)
            for r in store2.requests
            if urllib.parse.urlsplit(r["url"]).hostname == submit.STORE_API_HOST
        ]
        del_idx = api_calls.index(("DELETE", "/v1.0/my/applications/%s/submissions/199" % submit.STORE_APP_ID))
        post_idx = api_calls.index(("POST", "/v1.0/my/applications/%s/submissions" % submit.STORE_APP_ID))
        self.assertLess(del_idx, post_idx)

    def test_last_published_version_equal_or_higher_refused(self):
        for published in ("3.7.1.0", "3.7.2.0", "3.8.0.0"):
            with self.subTest(published=published):
                out_dir = os.path.join(self.parent, "pub_" + published.replace(".", "_"))
                gh = FakeGitHub()
                store = FakeStoreTransport(pending_id="199", last_published_version=published)
                code, _, stderr, _ = self.run_cli(
                    ["submit", "--commit", COMMIT, "--version", VERSION, "--out", out_dir, "--replace-pending"],
                    gh=gh,
                    transport=store,
                )
                self.assertEqual(code, 1)
                self.assertIn("not lower", stderr)
                self.assertFalse(store.deleted_pending, "must not delete pending submission when version check fails")
                self.assertFalse(
                    any(
                        r["method"] == "POST" and urllib.parse.urlsplit(r["url"]).path.endswith("/submissions")
                        for r in store.requests
                    )
                )

    def test_missing_en_us_listing_refused(self):
        gh = FakeGitHub()
        store = FakeStoreTransport(include_en_us=False)
        code, _, stderr, _ = self.run_cli(
            ["submit", "--commit", COMMIT, "--version", VERSION, "--out", self.out_dir],
            gh=gh,
            transport=store,
        )
        self.assertEqual(code, 1)
        self.assertIn("en-us", stderr)
        self.assertIsNone(store.put_submission_body)

    def test_bad_upload_url_refused_before_any_blob_request(self):
        for label, bad_url in (
            ("http_blob", "http://productingestionbin1.blob.core.windows.net/ingestion/id?sig=secret"),
            ("other_host", "https://evil.example.com/ingestion/id?sig=secret"),
            ("suffix_spoof", "https://evilblob.core.windows.net/ingestion/id?sig=secret"),
        ):
            with self.subTest(label):
                out_dir = os.path.join(self.parent, label)
                gh = FakeGitHub()
                store = FakeStoreTransport(file_upload_url=bad_url)
                code, _, stderr, _ = self.run_cli(
                    ["submit", "--commit", COMMIT, "--version", VERSION, "--out", out_dir],
                    gh=gh,
                    transport=store,
                )
                self.assertEqual(code, 1)
                self.assertNotIn("secret", stderr)
                contacted_hosts = {urllib.parse.urlsplit(r["url"]).hostname for r in store.requests}
                self.assertEqual(contacted_hosts, {submit.TOKEN_HOST, submit.STORE_API_HOST})

    def test_redirect_refused(self):
        for host in (submit.TOKEN_HOST, submit.STORE_API_HOST, "productingestionbin1.blob.core.windows.net"):
            with self.subTest(host=host):
                out_dir = os.path.join(self.parent, "redir_" + host.replace(".", "_"))
                gh = FakeGitHub()
                store = FakeStoreTransport(redirect_on=host)
                code, _, stderr, _ = self.run_cli(
                    ["submit", "--commit", COMMIT, "--version", VERSION, "--out", out_dir],
                    gh=gh,
                    transport=store,
                )
                self.assertEqual(code, 1)
                self.assertIn("redirect", stderr.lower())

    def test_commit_failed_exits_1_with_codes_and_writes_json(self):
        gh = FakeGitHub()
        store = FakeStoreTransport(
            status_sequence=[
                {"status": "CommitStarted", "statusDetails": {"errors": [], "warnings": [], "certificationReports": []}},
                {
                    "status": "CommitFailed",
                    "statusDetails": {
                        "errors": [
                            {"code": "PackageValidationFailed", "details": "Package version invalid"},
                            {"code": "MissingFiles", "details": "Missing appx"},
                        ],
                        "warnings": [],
                        "certificationReports": [],
                    },
                },
            ]
        )
        code, _, stderr, _ = self.run_cli(
            ["submit", "--commit", COMMIT, "--version", VERSION, "--out", self.out_dir],
            gh=gh,
            transport=store,
        )
        self.assertEqual(code, 1)
        self.assertIn("CommitFailed", stderr)
        self.assertIn("PackageValidationFailed", stderr)
        self.assertIn("MissingFiles", stderr)
        record = json.loads(Path(self.out_dir, "store-submission-%s.json" % VERSION).read_text(encoding="utf-8"))
        self.assertEqual(record["status"], "CommitFailed")
        self.assertEqual(len(record["status_details"]["errors"]), 2)

    def test_commit_poll_timeout_exits_1(self):
        gh = FakeGitHub()
        store = FakeStoreTransport(
            status_sequence=[
                {"status": "CommitStarted", "statusDetails": {"errors": [], "warnings": [], "certificationReports": []}}
            ]
        )
        code, _, stderr, sleeps = self.run_cli(
            ["submit", "--commit", COMMIT, "--version", VERSION, "--out", self.out_dir],
            gh=gh,
            transport=store,
            poll_interval=30,
            poll_timeout=90,
        )
        self.assertEqual(code, 1)
        self.assertIn("timed out", stderr)
        self.assertEqual(sleeps, [30, 30, 30])
        record = json.loads(Path(self.out_dir, "store-submission-%s.json" % VERSION).read_text(encoding="utf-8"))
        self.assertEqual(record["status"], "CommitStarted")

    def test_cert_notes_non_404_error_is_refused(self):
        gh = FakeGitHub()

        def failing_cert_gh(args):
            if args[:1] == ["api"] and "notes-for-certification.txt" in args[1]:
                return subprocess.CompletedProcess(["gh", *args], 1, stdout="", stderr="gh: Server Error (HTTP 500)")
            return gh(args)

        store = FakeStoreTransport()
        code, _, stderr, _ = self.run_cli(
            ["submit", "--commit", COMMIT, "--version", VERSION, "--out", self.out_dir],
            gh=failing_cert_gh,
            transport=store,
        )
        self.assertEqual(code, 1)
        self.assertIn("500", stderr)
        self.assertEqual(store.requests, [])

    def test_existing_out_refused_before_any_calls(self):
        os.makedirs(self.out_dir)
        gh = FakeGitHub()
        store = FakeStoreTransport()
        code, _, stderr, _ = self.run_cli(
            ["submit", "--commit", COMMIT, "--version", VERSION, "--out", self.out_dir],
            gh=gh,
            transport=store,
        )
        self.assertEqual(code, 1)
        self.assertIn("already exists", stderr)
        self.assertEqual(gh.calls, [])
        self.assertEqual(store.requests, [])

        # Existing file at --out is also refused.
        file_out = os.path.join(self.parent, "existing_file")
        Path(file_out).write_text("x", encoding="utf-8")
        code2, _, stderr2, _ = self.run_cli(
            ["submit", "--commit", COMMIT, "--version", VERSION, "--out", file_out],
            gh=gh,
            transport=store,
        )
        self.assertEqual(code2, 1)
        self.assertIn("already exists", stderr2)
        self.assertEqual(gh.calls, [])

    def test_bad_commit_or_version_exits_2(self):
        gh = FakeGitHub()
        store = FakeStoreTransport()
        for bad_commit in ("abc123", "A" * 40, "g" * 40, ""):
            code, _, _, _ = self.run_cli(
                ["submit", "--commit", bad_commit, "--version", VERSION, "--out", self.out_dir],
                gh=gh,
                transport=store,
            )
            self.assertEqual(code, 2, "expected exit 2 for commit %r" % bad_commit)
        for bad_version in ("v3.7.1", "3.7", "3.7.1.0", "3.7.1-rc1", "abc", ""):
            code, _, _, _ = self.run_cli(
                ["submit", "--commit", COMMIT, "--version", bad_version, "--out", self.out_dir],
                gh=gh,
                transport=store,
            )
            self.assertEqual(code, 2, "expected exit 2 for version %r" % bad_version)
        self.assertEqual(gh.calls, [])
        self.assertEqual(store.requests, [])

    def test_non_guid_tenant_id_refused_before_token_request(self):
        gh = FakeGitHub()
        store = FakeStoreTransport()
        env = dict(_valid_env(), **{submit.ENV_TENANT_ID: "not-a-guid/../../evil"})
        code, _, stderr, _ = self.run_cli(
            ["submit", "--commit", COMMIT, "--version", VERSION, "--out", self.out_dir],
            env=env,
            gh=gh,
            transport=store,
        )
        self.assertEqual(code, 1)
        self.assertIn("GUID", stderr)
        self.assertEqual(store.requests, [])


class RedactionAndDryRunTest(StoreSubmitTestBase):
    def test_token_error_redacts_secret_and_client_id(self):
        gh = FakeGitHub()
        encoded_secret = urllib.parse.quote(CLIENT_SECRET, safe="")
        token_err = submit.HttpResponse(
            401,
            {"Content-Type": "application/json"},
            json.dumps({
                "error": "invalid_client",
                "error_description": (
                    "Bad client %s with secret %s and encoded %s"
                    % (CLIENT_ID, CLIENT_SECRET, encoded_secret)
                ),
            }).encode("utf-8"),
        )
        store = FakeStoreTransport(token_response=token_err)
        code, stdout, stderr, _ = self.run_cli(
            ["submit", "--commit", COMMIT, "--version", VERSION, "--out", self.out_dir],
            gh=gh,
            transport=store,
        )
        self.assertEqual(code, 1)
        self.assertIn("invalid_client", stderr)
        self.assertIn("[REDACTED]", stderr)
        all_output = stdout + "\n" + stderr + "\n" + _collect_all_out_text(self.out_dir)
        for sensitive in (CLIENT_SECRET, encoded_secret, CLIENT_ID):
            self.assertNotIn(sensitive, all_output)

    def test_blob_error_redacts_sas_url_and_signature(self):
        gh = FakeGitHub()
        blob_err = submit.HttpResponse(
            403,
            {"Content-Type": "text/plain"},
            ("AuthenticationFailed for %s (sig=%s)" % (SAS_URL, SAS_SIG_RAW)).encode("utf-8"),
        )
        store = FakeStoreTransport(blob_error=blob_err)
        code, stdout, stderr, _ = self.run_cli(
            ["submit", "--commit", COMMIT, "--version", VERSION, "--out", self.out_dir],
            gh=gh,
            transport=store,
        )
        self.assertEqual(code, 1)
        self.assertIn("[REDACTED]", stderr)
        all_output = stdout + "\n" + stderr + "\n" + _collect_all_out_text(self.out_dir)
        for sensitive in (SAS_URL, SAS_SIG_RAW, "abc+def/ghi=", ACCESS_TOKEN, CLIENT_SECRET, CLIENT_ID):
            self.assertNotIn(sensitive, all_output)

    def test_dry_run_makes_zero_store_requests_without_secrets(self):
        gh = FakeGitHub()
        store = FakeStoreTransport()
        code, stdout, stderr, _ = self.run_cli(
            ["submit", "--commit", COMMIT, "--version", VERSION, "--out", self.out_dir, "--dry-run"],
            env={},
            gh=gh,
            transport=store,
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(store.requests, [])
        self.assertIn("dry run", stdout)
        plan_path = os.path.join(self.out_dir, "plan.json")
        self.assertTrue(os.path.isfile(plan_path))
        plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["version"], VERSION)
        self.assertEqual(plan["commit"], COMMIT)
        self.assertEqual(plan["publish_mode"], "Manual")
        self.assertEqual(plan["package"]["file"], "myflames-3.7.1-windows-x64-store.appx")
        self.assertEqual(plan["certification_notes"], "myflames desktop app.\nNo account required.")
        self.assertLessEqual(len(plan["release_notes"]), submit.MAX_RELEASE_NOTES_CHARS)
        self.assertTrue(plan["release_notes"].endswith("Full release notes: https://github.com/vgrippa/myflames/releases/tag/v3.7.1"))


class StatusCommandTest(StoreSubmitTestBase):
    def test_status_reads_pending_submission_and_writes_redacted_json(self):
        store = FakeStoreTransport(
            pending_id="255",
            status_sequence=[
                {
                    "status": "Certification",
                    "statusDetails": {
                        "errors": [],
                        "warnings": [{"code": "PackageValidationWarning", "details": "Minor warning"}],
                        "certificationReports": [
                            {
                                "date": "2026-12-08T15:00:00Z",
                                "reportUrl": "https://partner.microsoft.com/reports/255",
                            }
                        ],
                    },
                }
            ],
        )
        code, stdout, stderr, _ = self.run_cli(
            ["status", "--out", self.out_dir],
            transport=store,
        )
        self.assertEqual(code, 0, stderr)
        self.assertIn("255", stdout)
        self.assertIn("Certification", stdout)
        self.assertIn("PackageValidationWarning", stdout)
        self.assertIn("https://partner.microsoft.com/reports/255", stdout)
        status_file = os.path.join(self.out_dir, "store-status.json")
        data = json.loads(Path(status_file).read_text(encoding="utf-8"))
        self.assertEqual(data["submission_kind"], "pending")
        self.assertEqual(data["submission_id"], "255")
        self.assertEqual(data["status"], "Certification")
        self.assertEqual(len(data["status_details"]["certification_reports"]), 1)
        all_output = stdout + "\n" + stderr + "\n" + _collect_all_out_text(self.out_dir)
        for sensitive in (CLIENT_SECRET, CLIENT_ID, ACCESS_TOKEN):
            self.assertNotIn(sensitive, all_output)

    def test_status_falls_back_to_last_published_when_no_pending(self):
        store = FakeStoreTransport(
            pending_id=None,
            status_sequence=[{"status": "Published", "statusDetails": {"errors": [], "warnings": [], "certificationReports": []}}],
        )
        code, stdout, stderr, _ = self.run_cli(["status", "--out", self.out_dir], transport=store)
        self.assertEqual(code, 0, stderr)
        self.assertIn("Published", stdout)
        data = json.loads(Path(self.out_dir, "store-status.json").read_text(encoding="utf-8"))
        self.assertEqual(data["submission_kind"], "last_published")
        self.assertEqual(data["submission_id"], "100")

    def test_status_existing_out_refused_before_any_store_request(self):
        os.makedirs(self.out_dir)
        store = FakeStoreTransport()
        code, _, stderr, _ = self.run_cli(["status", "--out", self.out_dir], transport=store)
        self.assertEqual(code, 1)
        self.assertIn("already exists", stderr)
        self.assertEqual(store.requests, [])


if __name__ == "__main__":
    unittest.main()
