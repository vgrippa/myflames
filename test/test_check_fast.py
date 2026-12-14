"""Contract tests for scripts/check_fast.sh, the fast pre-handback check.

Each case names the patch defect it catches: a broken shell file or a
changed module whose own test module fails. The snippets are built by string
concatenation so this file itself stays clean for the script's line-based
heuristics when ``scripts/check_fast.sh scripts/check_fast.sh
test/test_check_fast.py`` runs.
"""

import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_fast.sh"


class CheckFastTests(unittest.TestCase):
    def run_check(self, *args, **env):
        merged = dict(os.environ)
        merged.pop("MYFLAMES_CHECK_FAST_ACTIVE", None)
        merged.pop("MYFLAMES_LIVE_DOCKER", None)
        merged.update(env)
        proc = subprocess.Popen(
            ["/bin/sh", str(SCRIPT)] + list(args),
            cwd=str(ROOT),
            env=merged,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            start_new_session=True,
        )
        try:
            stdout, _ = proc.communicate(timeout=180)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                proc.kill()
            else:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    try:
                        proc.kill()
                    except OSError:
                        pass
            try:
                stdout, _ = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                stdout = ""
            self.fail("check_fast.sh timed out:\n" + (stdout or ""))
        return subprocess.CompletedProcess(
            proc.args, proc.returncode, stdout=stdout, stderr=""
        )

    def temp_script_file(self, name, content):
        # Under scripts/ so affected.py reports full selection and only the name-matched step runs (no module matches it).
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

    def test_scripts_file_full_selection_runs_fast_without_progress(self):
        rel = self.temp_script_file("checkfast_case_scripts.py", "value = 1\n")
        started = time.monotonic()
        result = self.run_check(rel)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 60.0, result.stdout)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn(
            "NOTE python-tests: the change reaches the full Python suite",
            result.stdout,
        )
        self.assertIn("SKIP python-tests (no name-matched modules)", result.stdout)
        self.assertNotIn("/ done;", result.stdout)
        self.assertIn("check_fast: PASS", result.stdout)

    def test_core_file_runs_only_name_matched_module(self):
        result = self.run_check("myflames/tls.py")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn(
            "NOTE python-tests: the change reaches the full Python suite",
            result.stdout,
        )
        self.assertIn("1 test modules selected", result.stdout)
        self.assertIn("test_tls", result.stdout)
        self.assertIn("PASS python-tests (1 name-matched modules)", result.stdout)
        self.assertIn("check_fast: PASS", result.stdout)

    def test_nested_check_fast_skips_python_tests_only(self):
        rel = self.temp_script_file("checkfast_case_nested_broken.sh", "if true; then\n")
        result = self.run_check(rel, MYFLAMES_CHECK_FAST_ACTIVE="1")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("SKIP python-tests (nested check_fast run)", result.stdout)
        self.assertNotIn("NOTE python-tests", result.stdout)
        self.assertNotIn("/ done;", result.stdout)
        self.assertIn("FAIL shell " + rel, result.stdout)
        self.assertIn("check_fast: FAIL", result.stdout)

    def test_live_docker_defaults_to_zero_and_respects_caller_override(self):
        probe_path = ROOT / "test" / "test_checkfast_env_probe.py"
        probe_code = (
            "import os\n"
            "import unittest\n"
            "from pathlib import Path\n\n"
            "class Probe(unittest.TestCase):\n"
            "    def test_env(self):\n"
            "        Path(os.environ['MYFLAMES_CHECKFAST_PROBE_OUT']).write_text(\n"
            "            os.environ.get('MYFLAMES_LIVE_DOCKER', ''), encoding='utf-8'\n"
            "        )\n"
        )
        probe_path.write_text(probe_code, encoding="utf-8")

        def cleanup():
            try:
                probe_path.unlink()
            except OSError:
                pass

        self.addCleanup(cleanup)

        with tempfile.TemporaryDirectory() as tmpdir:
            out_file = Path(tmpdir) / "live_docker.txt"

            res_default = self.run_check(
                "test/test_checkfast_env_probe.py",
                MYFLAMES_CHECKFAST_PROBE_OUT=str(out_file),
            )
            self.assertEqual(res_default.returncode, 0, res_default.stdout)
            self.assertEqual(out_file.read_text(encoding="utf-8"), "0")

            res_override = self.run_check(
                "test/test_checkfast_env_probe.py",
                MYFLAMES_CHECKFAST_PROBE_OUT=str(out_file),
                MYFLAMES_LIVE_DOCKER="1",
            )
            self.assertEqual(res_override.returncode, 0, res_override.stdout)
            self.assertEqual(out_file.read_text(encoding="utf-8"), "1")


if __name__ == "__main__":
    unittest.main()
