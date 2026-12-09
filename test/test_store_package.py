"""scripts/fetch_store_package.py: only the release commit's push run on master
gives the Microsoft Store package, and the package must match its checksum,
the Partner Center identity and the commit's version."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("fetch_store_package", str(ROOT / "scripts" / "fetch_store_package.py"))
store = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(store)

COMMIT = "a" * 40
MASTER_SHA = "e" * 40
REPO = {"full_name": "vgrippa/myflames"}


def run(**changes):
    base = {"id": 1, "run_number": 10, "run_attempt": 1, "head_sha": COMMIT, "event": "push", "head_branch": "master",
            "status": "completed", "conclusion": "success", "repository": REPO, "head_repository": REPO}
    base.update(changes)
    return base


class SelectRunTest(unittest.TestCase):
    def test_the_push_run_on_master_wins_over_a_pull_request_run_of_the_same_commit(self):
        chosen = store.select_run([run(id=7, event="pull_request", head_branch="feature"), run(id=8)], COMMIT)
        self.assertEqual(chosen["id"], 8)

    def test_no_qualifying_run_is_a_refusal(self):
        for bad in (run(event="pull_request"), run(event="workflow_dispatch"), run(head_branch="feature"),
                    run(conclusion="failure"), run(status="in_progress", conclusion=None), run(head_sha="b" * 40),
                    run(head_repository={"full_name": "someone/myflames"}), run(repository={"full_name": "someone/myflames"})):
            with self.subTest(bad=bad):
                with self.assertRaises(store.Refused):
                    store.select_run([bad], COMMIT)
        with self.assertRaises(store.Refused):
            store.select_run([], COMMIT)

    def test_the_newest_rerun_is_chosen(self):
        chosen = store.select_run([run(id=1, run_number=10, run_attempt=1), run(id=2, run_number=10, run_attempt=2),
                                   run(id=3, run_number=9, run_attempt=5)], COMMIT)
        self.assertEqual(chosen["id"], 2)


MANIFEST = ('<?xml version="1.0" encoding="utf-8"?><Package xmlns="http://schemas.microsoft.com/appx/manifest/foundation/windows10">'
            '<Identity Name="{name}" ProcessorArchitecture="x64" Publisher="CN=35BCFD17-431E-4B7E-96F0-26EA1AB52B4E" Version="{version}" />'
            '</Package>')


class CheckPackageTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix="store-package-")
        self.addCleanup(shutil.rmtree, self.folder, True)

    def make(self, version="3.7.0.0", name="ViniciusGrippa.myflames", signed=False, checksum=None, file_version="3.7.0"):
        package = os.path.join(self.folder, "myflames-%s-windows-x64-store.appx" % file_version)
        with zipfile.ZipFile(package, "w") as archive:
            archive.writestr("AppxManifest.xml", MANIFEST.format(name=name, version=version))
            if signed:
                archive.writestr("AppxSignature.p7x", b"signature")
        digest = hashlib.sha256(open(package, "rb").read()).hexdigest()
        line = checksum if checksum is not None else "%s  %s\n" % (digest, os.path.basename(package))
        with open(package + ".sha256", "w", newline="") as handle:
            handle.write(line)
        return package, digest

    def test_a_matching_package_passes(self):
        package, digest = self.make()
        self.assertEqual(store.check_package(self.folder, "3.7.0"), (package, digest))

    def test_mismatches_are_refused(self):
        cases = {
            "other version": dict(version="3.6.0.0"),
            "other identity": dict(name="Someone.myflames"),
            "already signed": dict(signed=True),
            "CRLF checksum": dict(checksum=None),
            "wrong checksum": dict(checksum="%s  myflames-3.7.0-windows-x64-store.appx\n" % ("0" * 64)),
            "other file name": dict(file_version="3.6.0"),
        }
        for label, options in cases.items():
            with self.subTest(label):
                shutil.rmtree(self.folder)
                os.makedirs(self.folder)
                package, digest = self.make(**options)
                if label == "CRLF checksum":
                    with open(package + ".sha256", "w", newline="") as handle:
                        handle.write("%s  %s\r\n" % (digest, os.path.basename(package)))
                with self.assertRaises(store.Refused):
                    store.check_package(self.folder, "3.7.0")

    def test_an_extra_file_is_refused(self):
        self.make()
        Path(self.folder, "notes.txt").write_text("x")
        with self.assertRaises(store.Refused):
            store.check_package(self.folder, "3.7.0")


class MainTest(unittest.TestCase):
    """main() with git and gh replaced: which run it downloads, and what a refusal leaves."""

    def drive(self, runs, artifacts, missing_tool=None, compare_status="ahead", merge_base=COMMIT):
        downloads = []
        api_calls = []
        self.api_calls = api_calls

        def fake(command, **options):
            if missing_tool and command[0] == missing_tool:
                raise FileNotFoundError(2, "No such file or directory", missing_tool)
            if command[:2] == ["git", "show"]:
                self.assertEqual(command[2], COMMIT + ":apps/desktop/package.json")
                return subprocess.CompletedProcess(command, 0, stdout=json.dumps({"version": "3.7.0"}), stderr="")
            if command[:2] == ["gh", "api"]:
                api_calls.append(command[2])
                if command[2] == "repos/vgrippa/myflames/git/ref/heads/master":
                    body = {"ref": "refs/heads/master", "object": {"type": "commit", "sha": MASTER_SHA}}
                    return subprocess.CompletedProcess(command, 0, stdout=json.dumps(body), stderr="")
                if command[2] == "repos/vgrippa/myflames/compare/%s...%s" % (COMMIT, MASTER_SHA):
                    body = {"status": compare_status, "merge_base_commit": {"sha": merge_base}}
                    return subprocess.CompletedProcess(command, 0, stdout=json.dumps(body), stderr="")
                self.assertIn("head_sha=%s&event=push&branch=master" % COMMIT, command[2])
                return subprocess.CompletedProcess(command, 0, stdout=json.dumps({"workflow_runs": runs}), stderr="")
            if command[:3] == ["gh", "run", "download"]:
                downloads.append(command[3])
                folder = command[command.index("-D") + 1]
                options_for = artifacts.get(command[3], {})
                package = os.path.join(folder, "myflames-3.7.0-windows-x64-store.appx")
                with zipfile.ZipFile(package, "w") as archive:
                    archive.writestr("AppxManifest.xml", MANIFEST.format(name=options_for.get("name", "ViniciusGrippa.myflames"), version="3.7.0.0"))
                digest = hashlib.sha256(open(package, "rb").read()).hexdigest()
                with open(package + ".sha256", "w", newline="") as handle:
                    handle.write("%s  %s\n" % ("0" * 64 if options_for.get("bad_checksum") else digest, os.path.basename(package)))
                return subprocess.CompletedProcess(command, 0)
            raise AssertionError("unexpected command %r" % (command,))

        parent = tempfile.mkdtemp(prefix="store-main-")
        self.addCleanup(shutil.rmtree, parent, True)
        folder = os.path.join(parent, "new")
        err = io.StringIO()
        with mock.patch.object(store.subprocess, "run", fake), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = store.main([COMMIT, folder])
        return code, downloads, folder, err.getvalue()

    def test_a_pull_request_run_listed_first_is_never_downloaded(self):
        pr = run(id=7, event="pull_request", head_repository={"full_name": "someone/myflames"}, run_number=99)
        code, downloads, folder, _ = self.drive([pr, run(id=8)], {"7": {"name": "Evil.myflames"}})
        self.assertEqual((code, downloads), (0, ["8"]))
        self.assertTrue(os.path.isfile(os.path.join(folder, "myflames-3.7.0-windows-x64-store.appx")))

    def test_no_qualifying_run_downloads_nothing(self):
        for runs in ([run(id=7, event="pull_request")], [run(id=9, event="workflow_dispatch")], []):
            code, downloads, folder, err = self.drive(runs, {})
            self.assertEqual((code, downloads), (1, []))
            self.assertIn("no successful push run", err)

    def test_a_refused_package_is_deleted(self):
        for artifact in ({"bad_checksum": True}, {"name": "Evil.myflames"}):
            code, downloads, folder, err = self.drive([run(id=8)], {"8": artifact})
            self.assertEqual((code, downloads), (1, ["8"]))
            self.assertFalse(os.path.exists(folder), "a refused download must not stay where it could be uploaded")
            self.assertIn("the download was deleted", err)

    def test_a_commit_not_on_master_downloads_nothing(self):
        # A tag named master gives runs with head_branch "master": the exact branch
        # ref and the compare API decide, before any run is listed or downloaded.
        for status, base in (("diverged", "d" * 40), ("behind", MASTER_SHA), ("behind", COMMIT), ("ahead", "d" * 40)):
            with self.subTest(status=status, base=base):
                code, downloads, folder, err = self.drive([run(id=8)], {}, compare_status=status, merge_base=base)
                self.assertEqual((code, downloads), (1, []))
                self.assertIn("not on master", err)
                self.assertFalse(any("actions/workflows" in call for call in self.api_calls))
                self.assertFalse(os.path.exists(folder))
        for status in ("ahead", "identical"):
            with self.subTest(status=status):
                code, downloads, _, err = self.drive([run(id=8)], {}, compare_status=status)
                self.assertEqual((code, downloads), (0, ["8"]), err)

    def test_check_on_master_refuses_null_or_non_object_ref_object(self):
        bad_refs = (
            {"ref": "refs/heads/master", "object": None},
            {"ref": "refs/heads/master", "object": "not-an-object"},
            {"ref": "refs/heads/master", "object": []},
            {"ref": "refs/heads/master"},
            None,
        )
        for bad_ref in bad_refs:
            with self.subTest(ref=bad_ref), self.assertRaises(store.Refused) as ctx:
                store.check_on_master(lambda endpoint, r=bad_ref: r, COMMIT)
            self.assertIn("cannot read refs/heads/master", str(ctx.exception))

    def test_check_on_master_reads_the_exact_branch_ref(self):
        good_object = {"type": "commit", "sha": "b" * 40}
        for bad_ref in (
            {"ref": "refs/heads/master-old", "object": good_object},
            {"ref": "refs/tags/master", "object": good_object},
            {"ref": "refs/heads/Master", "object": good_object},
            [{"ref": "refs/heads/master", "object": good_object}],
        ):
            with self.subTest(ref=bad_ref), self.assertRaises(store.Refused) as ctx:
                store.check_on_master(lambda endpoint, r=bad_ref: r, COMMIT)
            self.assertIn("cannot read refs/heads/master", str(ctx.exception))

    def test_a_missing_tool_is_a_refusal_not_a_traceback(self):
        for tool in ("gh", "git"):
            code, downloads, folder, err = self.drive([run(id=8)], {}, missing_tool=tool)
            self.assertEqual(code, 1)
            self.assertIn("cannot run %s" % tool, err)

    def test_usage_errors(self):
        self.assertEqual(store.main(["abc123", "/tmp/x"]), 2)
        self.assertEqual(store.main([COMMIT]), 2)
        folder = tempfile.mkdtemp(prefix="store-package-")
        self.addCleanup(shutil.rmtree, folder, True)
        Path(folder, "existing").write_text("x")
        self.assertEqual(store.main([COMMIT, folder]), 2)


if __name__ == "__main__":
    unittest.main()
