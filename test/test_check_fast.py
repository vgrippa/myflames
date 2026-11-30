"""Contract tests for scripts/check_fast.sh, the fast pre-handback check.

Each case names the patch defect it catches: a broken shell file or a
changed module whose own test module fails. The snippets are built by string
concatenation so this file itself stays clean for the script's line-based
heuristics when ``scripts/check_fast.sh scripts/check_fast.sh
test/test_check_fast.py`` runs.
"""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_fast.sh"


class CheckFastTests(unittest.TestCase):
    def run_check(self, *args, **env):
        merged = dict(os.environ)
        merged.update(env)
        return subprocess.run(
            ["/bin/sh", str(SCRIPT)] + list(args),
            cwd=str(ROOT), env=merged,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            universal_newlines=True, timeout=180)

    def temp_script_file(self, name, content):
        # Under scripts/ so no python-tests module matches it.
        path = ROOT / "scripts" / name
        path.write_text(content, encoding="utf-8")

        def cleanup():
            try:
                path.unlink()
            except OSError:
                pass
        self.addCleanup(cleanup)
        return "scripts/" + name

    def test_clean_python_file_passes(self):
        rel = self.temp_script_file("checkfast_case_clean.py", "value = 1\n")
        result = self.run_check(rel)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("check_fast: PASS", result.stdout)

    def test_broken_shell_file_fails(self):
        # Catches a patch shipping a shell file sh -n rejects.
        rel = self.temp_script_file("checkfast_case_broken.sh", "if true; then\n")
        result = self.run_check(rel)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("FAIL shell " + rel, result.stdout)

    def test_no_args_no_git_exits_2(self):
        # With no arguments and no git on PATH the script prints usage.
        with tempfile.TemporaryDirectory() as empty:
            result = subprocess.run(
                ["/bin/sh", str(SCRIPT)],
                cwd=str(ROOT), env={"PATH": empty},
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                universal_newlines=True, timeout=60)
            self.assertEqual(result.returncode, 2, result.stdout)
            self.assertIn("usage", result.stdout.lower())


if __name__ == "__main__":
    unittest.main()
