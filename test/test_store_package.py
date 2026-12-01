"""scripts/fetch_store_package.py: only the release commit's push run on master
gives the Microsoft Store package, and the package must match its checksum,
the Partner Center identity and the commit's version."""
import hashlib
import importlib.util
import os
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("fetch_store_package", str(ROOT / "scripts" / "fetch_store_package.py"))
store = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(store)

COMMIT = "a" * 40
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
    def test_usage_errors(self):
        self.assertEqual(store.main(["abc123", "/tmp/x"]), 2)
        self.assertEqual(store.main([COMMIT]), 2)
        folder = tempfile.mkdtemp(prefix="store-package-")
        self.addCleanup(shutil.rmtree, folder, True)
        Path(folder, "existing").write_text("x")
        self.assertEqual(store.main([COMMIT, folder]), 2)


if __name__ == "__main__":
    unittest.main()
