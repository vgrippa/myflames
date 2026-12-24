"""scripts/release_source_archive.py: attach the pinned MySQL source archive to a release.

A fake gh runner stands in for GitHub and a fake transport for cdn.mysql.com;
nothing reads the network or the real ~/.myflames.

Run:
  python3 -m unittest discover -s test -p "test_release_source_archive.py" -v
"""
import base64
import contextlib
import hashlib
import http.client
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("release_source_archive",
                                               str(REPO / "scripts" / "release_source_archive.py"))
rsa = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rsa)

NAME = "mysql-8.4.13.tar.gz"
URL = "https://cdn.mysql.com/Downloads/MySQL-8.4/" + NAME
DATA = b"unmodified MySQL source " * 4096
PIN = hashlib.sha256(DATA).hexdigest()
LINE = ("%s  %s\n" % (PIN, NAME)).encode("ascii")
DRAFT_COMMIT = "d" * 40


def lock(**source):
    body = {"tag": "https://github.com/mysql/mysql-server/tree/mysql-8.4.13", "archive": URL,
            "size": len(DATA), "sha256": PIN}
    for key, value in source.items():
        if value is None:
            body.pop(key, None)
        else:
            body[key] = value
    return {"schema_version": "mysql-client-lock-1.0", "version": "8.4.13", "source": body}


def asset(asset_id, name, data, state="uploaded", digest=True):
    item = {"id": asset_id, "name": name, "size": len(data), "state": state}
    if digest is True:
        item["digest"] = "sha256:" + hashlib.sha256(data).hexdigest()
    elif digest:
        item["digest"] = digest
    return item


def release(release_id, tag, assets=(), draft=False, published="2026-12-01T00:00:00Z", target="master"):
    return {"id": release_id, "tag_name": tag, "draft": draft, "prerelease": False,
            "published_at": None if draft else published, "target_commitish": target,
            "immutable": False, "assets": list(assets)}


def attached(release_id, archive=DATA, line=LINE):
    """Both source files, as an earlier release carries them."""
    return [asset(release_id * 10 + 1, NAME, archive), asset(release_id * 10 + 2, NAME + ".sha256", line)]


MASTER_SHA = "e" * 40
OFF_MASTER = "f" * 40


def commit_of(name):
    """The commit a fixture tag or branch points to: a stable 40-hex value per name."""
    if rsa.COMMIT_RE.fullmatch(name):
        return name
    if name == "master":
        return MASTER_SHA
    return hashlib.sha1(name.encode("utf-8")).hexdigest()


class FakeGh:
    """GitHub through `gh`, enough for the script: releases, tags, commits, master
    ancestry, contents, assets, download and upload."""

    def __init__(self, releases, locks=None, downloads=None, upload_digest=None, pages=1, tags=None,
                 refs=None, off_master=(), upload_state=None, download_hook=None):
        self.releases = releases
        # Locks are given by tag or branch name and served at that name's commit.
        self.locks = {commit_of(name): body for name, body in (locks or {}).items()}
        # Published releases have their tag; drafts have none unless a test adds it.
        self.tags = dict(tags) if tags is not None else {
            item["tag_name"]: commit_of(item["tag_name"]) for item in releases if not item["draft"]}
        self.annotated = {}
        self.refs = dict(refs or {})
        self.off_master = set(off_master)
        self.contents = {}
        for item in releases:
            for entry in item["assets"]:
                self.contents[entry["id"]] = LINE if entry["name"].endswith(".sha256") else DATA
        self.downloads = downloads or {}
        self.download_hook = download_hook
        self.upload_digest = upload_digest or {}
        self.upload_state = upload_state or {}
        self.pages = pages
        # Answers that replace the fake's own for an exact API path (under repos/vgrippa/myflames/).
        self.answers = {}
        self.calls = []
        self.next_id = 9000

    def by_id(self, release_id):
        return next(item for item in self.releases if item["id"] == release_id)

    def by_tag(self, tag):
        return next(item for item in self.releases if item["tag_name"] == tag)

    def ok(self, stdout=""):
        return subprocess.CompletedProcess(["gh"], 0, stdout, "")

    def fail(self, stderr):
        return subprocess.CompletedProcess(["gh"], 1, "", stderr)

    def api(self, endpoint):
        prefix = "repos/vgrippa/myflames/"
        assert endpoint.startswith(prefix), endpoint
        path = endpoint[len(prefix):]
        if path in self.answers:
            return self.answers[path]
        if path.startswith("git/ref/tags/"):
            tag = path[len("git/ref/tags/"):]
            if tag not in self.tags:
                return self.fail("gh: Not Found (HTTP 404)")
            target = self.tags[tag]
            obj = target if isinstance(target, dict) else {"type": "commit", "sha": target}
            return self.ok(json.dumps({"ref": "refs/tags/" + tag, "object": obj}))
        if path.startswith("git/tags/"):
            return self.ok(json.dumps({"object": self.annotated[path[len("git/tags/"):]]}))
        if path == "git/ref/heads/master":
            return self.ok(json.dumps({"ref": "refs/heads/master", "object": {"type": "commit", "sha": MASTER_SHA}}))
        if path.startswith("commits/"):
            ref = path[len("commits/"):]
            if ref in self.refs:
                return self.ok(json.dumps({"sha": self.refs[ref]}))
            if rsa.COMMIT_RE.fullmatch(ref) or ref == "master":
                return self.ok(json.dumps({"sha": commit_of(ref)}))
            return self.fail("gh: No commit found for SHA: %s (HTTP 422)" % ref)
        if path.startswith("compare/"):
            commit, master = path[len("compare/"):].split("...")
            assert master == MASTER_SHA, master
            if commit in self.off_master:
                return self.ok(json.dumps({"status": "diverged", "merge_base_commit": {"sha": OFF_MASTER}}))
            return self.ok(json.dumps({"status": "identical" if commit == MASTER_SHA else "ahead",
                                       "merge_base_commit": {"sha": commit}}))
        if path.startswith("contents/"):
            name, _, ref = path[len("contents/"):].partition("?ref=")
            assert name == "apps/desktop/mysql-client.lock.json", name
            if ref not in self.locks:
                return self.fail("gh: Not Found (HTTP 404)")
            raw = json.dumps(self.locks[ref]).encode("utf-8")
            return self.ok(json.dumps({"type": "file", "encoding": "base64",
                                       "content": base64.b64encode(raw).decode("ascii")}))
        if path.startswith("releases/"):
            return self.ok(json.dumps(self.by_id(int(path.rsplit("/", 1)[1]))))
        raise AssertionError("unexpected gh api call %r" % endpoint)

    def __call__(self, args, timeout=None):
        self.calls.append(list(args))
        assert timeout is not None and timeout <= rsa.TRANSFER_TIMEOUT, timeout
        if args[:2] == ["api", "--paginate"]:
            assert args[2] == "repos/vgrippa/myflames/releases?per_page=100", args
            if getattr(self, "list_error", None):
                return self.fail(self.list_error)
            size = max(1, -(-len(self.releases) // self.pages))
            chunks = [self.releases[i:i + size] for i in range(0, len(self.releases), size)] or [[]]
            return self.ok("\n".join(json.dumps(chunk) for chunk in chunks))
        if args[:3] == ["api", "-H", "Accept: application/octet-stream"]:
            asset_id = int(args[3].rsplit("/", 1)[1])
            return self.ok(self.contents[asset_id].decode("utf-8"))
        if args[0] == "api" and len(args) == 2:
            return self.api(args[1])
        if args[:2] == ["release", "download"]:
            tag, folder = args[2], args[args.index("--dir") + 1]
            assert args[3:5] == ["-R", "vgrippa/myflames"], args
            name = args[args.index("--pattern") + 1]
            if self.download_hook is not None:
                self.download_hook(tag, folder, name)
            else:
                with open(os.path.join(folder, name), "wb") as handle:
                    handle.write(self.downloads.get(tag, DATA))
            return self.ok()
        if args[:2] == ["release", "upload"]:
            assert args[3:5] == ["-R", "vgrippa/myflames"], args
            assert "--clobber" not in args
            target = self.by_tag(args[2])
            for path in args[5:]:
                with open(path, "rb") as handle:
                    data = handle.read()
                name = os.path.basename(path)
                assert name not in [entry["name"] for entry in target["assets"]], name
                self.next_id += 1
                target["assets"].append(asset(self.next_id, name, data, state=self.upload_state.get(name, "uploaded"),
                                              digest=self.upload_digest.get(name, True)))
                self.contents[self.next_id] = data
            return self.ok()
        raise AssertionError("unexpected gh call %r" % (args,))

    def api_calls(self):
        return [call for call in self.calls if call[0] == "api"]

    def uploads(self):
        return [call for call in self.calls if call[:2] == ["release", "upload"]]

    def downloads_made(self):
        return [call for call in self.calls if call[:2] == ["release", "download"]]

    def lock_reads(self):
        return [call[1] for call in self.calls if call[0] == "api" and "/contents/" in call[-1]]


class FakeResponse:
    def __init__(self, data, status=200, url=URL, length=True, read_error=None):
        self.read_error = read_error
        self.body = io.BytesIO(data)
        self.status = status
        self.url = url
        self.headers = {"Content-Length": str(len(data))} if length is True else ({} if length is None else
                                                                                   {"Content-Length": length})
        self.closed = False

    def read(self, size=-1):
        if self.read_error is not None and self.body.tell() > 0:
            raise self.read_error
        return self.body.read(size)

    def geturl(self):
        return self.url

    def close(self):
        self.closed = True


class FakeCdn:
    def __init__(self, data=DATA, open_error=None, **response):
        self.data = data
        self.open_error = open_error
        self.response = response
        self.calls = []

    def __call__(self, url, timeout):
        self.calls.append(url)
        if self.open_error is not None:
            raise self.open_error
        self.last = FakeResponse(self.data, **self.response)
        return self.last


class ReleaseSourceArchiveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.runs = 0

    def run_script(self, gh, *extra, cdn=None, tag="v3.7.1"):
        self.runs += 1
        out_dir = os.path.join(self.tmp, "out%d" % self.runs)
        printed, errors = io.StringIO(), io.StringIO()
        cdn = cdn if cdn is not None else FakeCdn()
        with contextlib.redirect_stderr(errors):
            code = rsa.main(["--release", tag, "--out", out_dir] + list(extra), gh=gh, open_url=cdn,
                            sleep=lambda seconds: None, out=printed)
        record_path = os.path.join(out_dir, rsa.RECORD_NAME)
        record = None
        if os.path.exists(record_path):
            with open(record_path, encoding="utf-8") as handle:
                record = json.load(handle)
        return code, printed.getvalue(), errors.getvalue(), record

    def published(self, assets=(), upload_state=None, download_hook=None, **locks):
        """v3.7.1 published (no files yet) beside an older v3.7.0 that carries them."""
        gh = FakeGh([release(2, "v3.7.1", assets, published="2026-12-09T00:00:00Z"),
                     release(1, "v3.7.0", attached(1), published="2026-12-01T00:00:00Z")],
                    locks=dict({"v3.7.1": lock()}, **locks), upload_state=upload_state, download_hook=download_hook)
        return gh

    # 3. already attached

    def test_already_attached_and_matching_uploads_nothing(self):
        gh = self.published(attached(2))
        code, printed, errors, record = self.run_script(gh)
        self.assertEqual(code, 0, errors)
        self.assertIn("outcome: already attached", printed)
        self.assertEqual(gh.uploads(), [])
        self.assertEqual(gh.downloads_made(), [])
        self.assertEqual(record["outcome"], "already-attached")
        self.assertEqual(record["archive"]["sha256"], PIN)
        # The .sha256 content was read by asset id, not trusted from its name.
        self.assertIn(["api", "-H", "Accept: application/octet-stream", "repos/vgrippa/myflames/releases/assets/22"],
                      gh.calls)

    def test_existing_asset_with_another_digest_is_refused_and_nothing_uploaded(self):
        other = b"not the pinned archive"
        cases = {
            "archive digest": [asset(21, NAME, DATA, digest="sha256:" + "e" * 64)],
            "archive without digest": [asset(21, NAME, DATA, digest=None)],
            "archive half uploaded": [asset(21, NAME, DATA, state="starter")],
            "checksum line": [asset(22, NAME + ".sha256", LINE.replace(b"  mysql", b"  MYSQL"))],
            "checksum without digest": [asset(22, NAME + ".sha256", LINE, digest=None)],
            "checksum digest": [asset(22, NAME + ".sha256", LINE, digest="sha256:" + "e" * 64)],
            "checksum content": [asset(22, NAME + ".sha256", LINE)],
            "checksum size": [asset(22, NAME + ".sha256", LINE + b"\n")],
            "both": [asset(21, NAME, other), asset(22, NAME + ".sha256", b"x" * len(LINE))],
        }
        for label, assets in cases.items():
            with self.subTest(label):
                gh = self.published(assets)
                for entry in assets:
                    gh.contents[entry["id"]] = other if entry["name"] == NAME else (
                        LINE.replace(b"  mysql", b"  MYSQL") if label == "checksum line" else
                        LINE.replace(b"\n", b"\r") if label == "checksum content" else
                        LINE if label == "checksum digest" else b"x" * len(LINE))
                code, printed, errors, record = self.run_script(gh)
                self.assertEqual(code, 1, printed)
                self.assertIn("never replaces or deletes an asset", errors)
                self.assertEqual(gh.uploads(), [])
                self.assertEqual(gh.downloads_made(), [])
                self.assertEqual(record["outcome"], "refused")
                self.assertTrue(record["details"])

    # 4. getting the archive

    def test_copies_from_the_newest_published_release_whose_digest_matches(self):
        gh = FakeGh([release(4, "v3.7.1", draft=True, target=DRAFT_COMMIT),
                     # Newer, same size, other bytes: only its digest tells it apart.
                     release(3, "v3.6.9", [asset(31, NAME, DATA[:-1] + b"X")], published="2026-12-05T00:00:00Z"),
                     release(2, "v3.7.0", attached(2), published="2026-12-01T00:00:00Z"),
                     release(1, "v3.6.0", attached(1), published="2026-11-29T00:00:00Z")],
                    locks={DRAFT_COMMIT: lock()}, pages=3)
        code, printed, errors, record = self.run_script(gh)
        self.assertEqual(code, 0, errors)
        self.assertEqual(len(gh.downloads_made()), 1)
        self.assertEqual(gh.downloads_made()[0][2], "v3.7.0")
        self.assertEqual(record["source"], "release v3.7.0")
        self.assertIn("source: release v3.7.0", printed)
        [upload] = gh.uploads()
        self.assertEqual([os.path.basename(path) for path in upload[5:]], [NAME, NAME + ".sha256"])
        names = {entry["name"]: entry for entry in gh.by_id(4)["assets"]}
        self.assertEqual(names[NAME]["digest"], "sha256:" + PIN)
        self.assertEqual(gh.contents[names[NAME + ".sha256"]["id"]], LINE)
        self.assertEqual(len(LINE), 86)
        self.assertEqual(record["outcome"], "attached")
        self.assertEqual([item["name"] for item in record["uploaded"]], [NAME, NAME + ".sha256"])

    def test_without_an_earlier_release_it_downloads_from_the_cdn(self):
        gh = FakeGh([release(1, "v3.7.1")], locks={"v3.7.1": lock()})
        cdn = FakeCdn()
        code, printed, errors, record = self.run_script(gh, cdn=cdn)
        self.assertEqual(code, 0, errors)
        self.assertEqual(cdn.calls, [URL])
        self.assertTrue(cdn.last.closed)
        self.assertEqual(gh.downloads_made(), [])
        self.assertEqual(record["source"], "cdn.mysql.com")
        self.assertEqual(len(gh.uploads()), 1)
        self.assertEqual(record["outcome"], "attached")

    def test_only_the_missing_checksum_is_written_from_the_pin(self):
        gh = self.published([asset(21, NAME, DATA)])
        code, printed, errors, record = self.run_script(gh)
        self.assertEqual(code, 0, errors)
        self.assertEqual(gh.downloads_made(), [])
        [upload] = gh.uploads()
        self.assertEqual([os.path.basename(path) for path in upload[5:]], [NAME + ".sha256"])
        self.assertEqual(record["source"], "the attached archive")

    def test_bytes_that_do_not_match_the_pin_are_refused_before_any_upload(self):
        cases = {
            "release copy": (dict(downloads={"v3.7.0": DATA[:-1] + b"X"}), FakeCdn(), "sha256"),
            "release copy short": (dict(downloads={"v3.7.0": DATA[:-1]}), FakeCdn(), "bytes"),
            "cdn bytes": (None, FakeCdn(DATA[:-1] + b"X"), "sha256"),
            "cdn longer, no length": (None, FakeCdn(DATA + b"extra", length=None), "more than"),
            "cdn length": (None, FakeCdn(length="5"), "announced 5 bytes"),
            "cdn status": (None, FakeCdn(status=203), "HTTP 203"),
            "cdn other host": (None, FakeCdn(url="https://evil.example/" + NAME), "evil.example"),
        }
        for label, (gh_options, cdn, reason) in cases.items():
            with self.subTest(label):
                if gh_options is None:
                    gh = FakeGh([release(1, "v3.7.1")], locks={"v3.7.1": lock()})
                else:
                    gh = self.published()
                    gh.downloads = gh_options["downloads"]
                code, printed, errors, record = self.run_script(gh, cdn=cdn)
                self.assertEqual(code, 1, printed)
                self.assertIn(reason, errors)
                self.assertEqual(gh.uploads(), [])
                self.assertEqual(record["outcome"], "refused")

    def test_cdn_redirects_stay_on_cdn_mysql_com_over_https(self):
        handler = rsa.SameHostRedirect()
        request = urllib.request.Request(URL)
        followed = handler.redirect_request(request, None, 302, "Found", {}, URL.replace("MySQL-8.4", "x"))
        self.assertEqual(followed.full_url, URL.replace("MySQL-8.4", "x"))
        for target in ("https://evil.example/" + NAME, "http://cdn.mysql.com/" + NAME,
                       "https://cdn.mysql.com.evil.example/" + NAME, "https://user@cdn.mysql.com/" + NAME):
            with self.subTest(target), self.assertRaises(rsa.Refused):
                handler.redirect_request(request, None, 302, "Found", {}, target)

    # 2. the lock at the release's commit, which must be on master

    LOCK_AT = "repos/vgrippa/myflames/contents/apps/desktop/mysql-client.lock.json?ref="

    def test_a_published_release_reads_the_lock_at_its_tag_commit(self):
        gh = self.published(attached(2))
        code, printed, errors, record = self.run_script(gh)
        self.assertEqual(code, 0, errors)
        self.assertEqual(gh.lock_reads(), [self.LOCK_AT + commit_of("v3.7.1")])
        self.assertEqual(record["lock"], {"path": "apps/desktop/mysql-client.lock.json", "ref": "v3.7.1",
                                          "commit": commit_of("v3.7.1")})
        self.assertIn(["api", "repos/vgrippa/myflames/compare/%s...%s" % (commit_of("v3.7.1"), MASTER_SHA)],
                      gh.calls)

    def test_an_annotated_tag_is_peeled_to_its_commit(self):
        gh = self.published(attached(2))
        gh.tags["v3.7.1"] = {"type": "tag", "sha": "a" * 40}
        gh.annotated["a" * 40] = {"type": "commit", "sha": commit_of("v3.7.1")}
        code, printed, errors, record = self.run_script(gh)
        self.assertEqual(code, 0, errors)
        self.assertEqual(record["lock"]["commit"], commit_of("v3.7.1"))

    def test_a_draft_without_its_tag_reads_the_lock_at_its_target_commitish(self):
        gh = FakeGh([release(1, "v3.7.1", attached(1), draft=True, target=DRAFT_COMMIT)],
                    locks={DRAFT_COMMIT: lock(), "v3.7.1": lock(sha256="0" * 64)})
        code, printed, errors, record = self.run_script(gh)
        self.assertEqual(code, 0, errors)
        self.assertEqual(gh.lock_reads(), [self.LOCK_AT + DRAFT_COMMIT])
        self.assertEqual(record["lock"]["ref"], DRAFT_COMMIT)
        self.assertEqual(record["lock"]["commit"], DRAFT_COMMIT)
        self.assertTrue(record["draft"])

    def test_a_draft_whose_tag_exists_reads_the_lock_at_the_tag_commit(self):
        gh = FakeGh([release(1, "v3.7.1", attached(1), draft=True, target="master")],
                    locks={"v3.7.1": lock(), "master": lock(sha256="0" * 64)}, tags={"v3.7.1": commit_of("v3.7.1")})
        code, printed, errors, record = self.run_script(gh)
        self.assertEqual(code, 0, errors)
        self.assertEqual(gh.lock_reads(), [self.LOCK_AT + commit_of("v3.7.1")])
        self.assertEqual(record["lock"]["ref"], "v3.7.1")
        self.assertFalse(any(call[1].startswith("repos/vgrippa/myflames/commits/") for call in gh.api_calls()))

    def test_a_draft_targeting_master_resolves_to_masters_commit(self):
        gh = FakeGh([release(1, "v3.7.1", attached(1), draft=True, target="master")], locks={"master": lock()})
        code, printed, errors, record = self.run_script(gh)
        self.assertEqual(code, 0, errors)
        self.assertIn(["api", "repos/vgrippa/myflames/commits/master"], gh.calls)
        self.assertEqual(record["lock"], {"path": "apps/desktop/mysql-client.lock.json", "ref": "master",
                                          "commit": MASTER_SHA})
        self.assertEqual(gh.lock_reads(), [self.LOCK_AT + MASTER_SHA])

    def test_a_short_sha_or_pull_ref_is_resolved_and_must_be_on_master(self):
        pull_commit = "b" * 40
        cases = {"abc1234": (DRAFT_COMMIT, 0), "refs/pull/12/head": (pull_commit, 1)}
        for target, (commit, expected) in cases.items():
            with self.subTest(target):
                gh = FakeGh([release(1, "v3.7.1", attached(1), draft=True, target=target)],
                            locks={DRAFT_COMMIT: lock(), pull_commit: lock()}, refs={target: commit},
                            off_master=[pull_commit])
                code, printed, errors, record = self.run_script(gh)
                self.assertEqual(code, expected, errors)
                self.assertIn(["api", "repos/vgrippa/myflames/commits/" + target], gh.calls)
                self.assertEqual(record["lock"]["commit"], commit)
                if expected:
                    self.assertIn("is not on master", errors)
                    self.assertEqual(gh.lock_reads(), [])
        # A target that resolves to nothing is refused.
        gh = FakeGh([release(1, "v3.7.1", draft=True, target="no-such-branch")])
        code, printed, errors, record = self.run_script(gh)
        self.assertEqual(code, 1)
        self.assertIn("No commit found", errors)
        self.assertEqual(gh.lock_reads(), [])

    def test_a_release_whose_commit_is_not_on_master_is_refused(self):
        for draft in (False, True):
            with self.subTest(draft=draft):
                target = DRAFT_COMMIT
                gh = FakeGh([release(1, "v3.7.1", draft=draft, target=target)],
                            locks={"v3.7.1": lock(), DRAFT_COMMIT: lock()},
                            off_master=[commit_of("v3.7.1"), DRAFT_COMMIT])
                code, printed, errors, record = self.run_script(gh)
                self.assertEqual(code, 1)
                self.assertIn("is not on master", errors)
                self.assertEqual(gh.lock_reads(), [])
                self.assertEqual(gh.uploads(), [])
                self.assertEqual(gh.downloads_made(), [])

    def test_a_tag_answer_for_another_ref_is_refused(self):
        gh = self.published(attached(2))
        gh.answers["git/ref/tags/v3.7.1"] = gh.ok(json.dumps(
            {"ref": "refs/tags/v3.7.10", "object": {"type": "commit", "sha": commit_of("v3.7.1")}}))
        code, printed, stderr, record = self.run_script(gh)
        self.assertEqual(code, 1)
        self.assertIn("cannot read the tag v3.7.1", stderr)
        self.assertEqual(gh.lock_reads(), [])

    def test_an_annotated_tag_with_a_bad_object_sha_is_refused(self):
        for sha in ("../../x", "a" * 39, "A" * 40):
            with self.subTest(sha=sha):
                gh = self.published(attached(2))
                gh.tags["v3.7.1"] = {"type": "tag", "sha": sha}
                code, printed, stderr, record = self.run_script(gh)
                self.assertEqual(code, 1)
                self.assertIn("invalid object SHA", stderr)
                self.assertFalse(any("/git/tags/" in call[-1] for call in gh.api_calls()))

    def test_a_target_commitish_with_dot_dot_is_refused_before_the_commits_api(self):
        gh = FakeGh([release(1, "v3.7.1", draft=True, target="release..x")], refs={"release..x": DRAFT_COMMIT},
                    locks={DRAFT_COMMIT: lock()})
        code, printed, stderr, record = self.run_script(gh)
        self.assertEqual(code, 1)
        self.assertIn("no usable target_commitish", stderr)
        self.assertFalse(any("/commits/" in call[-1] for call in gh.api_calls()))

    def test_a_commits_answer_that_is_not_a_full_sha_is_refused(self):
        for answer in ("abc1234", "D" * 40, None):
            with self.subTest(answer=answer):
                gh = FakeGh([release(1, "v3.7.1", attached(1), draft=True, target="topic")],
                            refs={"topic": answer}, locks={"topic": lock()})
                code, printed, stderr, record = self.run_script(gh)
                self.assertEqual(code, 1)
                self.assertIn("does not resolve to a commit", stderr)
                self.assertEqual(gh.lock_reads(), [])

    def test_a_tag_lookup_failure_other_than_404_never_falls_back_to_the_target(self):
        for stderr_text in ("gh: Server Error (HTTP 502)", "gh: Forbidden (HTTP 403)", "error connecting to api.github.com"):
            with self.subTest(stderr_text):
                gh = FakeGh([release(1, "v3.7.1", attached(1), draft=True, target=DRAFT_COMMIT)],
                            locks={DRAFT_COMMIT: lock()})
                gh.answers["git/ref/tags/v3.7.1"] = gh.fail(stderr_text)
                code, printed, stderr, record = self.run_script(gh)
                self.assertEqual(code, 1)
                self.assertIn("git/ref/tags/v3.7.1 failed", stderr)
                self.assertFalse(any("/commits/" in call[-1] for call in gh.api_calls()))
                self.assertEqual(gh.lock_reads(), [])
        # A 404 means the tag does not exist yet: the draft's target is used.
        gh = FakeGh([release(1, "v3.7.1", attached(1), draft=True, target=DRAFT_COMMIT)], locks={DRAFT_COMMIT: lock()})
        gh.answers["git/ref/tags/v3.7.1"] = gh.fail("gh: Not Found (HTTP 404)")
        code, printed, stderr, record = self.run_script(gh)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(record["lock"]["commit"], DRAFT_COMMIT)

    def test_a_published_release_without_its_tag_is_refused(self):
        gh = self.published(attached(2))
        del gh.tags["v3.7.1"]
        code, printed, errors, record = self.run_script(gh)
        self.assertEqual(code, 1)
        self.assertIn("has no tag v3.7.1", errors)

    def test_a_draft_target_that_is_not_a_ref_is_refused(self):
        for target in ("../../etc", "", None, "-x"):
            with self.subTest(target):
                gh = FakeGh([release(1, "v3.7.1", draft=True, target=target)], locks={})
                code, printed, errors, record = self.run_script(gh)
                self.assertEqual(code, 1)
                self.assertIn("target_commitish", errors)
                self.assertFalse(any("/commits/" in call[-1] for call in gh.api_calls()))

    def test_lock_without_sha256_is_refused(self):
        gh = self.published(**{"v3.7.1": lock(sha256=None, size=None)})
        code, printed, errors, record = self.run_script(gh)
        self.assertEqual(code, 1)
        self.assertIn("pins no source.sha256", errors)
        self.assertIn("pin the archive first", errors)
        self.assertEqual(gh.uploads(), [])
        self.assertEqual(gh.downloads_made(), [])

    def test_a_lock_that_is_not_strict_is_refused(self):
        cases = {
            "other host": lock(archive="https://example.com/Downloads/MySQL-8.4/" + NAME),
            "http": lock(archive=URL.replace("https:", "http:")),
            "port": lock(archive=URL.replace("cdn.mysql.com", "cdn.mysql.com:8443")),
            "query": lock(archive=URL + "?x=1"),
            "other version": lock(archive=URL.replace("8.4.13", "8.4.14")),
            "newline": lock(archive=URL.replace("/mysql-8.4", "\n/mysql-8.4")),
            "tab": lock(archive=URL.replace("Downloads", "Down\tloads")),
            "carriage return": lock(archive=URL + "\r"),
            "digest case": lock(sha256=PIN.upper()),
            "size": lock(size=0),
            "size bool": lock(size=True),
            "no size": lock(size=None),
        }
        for label, body in cases.items():
            with self.subTest(label):
                gh = self.published(**{"v3.7.1": body})
                cdn = FakeCdn()
                code, printed, errors, record = self.run_script(gh, cdn=cdn)
                self.assertEqual(code, 1, printed)
                self.assertIn("mysql-client.lock.json at %s (v3.7.1, on master)" % commit_of("v3.7.1"), errors)
                self.assertEqual(gh.uploads(), [])
                self.assertEqual(cdn.calls, [])

    def test_a_url_with_control_characters_is_refused_at_the_pin(self):
        # urlsplit drops tab, CR and LF, so only the raw-text check refuses these.
        for url in (URL.replace("/mysql-8.4", "\n/mysql-8.4"), URL.replace("Downloads", "Down\tloads")):
            with self.subTest(url=url), self.assertRaises(rsa.Refused) as caught:
                rsa.parse_pin(lock(archive=url), "test lock")
            self.assertIn("plain https://cdn.mysql.com/ address", str(caught.exception))

    # 1. the release

    def test_bad_tag_is_refused_before_any_gh_call(self):
        for tag in ("3.7.1", "v3.7", "v3.7.1\n", "v3.7.1-rc1", "v3.7.1 ", "v٣.7.1", "-v3.7.1", "v3.7.1/../x"):
            with self.subTest(tag=tag):
                gh = FakeGh([])
                code, printed, errors, record = self.run_script(gh, tag=tag)
                self.assertEqual(code, 2)
                self.assertEqual(gh.calls, [])

    def test_the_tag_must_name_exactly_one_release(self):
        gh = FakeGh([release(1, "v3.7.0", attached(1))], locks={})
        code, printed, errors, record = self.run_script(gh)
        self.assertEqual(code, 1)
        self.assertIn("no release (drafts included) has the tag v3.7.1", errors)
        gh = FakeGh([release(1, "v3.7.1", draft=True), release(2, "v3.7.1", draft=True)], locks={})
        code, printed, errors, record = self.run_script(gh)
        self.assertEqual(code, 1)
        self.assertIn("2 releases (drafts included) have the tag v3.7.1", errors)
        self.assertEqual(record["outcome"], "refused")

    # 5. upload and re-read

    def test_upload_whose_reread_digest_differs_is_refused(self):
        gh = self.published()
        gh.upload_digest = {NAME: "sha256:" + "f" * 64}
        code, printed, errors, record = self.run_script(gh)
        self.assertEqual(code, 1)
        self.assertIn("GitHub reports sha256:" + "f" * 64 + " for the uploaded " + NAME, errors)
        self.assertEqual(record["outcome"], "refused")
        self.assertNotIn("uploaded", record)

    def test_upload_without_a_digest_after_rereads_is_refused(self):
        gh = self.published()
        gh.upload_digest = {NAME + ".sha256": None}
        slept = []
        out_dir = os.path.join(self.tmp, "nodigest")
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            code = rsa.main(["--release", "v3.7.1", "--out", out_dir], gh=gh, open_url=FakeCdn(),
                            sleep=slept.append, out=io.StringIO())
        self.assertEqual(code, 1)
        self.assertIn("still missing, not fully uploaded or without a digest", errors.getvalue())
        self.assertEqual(slept, [rsa.REREAD_DELAY] * (rsa.REREAD_ATTEMPTS - 1))

    def test_an_immutable_release_is_refused_before_downloading(self):
        gh = self.published()
        gh.by_tag("v3.7.1")["immutable"] = True
        code, printed, errors, record = self.run_script(gh)
        self.assertEqual(code, 1)
        self.assertIn("immutable", errors)
        self.assertEqual(gh.downloads_made(), [])

    # --check

    def test_check_reports_and_never_uploads(self):
        gh = self.published(attached(2))
        code, printed, errors, record = self.run_script(gh, "--check")
        self.assertEqual(code, 0, errors)
        self.assertIn("outcome: already attached", printed)
        self.assertEqual(record["mode"], "check")
        gh = self.published()
        code, printed, errors, record = self.run_script(gh, "--check")
        self.assertEqual(code, 1)
        self.assertIn("not attached yet; the workflow would take the archive from release v3.7.0", printed)
        self.assertEqual(record["outcome"], "missing")
        self.assertEqual(gh.uploads(), [])
        self.assertEqual(gh.downloads_made(), [])

    def test_check_with_a_local_lock_for_a_release_made_before_the_pin(self):
        local = os.path.join(self.tmp, "lock.json")
        with open(local, "w") as handle:
            json.dump(lock(), handle)
        gh = self.published(attached(2), **{"v3.7.1": lock(sha256=None, size=None)})
        code, printed, errors, record = self.run_script(gh, "--check", "--lock", local)
        self.assertEqual(code, 0, errors)
        self.assertIn("outcome: already attached", printed)
        self.assertEqual(record["lock"]["local_file"], os.path.abspath(local))
        # The local lock must name the archive the release's lock names.
        gh = self.published(attached(2), **{"v3.7.1": lock(archive=URL.replace("8.4.13", "8.4.14"))})
        gh.locks[commit_of("v3.7.1")]["version"] = "8.4.14"
        code, printed, errors, record = self.run_script(gh, "--check", "--lock", local)
        self.assertEqual(code, 1)
        self.assertIn("names " + URL.replace("8.4.13", "8.4.14"), errors)
        # Uploads never take a local pin.
        code, printed, errors, record = self.run_script(FakeGh([]), "--lock", local)
        self.assertEqual(code, 2)
        self.assertIn("--lock is only for --check", errors)

    def test_out_must_be_a_new_folder(self):
        existing = os.path.join(self.tmp, "existing")
        os.mkdir(existing)
        gh = FakeGh([])
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            code = rsa.main(["--release", "v3.7.1", "--out", existing], gh=gh, out=io.StringIO())
        self.assertEqual(code, 1)
        self.assertIn("already exists", errors.getvalue())
        self.assertEqual(gh.calls, [])

    def test_record_holds_no_token_or_credentialed_url(self):
        gh = FakeGh([release(1, "v3.7.1")], locks={"v3.7.1": lock()})
        code, printed, errors, record = self.run_script(gh)
        self.assertEqual(code, 0, errors)
        text = json.dumps(record)
        self.assertNotIn("token", text.lower())
        self.assertNotIn("@", text)
        self.assertEqual(record["archive"]["url"], URL)

    def test_default_gh_runner_keeps_bytes_as_they_are(self):
        fake = subprocess.CompletedProcess(["gh"], 0, LINE.replace(b"\n", b"\r\n"), b"")
        original = rsa.subprocess.run
        rsa.subprocess.run = lambda *args, **kwargs: fake
        try:
            done = rsa.default_gh_runner(["api", "x"])
        finally:
            rsa.subprocess.run = original
        self.assertEqual(done.stdout.encode("utf-8"), LINE.replace(b"\n", b"\r\n"))

    # Review fix round (PR #132)

    def test_cdn_transport_errors_are_refusals_without_upload(self):
        errors_to_raise = [http.client.IncompleteRead(b"part", 10), http.client.BadStatusLine("HTTP/9"),
                           http.client.LineTooLong("header line"), urllib.error.URLError("down"),
                           TimeoutError("timed out"), ConnectionResetError("reset")]
        for error in errors_to_raise:
            for where in ("open", "read"):
                with self.subTest(error=type(error).__name__, where=where):
                    gh = FakeGh([release(1, "v3.7.1")], locks={"v3.7.1": lock()})
                    cdn = FakeCdn(open_error=error) if where == "open" else FakeCdn(read_error=error)
                    code, printed, stderr, record = self.run_script(gh, cdn=cdn)
                    self.assertEqual(code, 1, printed)
                    self.assertIn("download from cdn.mysql.com failed: " + type(error).__name__, stderr)
                    self.assertEqual(record["outcome"], "refused")
                    self.assertEqual(gh.uploads(), [])

    def test_cdn_download_past_the_transfer_timeout_is_refused(self):
        ticks = iter(range(0, 10 ** 6, rsa.TRANSFER_TIMEOUT + 1))
        gh = FakeGh([release(1, "v3.7.1")], locks={"v3.7.1": lock()})
        out_dir = os.path.join(self.tmp, "slow")
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            code = rsa.main(["--release", "v3.7.1", "--out", out_dir], gh=gh, open_url=FakeCdn(),
                            sleep=lambda seconds: None, out=io.StringIO(), clock=lambda: next(ticks))
        self.assertEqual(code, 1)
        self.assertIn("did not finish within %d s" % rsa.TRANSFER_TIMEOUT, stderr.getvalue())
        self.assertEqual(gh.uploads(), [])

    def test_an_unexpected_error_writes_an_error_record_with_the_type_only(self):
        def gh(args, timeout=None):
            raise RuntimeError("secret ghs_abcdef in the text")
        code, printed, stderr, record = self.run_script(gh)
        self.assertEqual(code, 1)
        self.assertEqual(record["outcome"], "error")
        self.assertEqual(record["error_type"], "RuntimeError")
        self.assertNotIn("ghs_", json.dumps(record))
        self.assertNotIn("ghs_", stderr)
        self.assertIn("unexpected RuntimeError", stderr)

    def test_the_longest_path_stays_within_the_api_call_budget(self):
        # Three annotated-tag hops, an attached .sha256 to read, and four re-reads.
        gh = self.published([asset(22, NAME + ".sha256", LINE)], upload_state={NAME: "open"})
        gh.tags["v3.7.1"] = {"type": "tag", "sha": "1" * 40}
        gh.annotated.update({"1" * 40: {"type": "tag", "sha": "2" * 40}, "2" * 40: {"type": "tag", "sha": "3" * 40},
                             "3" * 40: {"type": "commit", "sha": commit_of("v3.7.1")}})
        code, printed, stderr, record = self.run_script(gh)
        self.assertEqual(code, 1)
        self.assertIn("not fully uploaded", stderr)
        self.assertEqual(len(gh.api_calls()), rsa.MAX_API_CALLS)
        self.assertEqual(len(gh.downloads_made() + gh.uploads()), 2)
        # One more tag level is refused rather than followed.
        gh = self.published(attached(2))
        gh.tags["v3.7.1"] = {"type": "tag", "sha": "1" * 40}
        gh.annotated.update({"1" * 40: {"type": "tag", "sha": "2" * 40}, "2" * 40: {"type": "tag", "sha": "3" * 40},
                             "3" * 40: {"type": "tag", "sha": "4" * 40}})
        code, printed, stderr, record = self.run_script(gh)
        self.assertEqual(code, 1)
        self.assertIn("does not point to a commit", stderr)

    def test_check_with_a_local_lock_refuses_another_pin_at_the_release(self):
        local = os.path.join(self.tmp, "lock.json")
        with open(local, "w") as handle:
            json.dump(lock(), handle)
        gh = self.published(attached(2), **{"v3.7.1": lock(sha256="0" * 64)})
        code, printed, stderr, record = self.run_script(gh, "--check", "--lock", local)
        self.assertEqual(code, 1)
        self.assertIn("source.sha256 or source.size differ", stderr)

    def test_a_draft_is_never_the_source_of_the_copy(self):
        gh = FakeGh([release(3, "v3.7.1"),
                     release(2, "v3.7.2", attached(2), draft=True, target=DRAFT_COMMIT)],
                    locks={"v3.7.1": lock()})
        cdn = FakeCdn()
        code, printed, stderr, record = self.run_script(gh, cdn=cdn)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(gh.downloads_made(), [])
        self.assertEqual(cdn.calls, [URL])

    def test_an_upload_that_never_reaches_uploaded_is_refused(self):
        gh = self.published(upload_state={NAME + ".sha256": "open"})
        code, printed, stderr, record = self.run_script(gh)
        self.assertEqual(code, 1)
        self.assertIn(NAME + ".sha256 on v3.7.1 is still missing, not fully uploaded", stderr)

    def test_attached_files_with_the_wrong_size_or_state_are_refused(self):
        cases = {
            "archive size": [dict(asset(21, NAME, DATA), size=len(DATA) + 1)],
            "checksum state": [asset(22, NAME + ".sha256", LINE, state="starter")],
            "checksum size": [dict(asset(22, NAME + ".sha256", LINE), size=len(LINE) - 1)],
        }
        for label, assets in cases.items():
            with self.subTest(label):
                gh = self.published(assets)
                code, printed, stderr, record = self.run_script(gh)
                self.assertEqual(code, 1, printed)
                self.assertIn("never replaces or deletes an asset", stderr)
                self.assertEqual(gh.uploads(), [])

    def test_a_download_folder_with_anything_else_is_refused(self):
        def hook(tag, folder, name):
            for file_name, data in ((name, DATA), ("extra.txt", b"x")):
                with open(os.path.join(folder, file_name), "wb") as handle:
                    handle.write(data)
        gh = self.published(download_hook=hook)
        code, printed, stderr, record = self.run_script(gh)
        self.assertEqual(code, 1)
        self.assertIn("not just " + NAME, stderr)
        self.assertEqual(gh.uploads(), [])

    def test_check_on_an_immutable_release_says_the_run_would_refuse(self):
        gh = self.published()
        gh.by_tag("v3.7.1")["immutable"] = True
        code, printed, stderr, record = self.run_script(gh, "--check")
        self.assertEqual(code, 1)
        self.assertIn("immutable", stderr)
        self.assertEqual(record["outcome"], "refused")

    # Security gate F3 abuse cases

    def test_a_release_tag_shaped_like_an_option_never_reaches_gh(self):
        for tag in ("--clobber", "-R=evil/repo"):
            with self.subTest(tag=tag):
                gh = self.published()
                gh.releases.append(release(9, tag, attached(9), published="2026-12-08T00:00:00Z"))
                code, printed, stderr, record = self.run_script(gh)
                self.assertEqual(code, 0, stderr)
                self.assertEqual(record["source"], "release v3.7.0")
                self.assertFalse(any(tag in call for call in gh.calls), gh.calls)

    def test_a_symlink_at_the_downloaded_name_is_refused(self):
        if not hasattr(os, "symlink") or not getattr(os, "O_NOFOLLOW", 0):
            self.skipTest("needs symlinks and O_NOFOLLOW")
        real = os.path.join(self.tmp, "elsewhere.tar.gz")
        with open(real, "wb") as handle:
            handle.write(DATA)

        def hook(tag, folder, name):
            os.symlink(real, os.path.join(folder, name))
        gh = self.published(download_hook=hook)
        code, printed, stderr, record = self.run_script(gh)
        self.assertEqual(code, 1)
        self.assertIn("cannot open", stderr)
        self.assertEqual(gh.uploads(), [])

    def test_gh_error_text_cannot_start_a_workflow_command(self):
        gh = self.published()
        gh.list_error = "boom\n::add-mask::x\r::error::y"
        code, printed, stderr, record = self.run_script(gh)
        self.assertEqual(code, 1)
        self.assertIn("boom ::add-mask::x ::error::y", stderr)
        for line in stderr.splitlines() + printed.splitlines():
            self.assertFalse(line.lstrip().startswith("::"), line)

    def test_paginated_answers_are_joined(self):
        self.assertEqual(rsa.json_values('[1]\n[2, 3]  []'), [[1], [2, 3], []])


class CdnDeadlineLoopbackTest(unittest.TestCase):
    """The CDN transfer deadline against a real socket on 127.0.0.1 (security
    confirmation, hardening): a drip-fed answer must end near the deadline,
    and a stalled one after the socket timeout. Bounds are scaled to 1 s."""

    SIZE = 4096
    SERVER_CAP = 3.0  # the loopback server closes after this, whatever the client does

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.stop = threading.Event()
        self.addCleanup(self.stop.set)
        for name, value in (("CDN_TIMEOUT", 1), ("TRANSFER_TIMEOUT", 1)):
            patch = mock.patch.object(rsa, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def serve(self, first, then_drip):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)

        def run():
            conn, _ = listener.accept()
            try:
                conn.recv(65536)
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % self.SIZE)
                conn.sendall(first)
                started = time.monotonic()
                while not self.stop.is_set() and time.monotonic() - started < self.SERVER_CAP:
                    if then_drip:
                        conn.sendall(b"x")
                    time.sleep(0.05)
            except OSError:
                pass
            finally:
                conn.close()
        threading.Thread(target=run, daemon=True).start()
        port = listener.getsockname()[1]

        class AsCdn:
            """The loopback answer under the pinned address, so only the timing is under test."""

            def __init__(self, response):
                self.response = response
                self.status, self.headers = response.status, response.headers

            def read(self, size=-1):
                return self.response.read(size)

            def read1(self, size=-1):
                return self.response.read1(size)

            def geturl(self):
                return URL

            def close(self):
                self.response.close()

        return lambda url, timeout: AsCdn(urllib.request.urlopen("http://127.0.0.1:%d/x" % port, timeout=timeout))

    def download(self, open_url):
        pin = rsa.Pin(NAME, URL, "8.4.13", "0" * 64, self.SIZE)
        started = time.monotonic()
        with self.assertRaises(rsa.Refused) as caught:
            rsa.download_from_cdn(open_url, pin, os.path.join(self.tmp, "from-cdn"))
        return str(caught.exception), time.monotonic() - started

    def test_a_drip_fed_answer_is_refused_near_the_deadline(self):
        message, elapsed = self.download(self.serve(b"x", then_drip=True))
        self.assertIn("did not finish within 1 s", message)
        self.assertLess(elapsed, 2.0)

    def test_a_stalled_answer_ends_at_the_socket_timeout(self):
        message, elapsed = self.download(self.serve(b"x" * 10, then_drip=False))
        self.assertIn("download from cdn.mysql.com failed", message)
        self.assertLess(elapsed, 2.5)


class ShippedLockPinTest(unittest.TestCase):
    """The shipped lock pins the source archive the way the script requires."""

    def test_shipped_lock_pins_the_source_archive(self):
        shipped = json.loads((REPO / "apps/desktop/mysql-client.lock.json").read_text(encoding="utf-8"))
        pin = rsa.parse_pin(shipped, "the shipped lock")
        self.assertEqual(pin.name, "mysql-%s.tar.gz" % shipped["version"])
        self.assertEqual(len(rsa.checksum_line(pin)), 86)
        # The comment records how the pin was checked before it was written.
        pinned = [line for line in shipped["comment"] if "source.sha256" in line and pin.name in line]
        self.assertEqual(len(pinned), 1, shipped["comment"])
        for evidence in ("VALIDSIG " + shipped["signing_key"], "keyserver.ubuntu.com", str(pin.size), ".md5"):
            self.assertIn(evidence, pinned[0])


if __name__ == "__main__":
    unittest.main()
