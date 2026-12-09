"""scripts/release_source_archive.py: attach the pinned MySQL source archive to a release.

A fake gh runner stands in for GitHub and a fake transport for cdn.mysql.com;
nothing reads the network or the real ~/.myflames.

Run:
  python3 -m unittest discover -s test -p "test_release_source_archive.py" -v
"""
import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import urllib.request
from pathlib import Path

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


class FakeGh:
    """GitHub through `gh`, enough for the script: releases, contents, assets, download, upload."""

    def __init__(self, releases, locks=None, downloads=None, upload_digest=None, pages=1):
        self.releases = releases
        self.locks = locks if locks is not None else {}
        self.contents = {}
        for item in releases:
            for entry in item["assets"]:
                self.contents[entry["id"]] = LINE if entry["name"].endswith(".sha256") else DATA
        self.downloads = downloads or {}
        self.upload_digest = upload_digest or {}
        self.pages = pages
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

    def __call__(self, args, timeout=None):
        self.calls.append(list(args))
        if args[:2] == ["api", "--paginate"]:
            assert args[2] == "repos/vgrippa/myflames/releases?per_page=100", args
            size = max(1, -(-len(self.releases) // self.pages))
            chunks = [self.releases[i:i + size] for i in range(0, len(self.releases), size)] or [[]]
            return self.ok("\n".join(json.dumps(chunk) for chunk in chunks))
        if args[0] == "api" and args[1].startswith("repos/vgrippa/myflames/contents/"):
            path, _, ref = args[1][len("repos/vgrippa/myflames/contents/"):].partition("?ref=")
            assert path == "apps/desktop/mysql-client.lock.json", path
            if ref not in self.locks:
                return self.fail("gh: Not Found (HTTP 404)")
            raw = json.dumps(self.locks[ref]).encode("utf-8")
            return self.ok(json.dumps({"type": "file", "encoding": "base64",
                                       "content": base64.b64encode(raw).decode("ascii")}))
        if args[:3] == ["api", "-H", "Accept: application/octet-stream"]:
            asset_id = int(args[3].rsplit("/", 1)[1])
            return self.ok(self.contents[asset_id].decode("utf-8"))
        if args[0] == "api" and args[1].startswith("repos/vgrippa/myflames/releases/"):
            return self.ok(json.dumps(self.by_id(int(args[1].rsplit("/", 1)[1]))))
        if args[:2] == ["release", "download"]:
            tag, folder = args[2], args[args.index("--dir") + 1]
            assert args[3:5] == ["-R", "vgrippa/myflames"], args
            name = args[args.index("--pattern") + 1]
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
                target["assets"].append(asset(self.next_id, name, data, digest=self.upload_digest.get(name, True)))
                self.contents[self.next_id] = data
            return self.ok()
        raise AssertionError("unexpected gh call %r" % (args,))

    def uploads(self):
        return [call for call in self.calls if call[:2] == ["release", "upload"]]

    def downloads_made(self):
        return [call for call in self.calls if call[:2] == ["release", "download"]]


class FakeResponse:
    def __init__(self, data, status=200, url=URL, length=True):
        self.body = io.BytesIO(data)
        self.status = status
        self.url = url
        self.headers = {"Content-Length": str(len(data))} if length is True else ({} if length is None else
                                                                                   {"Content-Length": length})
        self.closed = False

    def read(self, size=-1):
        return self.body.read(size)

    def geturl(self):
        return self.url

    def close(self):
        self.closed = True


class FakeCdn:
    def __init__(self, data=DATA, **response):
        self.data = data
        self.response = response
        self.calls = []

    def __call__(self, url, timeout):
        self.calls.append(url)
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

    def published(self, assets=(), **locks):
        """v3.7.1 published (no files yet) beside an older v3.7.0 that carries them."""
        gh = FakeGh([release(2, "v3.7.1", assets, published="2026-12-09T00:00:00Z"),
                     release(1, "v3.7.0", attached(1), published="2026-12-01T00:00:00Z")],
                    locks=dict({"v3.7.1": lock()}, **locks))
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

    # 2. the lock at the release's commit

    def test_a_draft_reads_the_lock_at_its_target_commitish(self):
        gh = FakeGh([release(1, "v3.7.1", attached(1), draft=True, target=DRAFT_COMMIT)],
                    locks={DRAFT_COMMIT: lock(), "v3.7.1": lock(sha256="0" * 64)})
        code, printed, errors, record = self.run_script(gh)
        self.assertEqual(code, 0, errors)
        lock_calls = [call[1] for call in gh.calls if "/contents/" in call[-1]]
        self.assertEqual(lock_calls, ["repos/vgrippa/myflames/contents/apps/desktop/mysql-client.lock.json?ref="
                                      + DRAFT_COMMIT])
        self.assertEqual(record["lock"]["ref"], DRAFT_COMMIT)
        self.assertTrue(record["draft"])
        # A published release reads it at its tag.
        gh = self.published(attached(2))
        self.run_script(gh)
        self.assertIn("ref=v3.7.1", [call for call in gh.calls if "/contents/" in call[-1]][0][1])

    def test_a_draft_target_that_is_not_a_ref_is_refused(self):
        for target in ("../../etc", "", None, "-x"):
            with self.subTest(target):
                gh = FakeGh([release(1, "v3.7.1", draft=True, target=target)], locks={})
                code, printed, errors, record = self.run_script(gh)
                self.assertEqual(code, 1)
                self.assertIn("target_commitish", errors)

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
            "digest case": lock(sha256=PIN.upper()),
            "size": lock(size=0),
            "size bool": lock(size=True),
            "no size": lock(size=None),
        }
        for label, body in cases.items():
            with self.subTest(label):
                gh = self.published(**{"v3.7.1": body})
                code, printed, errors, record = self.run_script(gh)
                self.assertEqual(code, 1, printed)
                self.assertIn("mysql-client.lock.json at v3.7.1", errors)
                self.assertEqual(gh.uploads(), [])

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
        gh.locks["v3.7.1"]["version"] = "8.4.14"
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

    def test_paginated_answers_are_joined(self):
        self.assertEqual(rsa.json_values('[1]\n[2, 3]  []'), [[1], [2, 3], []])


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
