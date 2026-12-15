"""Coverage and malformed-input checks for the required Python receipt gate."""
import copy
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check_python_receipts.py"
SPEC = importlib.util.spec_from_file_location("check_python_receipts", str(SCRIPT))
receipts = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(receipts)


class PythonReceiptsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="myflames-python-receipts-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.test_dir = self.root / "test"
        self.test_dir.mkdir()
        for name in ("test_a.py", "test_b.py", "_helper.py", "notes.txt"):
            (self.test_dir / name).write_text("", encoding="utf-8")
        self.result = self.root / "result.json"
        entry = {"status": "ok", "tests": 2, "failures": 0, "errors": 0,
                 "skipped": 0, "seconds": 0.01}
        self.receipt = {"version": 1, "exit": 0, "run_errors": [], "modules": {
            "test/test_a.py": dict(entry), "test/test_b.py": dict(entry)}}

    def run_cli(self, content):
        self.result.write_text(content, encoding="utf-8")
        return subprocess.run([sys.executable, str(SCRIPT), str(self.result), str(self.test_dir)],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True, timeout=10)

    def test_complete(self):
        proc = self.run_cli(json.dumps(self.receipt))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("all 2 modules exactly once", proc.stdout)

    def test_one_module_missing(self):
        del self.receipt["modules"]["test/test_b.py"]
        proc = self.run_cli(json.dumps(self.receipt))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Missing modules: test/test_b.py", proc.stderr)

    def test_unknown_and_extra_entries_are_rejected(self):
        for name in ("test/test_unknown.py", "test/_helper.py", "other/test_a.py"):
            with self.subTest(name=name):
                changed = copy.deepcopy(self.receipt)
                changed["modules"][name] = dict(changed["modules"]["test/test_a.py"])
                proc = self.run_cli(json.dumps(changed))
                self.assertEqual(proc.returncode, 1)
                self.assertIn("Unexpected modules: " + name, proc.stderr)

    def test_bad_json_empty_and_malformed_files(self):
        for content in ("{", "", "null", "[]", "{}", '{"version": 1, "modules": []}'):
            with self.subTest(content=content):
                proc = self.run_cli(content)
                self.assertEqual(proc.returncode, 1)
                self.assertIn("Python receipt check failed:", proc.stderr)

    def test_unreadable_file_and_usage(self):
        for args, code in (([], 2), ([str(self.result)], 1)):
            proc = subprocess.run([sys.executable, str(SCRIPT)] + args,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  universal_newlines=True, timeout=10)
            self.assertEqual(proc.returncode, code)

    def test_unsuccessful_and_malformed_results(self):
        for key, value in (("exit", 1), ("exit", False), ("run_errors", ["interrupted"]),
                           ("run_errors", None)):
            changed = copy.deepcopy(self.receipt)
            changed[key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                receipts.check_receipts(changed, self.test_dir)
        for field, value in (("status", "failed"), ("tests", "2"), ("errors", 1),
                             ("failures", -1), ("skipped", -1)):
            changed = copy.deepcopy(self.receipt)
            changed["modules"]["test/test_a.py"][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                receipts.check_receipts(changed, self.test_dir)

    def test_a_module_skipped_in_setupclass_passes(self):
        # run_tests_parallel records a class-level skip as tests 0, skipped 1.
        self.receipt["modules"]["test/test_a.py"].update(tests=0, skipped=1)
        self.receipt["modules"]["test/test_b.py"].update(tests=1, skipped=3)
        self.assertEqual(receipts.check_receipts(self.receipt, self.test_dir), 2)

    def test_version_must_be_the_integer_one(self):
        for value in (True, 1.0, "1"):
            changed = copy.deepcopy(self.receipt)
            changed["version"] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                receipts.check_receipts(changed, self.test_dir)

    def test_modules_in_test_packages_are_expected_and_others_are_not(self):
        package = self.test_dir / "live"
        package.mkdir()
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "test_nested.py").write_text("", encoding="utf-8")
        plain = self.test_dir / "fixtures"
        plain.mkdir()
        (plain / "test_not_discovered.py").write_text("", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Missing modules: test/live/test_nested.py"):
            receipts.check_receipts(self.receipt, self.test_dir)
        self.receipt["modules"]["test/live/test_nested.py"] = dict(self.receipt["modules"]["test/test_a.py"])
        self.assertEqual(receipts.check_receipts(self.receipt, self.test_dir), 3)

    def test_duplicate_module_is_rejected(self):
        content = json.dumps(self.receipt).replace('"test/test_b.py":', '"test/test_a.py":')
        proc = self.run_cli(content)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Duplicate receipt entry: test/test_a.py", proc.stderr)

    def test_empty_inventory_fails(self):
        empty_dir = self.root / "empty"
        empty_dir.mkdir()
        with self.assertRaisesRegex(ValueError, "contains no test modules"):
            receipts.check_receipts(self.receipt, empty_dir)
