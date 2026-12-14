"""Tests for scripts/affected.py and scripts/check_fast.sh selection wiring.

Builds isolated synthetic git repositories inside tempfile.TemporaryDirectory
and never reads or modifies the real repository or ~/.myflames.

Run:
  python3 -m unittest discover -s test -p "test_affected.py" -v
"""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO / "scripts"
AFFECTED_SCRIPT = SCRIPTS_DIR / "affected.py"
CHECK_FAST_SCRIPT = SCRIPTS_DIR / "check_fast.sh"
HAS_GIT = shutil.which("git") is not None


def _load_script(name):
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    spec = importlib.util.spec_from_file_location(name, str(SCRIPTS_DIR / (name + ".py")))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


module_map = _load_script("module_map")
affected = _load_script("affected")


ALL_TESTS = [
    "test/test_core.py",
    "test/test_feat_a.py",
    "test/test_feat_a_extra.py",
    "test/test_feat_b.py",
    "test/test_feat_c.py",
    "test/test_feat_other.py",
    "test/test_kit.py",
    "test/test_platform.py",
    "test/test_shell.py",
    "test/test_tooling.py",
]

ALL_SUITES = [
    "feat-a.mjs",
    "feat-b.mjs",
    "feat-c.mjs",
    "feat-other.mjs",
    "shell.mjs",
    "tooling.mjs",
]

ALL_LIVE_SUITES = [
    "feat-a-live.mjs",
]


def _default_suites_manifest():
    return {
        "version": 1,
        "entries": {
            "feat-a.mjs": {"kind": "suite"},
            "feat-b.mjs": {"kind": "suite"},
            "feat-c.mjs": {"kind": "suite"},
            "feat-other.mjs": {"kind": "suite"},
            "shell.mjs": {"kind": "suite"},
            "tooling.mjs": {"kind": "suite"},
            "feat-a-live.mjs": {"kind": "live"},
            "common-helper.mjs": {"kind": "helper"},
            "seed-fixture.py": {"kind": "fixture"},
            "gen-data.mjs": {"kind": "generator"},
        },
    }


def _default_modules_map():
    return {
        "version": 1,
        "layers": list(module_map.LAYERS),
        "rules": {
            "full_run": ["pyproject.toml", "scripts/modules.json"],
            "no_tests": ["docs/*", "*.md"],
        },
        "modules": {
            "core": {
                "layer": "core",
                "description": "Core utilities",
                "depends": [],
                "python": ["myflames/__init__.py", "myflames/core_util.py"],
                "workspace": [],
                "scripts": [],
                "tests": ["test/test_core.py"],
                "suites": [],
            },
            "kit": {
                "layer": "platform",
                "description": "Shared UI kit",
                "depends": [],
                "python": [],
                "workspace": ["apps/workspace/src/KitButton.tsx"],
                "scripts": [],
                "tests": ["test/test_kit.py"],
                "suites": ["shell.mjs"],
            },
            "platform": {
                "layer": "platform",
                "description": "Platform connection helpers",
                "depends": [],
                "python": ["myflames/plat_conn.py"],
                "workspace": [],
                "scripts": [],
                "tests": ["test/test_platform.py"],
                "suites": [],
            },
            "feat-a": {
                "layer": "feature",
                "description": "Feature A",
                "depends": [],
                "python": ["myflames/feat_a.py", "myflames/feat_a_extra.py"],
                "workspace": ["apps/workspace/src/FeatAView.tsx"],
                "scripts": [],
                "tests": ["test/test_feat_a*.py"],
                "suites": ["feat-a.mjs", "feat-a-live.mjs"],
            },
            "feat-b": {
                "layer": "feature",
                "description": "Feature B depends on A",
                "depends": ["feat-a"],
                "python": ["myflames/feat_b.py"],
                "workspace": ["apps/workspace/src/FeatBView.tsx"],
                "scripts": [],
                "tests": ["test/test_feat_b.py"],
                "suites": ["feat-b.mjs"],
            },
            "feat-c": {
                "layer": "feature",
                "description": "Feature C depends on B (transitive on A)",
                "depends": ["feat-b"],
                "python": ["myflames/feat_c.py"],
                "workspace": [],
                "scripts": [],
                "tests": ["test/test_feat_c.py"],
                "suites": ["feat-c.mjs"],
            },
            "feat-other": {
                "layer": "feature",
                "description": "Unrelated feature",
                "depends": [],
                "python": ["myflames/feat_other.py"],
                "workspace": [],
                "scripts": [],
                "tests": ["test/test_feat_other.py"],
                "suites": ["feat-other.mjs"],
            },
            "shell": {
                "layer": "shell",
                "description": "Workspace shell",
                "depends": [],
                "python": ["myflames/shell_ui.py"],
                "workspace": ["apps/workspace/src/ShellApp.tsx"],
                "scripts": [],
                "tests": ["test/test_shell.py"],
                "suites": ["shell.mjs"],
            },
            "release-tooling": {
                "layer": "tooling",
                "description": "Release scripts",
                "depends": [],
                "python": [],
                "workspace": [],
                "scripts": ["scripts/release_tool.py"],
                "tests": ["test/test_tooling.py"],
                "suites": ["tooling.mjs"],
            },
        },
    }


def _populate_synthetic_repo(root):
    """Write a small valid synthetic repository layout under *root*."""
    def write(relpath, content):
        path = root / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    write("docs/guide.md", "# Guide\n")
    write("README.md", "# Readme\n")
    write("pyproject.toml", "[project]\nname = 'synthetic'\n")
    write("myflames/__init__.py", "")
    write("myflames/core_util.py", "VALUE = 1\n")
    write("myflames/plat_conn.py", "CONN = 1\n")
    write("myflames/feat_a.py", "A = 1\n")
    write("myflames/feat_a_extra.py", "A2 = 2\n")
    write("myflames/feat_b.py", "B = 1\n")
    write("myflames/feat_c.py", "C = 1\n")
    write("myflames/feat_other.py", "OTHER = 1\n")
    write("myflames/shell_ui.py", "UI = 1\n")
    write("apps/workspace/src/KitButton.tsx", "export const KitButton = () => null;\n")
    write("apps/workspace/src/FeatAView.tsx", "export const FeatAView = () => null;\n")
    write("apps/workspace/src/FeatBView.tsx", "export const FeatBView = () => null;\n")
    write("apps/workspace/src/ShellApp.tsx", "export const ShellApp = () => null;\n")
    write("scripts/release_tool.py", "RELEASE = 1\n")

    for test_rel in ALL_TESTS:
        write(test_rel, "import unittest\n")

    for name in _default_suites_manifest()["entries"]:
        write("apps/workspace/test/" + name, "// test file\n")

    write(
        "scripts/workspace-suites.json",
        json.dumps(_default_suites_manifest(), indent=2) + "\n",
    )
    write(
        "scripts/modules.json",
        json.dumps(_default_modules_map(), indent=2) + "\n",
    )


class _RepoMixin(object):
    """Shared file and CLI helpers for synthetic repository tests."""

    def write(self, relpath, content):
        path = self.root / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def write_json(self, relpath, data):
        return self.write(relpath, json.dumps(data, indent=2, ensure_ascii=False) + "\n")

    def run_affected(self, *args):
        """Invoke affected.main with --root self.root, returning (rc, stdout, stderr)."""
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = affected.main(["--root", str(self.root)] + list(args))
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def run_json(self, *args):
        """Invoke affected.main with --json-out and return (rc, payload, stdout, stderr)."""
        json_out = self.out_dir / "report.json"
        if json_out.exists():
            json_out.unlink()
        rc, out, err = self.run_affected("--json-out", str(json_out), *args)
        payload = json.loads(json_out.read_text(encoding="utf-8")) if json_out.exists() else None
        return rc, payload, out, err


@unittest.skipUnless(HAS_GIT, "git is not available")
class AffectedGitSelectionTests(_RepoMixin, unittest.TestCase):
    """Tests exercising scripts/affected.py against real temporary git repos."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory(prefix="myflames-affected-git-")
        self.addCleanup(self._tmpdir.cleanup)
        base_tmp = Path(self._tmpdir.name)
        self.root = base_tmp / "repo"
        self.root.mkdir()
        self.out_dir = base_tmp / "out"
        self.out_dir.mkdir()

        _populate_synthetic_repo(self.root)
        self.git("init")
        self.git("checkout", "-B", "master")
        self.git("config", "user.name", "Test Author")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "commit.gpgsign", "false")
        self.git("add", "-A")
        self.git("commit", "-m", "base")
        self.git("checkout", "-b", "feature-branch")

    def git(self, *args):
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        proc = subprocess.run(
            ["git"] + list(args),
            cwd=str(self.root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
        if proc.returncode != 0:
            self.fail(
                "git %s failed (exit %d):\nstdout: %s\nstderr: %s"
                % (" ".join(args), proc.returncode, proc.stdout, proc.stderr)
            )
        return proc.stdout

    def commit_all(self, message="change"):
        self.git("add", "-A")
        self.git("commit", "-m", message)

    def test_docs_only_change(self):
        self.write("docs/guide.md", "# Updated guide\n")
        self.commit_all("docs")
        rc, data, out, err = self.run_json()
        self.assertEqual(rc, 0, err)
        self.assertEqual(data["changed"], ["docs/guide.md"])
        self.assertFalse(data["full_python"])
        self.assertFalse(data["full_suites"])
        self.assertEqual(data["python"], [])
        self.assertEqual(data["suites"], [])
        self.assertEqual(data["live_suites"], [])
        self.assertTrue(any("docs only" in n for n in data["notes"]), data["notes"])
        self.assertTrue(any("no impact map" in n for n in data["notes"]), data["notes"])
        self.assertIn("docs only", out)

    def test_full_run_glob(self):
        self.write("pyproject.toml", "[project]\nname = 'changed'\n")
        self.commit_all("pyproject")
        rc, data, out, err = self.run_json()
        self.assertEqual(rc, 0, err)
        self.assertTrue(data["full_python"])
        self.assertTrue(data["full_suites"])
        self.assertEqual([e["test"] for e in data["python"]], ALL_TESTS)
        self.assertEqual([e["suite"] for e in data["suites"]], ALL_SUITES)
        self.assertEqual(data["live_suites"], ALL_LIVE_SUITES)
        self.assertTrue(
            all("pyproject.toml" in " ".join(e["reasons"]) for e in data["python"])
        )
        self.assertIn("full_run: pyproject.toml", out)

    def test_changed_python_test(self):
        self.write("test/test_feat_other.py", "import unittest\n# edited\n")
        self.commit_all("test edit")
        rc, data, _, err = self.run_json()
        self.assertEqual(rc, 0, err)
        self.assertFalse(data["full_python"])
        self.assertFalse(data["full_suites"])
        self.assertEqual([e["test"] for e in data["python"]], ["test/test_feat_other.py"])
        self.assertEqual(data["suites"], [])

    def test_workspace_test_suite_helper_live_and_unknown(self):
        # Suite entry selects only that suite.
        self.write("apps/workspace/test/feat-other.mjs", "// modified\n")
        rc, data, _, err = self.run_json()
        self.assertEqual(rc, 0, err)
        self.assertFalse(data["full_python"])
        self.assertFalse(data["full_suites"])
        self.assertEqual(data["python"], [])
        self.assertEqual([e["suite"] for e in data["suites"]], ["feat-other.mjs"])
        self.assertEqual(data["live_suites"], [])

        # Live entry selects into live_suites only (never suites-out).
        self.git("checkout", "--", "apps/workspace/test/feat-other.mjs")
        self.write("apps/workspace/test/feat-a-live.mjs", "// modified live\n")
        suites_out = self.out_dir / "live_suites.txt"
        rc, data, _, err = self.run_json("--suites-out", str(suites_out))
        self.assertEqual(rc, 0, err)
        self.assertFalse(data["full_python"])
        self.assertFalse(data["full_suites"])
        self.assertEqual(data["suites"], [])
        self.assertEqual(data["live_suites"], ["feat-a-live.mjs"])
        self.assertEqual(suites_out.read_text(encoding="utf-8"), "")

        # Helper, fixture, and generator entries trigger full suites only (not full Python).
        self.git("checkout", "--", "apps/workspace/test/feat-a-live.mjs")
        for non_suite in ("common-helper.mjs", "seed-fixture.py", "gen-data.mjs"):
            rel = "apps/workspace/test/" + non_suite
            self.write(rel, "// non-suite changed\n")
            rc, data, _, err = self.run_json()
            self.assertEqual(rc, 0, err)
            self.assertFalse(data["full_python"], non_suite)
            self.assertTrue(data["full_suites"], non_suite)
            self.assertEqual(data["python"], [], non_suite)
            self.assertEqual([e["suite"] for e in data["suites"]], ALL_SUITES, non_suite)
            self.git("checkout", "--", rel)

        # Unknown (unlisted) file under apps/workspace/test triggers full suites only.
        self.write("apps/workspace/test/unlisted-new.mjs", "// brand new\n")
        rc, data, _, err = self.run_json()
        self.assertEqual(rc, 0, err)
        self.assertFalse(data["full_python"])
        self.assertTrue(data["full_suites"])
        self.assertEqual(data["python"], [])
        self.assertEqual([e["suite"] for e in data["suites"]], ALL_SUITES)

    def test_core_python_without_and_with_impact_map(self):
        self.write("myflames/core_util.py", "VALUE = 2\n")
        self.commit_all("core edit")

        # Without impact map: full Python and full suites, plus static note.
        rc, data_static, out_static, err = self.run_json()
        self.assertEqual(rc, 0, err)
        self.assertTrue(data_static["full_python"])
        self.assertTrue(data_static["full_suites"])
        self.assertEqual([e["test"] for e in data_static["python"]], ALL_TESTS)
        self.assertEqual([e["suite"] for e in data_static["suites"]], ALL_SUITES)
        self.assertIn("no impact map", out_static)

        # With impact map: full Python, but suites narrowed to impact records only.
        impact_path = self.out_dir / "impact.json"
        impact_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "commit": "abc123",
                    "generated": "2026-12-14T16:00:00Z",
                    "python": {},
                    "suites": {
                        "feat-b.mjs": ["myflames/core_util.py"],
                        "feat-a-live.mjs": ["myflames/core_util.py"],
                        "feat-c.mjs": ["myflames/feat_c.py"],
                    },
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        rc, data_impact, _, err = self.run_json("--impact", str(impact_path))
        self.assertEqual(rc, 0, err)
        self.assertTrue(data_impact["full_python"])
        self.assertFalse(data_impact["full_suites"])
        self.assertEqual([e["test"] for e in data_impact["python"]], ALL_TESTS)
        self.assertEqual([e["suite"] for e in data_impact["suites"]], ["feat-b.mjs"])
        self.assertEqual(data_impact["live_suites"], ["feat-a-live.mjs"])
        self.assertEqual(data_impact["notes"], [])

    def test_platform_python_without_and_with_impact_map(self):
        self.write("myflames/plat_conn.py", "CONN = 2\n")
        rc, data_static, _, err = self.run_json()
        self.assertEqual(rc, 0, err)
        self.assertTrue(data_static["full_python"])
        self.assertTrue(data_static["full_suites"])

        impact_path = self.out_dir / "plat_impact.json"
        impact_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "commit": None,
                    "generated": "2026-12-14T16:00:00Z",
                    "python": {},
                    "suites": {
                        "shell.mjs": ["myflames/plat_conn.py"],
                    },
                }
            ),
            encoding="utf-8",
        )
        rc, data_impact, _, err = self.run_json("--impact", str(impact_path))
        self.assertEqual(rc, 0, err)
        self.assertTrue(data_impact["full_python"])
        self.assertFalse(data_impact["full_suites"])
        self.assertEqual([e["suite"] for e in data_impact["suites"]], ["shell.mjs"])

    def test_shell_python_file(self):
        self.write("myflames/shell_ui.py", "UI = 2\n")
        self.commit_all("shell py")
        rc, data, _, err = self.run_json()
        self.assertEqual(rc, 0, err)
        self.assertTrue(data["full_python"])
        self.assertTrue(data["full_suites"])
        self.assertEqual([e["test"] for e in data["python"]], ALL_TESTS)
        self.assertEqual([e["suite"] for e in data["suites"]], ALL_SUITES)

    def test_kit_workspace_file(self):
        self.write("apps/workspace/src/KitButton.tsx", "export const KitButton = () => <button />;\n")
        self.commit_all("kit ws")
        rc, data, _, err = self.run_json()
        self.assertEqual(rc, 0, err)
        self.assertFalse(data["full_python"])
        self.assertTrue(data["full_suites"])
        self.assertEqual([e["test"] for e in data["python"]], ["test/test_kit.py"])
        self.assertEqual([e["suite"] for e in data["suites"]], ALL_SUITES)

    def test_shell_workspace_file(self):
        self.write("apps/workspace/src/ShellApp.tsx", "export const ShellApp = () => <div />;\n")
        rc, data, _, err = self.run_json()
        self.assertEqual(rc, 0, err)
        self.assertFalse(data["full_python"])
        self.assertTrue(data["full_suites"])
        self.assertEqual([e["test"] for e in data["python"]], ["test/test_shell.py"])
        self.assertEqual([e["suite"] for e in data["suites"]], ALL_SUITES)

    def test_feature_python_with_dependents_and_third_module_impact(self):
        self.write("myflames/feat_a.py", "A = 99\n")
        self.commit_all("feat-a py")
        impact_path = self.out_dir / "feat_impact.json"
        impact_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "commit": "deadbeef",
                    "generated": "2026-12-14T16:00:00Z",
                    "python": {
                        "test/test_feat_other.py": ["myflames/feat_a.py"],
                        "test/test_deleted_stale.py": ["myflames/feat_a.py"],
                    },
                    "suites": {
                        "feat-other.mjs": ["myflames/feat_a.py"],
                        "removed-suite.mjs": ["myflames/feat_a.py"],
                    },
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        rc, data, _, err = self.run_json("--impact", str(impact_path))
        self.assertEqual(rc, 0, err)
        self.assertFalse(data["full_python"])
        self.assertFalse(data["full_suites"])
        self.assertEqual(
            [e["test"] for e in data["python"]],
            [
                "test/test_feat_a.py",
                "test/test_feat_a_extra.py",
                "test/test_feat_b.py",
                "test/test_feat_c.py",
                "test/test_feat_other.py",
            ],
        )
        self.assertEqual(
            [e["suite"] for e in data["suites"]],
            ["feat-a.mjs", "feat-b.mjs", "feat-c.mjs", "feat-other.mjs"],
        )
        self.assertEqual(data["live_suites"], ["feat-a-live.mjs"])
        by_test = dict((e["test"], e["reasons"]) for e in data["python"])
        self.assertTrue(any("impact" in r for r in by_test["test/test_feat_other.py"]))
        self.assertTrue(any("dependent feat-b" in r for r in by_test["test/test_feat_b.py"]))
        self.assertTrue(any("dependent feat-c" in r for r in by_test["test/test_feat_c.py"]))

    def test_feature_workspace_file(self):
        self.write("apps/workspace/src/FeatAView.tsx", "export const FeatAView = () => <span />;\n")
        self.commit_all("feat-a ws")
        rc, data, _, err = self.run_json()
        self.assertEqual(rc, 0, err)
        self.assertFalse(data["full_python"])
        self.assertFalse(data["full_suites"])
        self.assertEqual(data["python"], [])
        self.assertEqual(
            [e["suite"] for e in data["suites"]],
            ["feat-a.mjs", "feat-b.mjs", "feat-c.mjs"],
        )
        self.assertEqual(data["live_suites"], ["feat-a-live.mjs"])

    def test_tooling_file(self):
        self.write("scripts/release_tool.py", "RELEASE = 2\n")
        self.commit_all("tooling edit")
        rc, data, _, err = self.run_json()
        self.assertEqual(rc, 0, err)
        self.assertFalse(data["full_python"])
        self.assertFalse(data["full_suites"])
        self.assertEqual([e["test"] for e in data["python"]], ["test/test_tooling.py"])
        self.assertEqual([e["suite"] for e in data["suites"]], ["tooling.mjs"])

    def test_unmapped_file(self):
        self.write("scripts/brand_new_unmapped.py", "X = 1\n")
        self.commit_all("unmapped")
        rc, data, _, err = self.run_json()
        self.assertEqual(rc, 0, err)
        self.assertTrue(data["full_python"])
        self.assertTrue(data["full_suites"])
        self.assertEqual([e["test"] for e in data["python"]], ALL_TESTS)
        self.assertEqual([e["suite"] for e in data["suites"]], ALL_SUITES)
        self.assertTrue(
            all("unmapped" in " ".join(e["reasons"]) for e in data["python"])
        )

    def test_deleted_source_file_and_deleted_test(self):
        # Deleted feature source file still routes through its owner module.
        (self.root / "myflames/feat_a_extra.py").unlink()
        self.commit_all("delete source")
        rc, data, _, err = self.run_json()
        self.assertEqual(rc, 0, err)
        self.assertFalse(data["full_python"])
        self.assertFalse(data["full_suites"])
        self.assertEqual(
            [e["test"] for e in data["python"]],
            [
                "test/test_feat_a.py",
                "test/test_feat_a_extra.py",
                "test/test_feat_b.py",
                "test/test_feat_c.py",
            ],
        )
        self.assertEqual(
            [e["suite"] for e in data["suites"]],
            ["feat-a.mjs", "feat-b.mjs", "feat-c.mjs"],
        )

        # Reset and test a deleted test file: not selected, and does NOT become unmapped.
        self.git("reset", "--hard", "master")
        (self.root / "test/test_feat_a_extra.py").unlink()
        self.commit_all("delete test")
        rc, data, _, err = self.run_json()
        self.assertEqual(rc, 0, err)
        self.assertEqual(data["changed"], ["test/test_feat_a_extra.py"])
        self.assertFalse(data["full_python"])
        self.assertFalse(data["full_suites"])
        self.assertEqual(data["python"], [])
        self.assertEqual(data["suites"], [])

    def test_reasons_accumulate_across_multiple_changed_files(self):
        self.write("myflames/feat_a.py", "A = 2\n")
        self.write("test/test_feat_a.py", "import unittest\n# modified\n")
        self.git("add", "myflames/feat_a.py")
        # Leave test/test_feat_a.py unstaged to also exercise staged + unstaged union.
        rc, data, _, err = self.run_json()
        self.assertEqual(rc, 0, err)
        by_test = dict((e["test"], e["reasons"]) for e in data["python"])
        reasons = by_test["test/test_feat_a.py"]
        self.assertEqual(len(reasons), 2, reasons)
        self.assertTrue(any("myflames/feat_a.py" in r for r in reasons))
        self.assertTrue(any("test/test_feat_a.py" in r for r in reasons))

    def test_outputs_and_full_selection_expansion(self):
        self.write("pyproject.toml", "[project]\nname = 'full'\n")
        self.commit_all("full run")

        py_out = self.out_dir / "python.txt"
        suites_out = self.out_dir / "suites.txt"
        json_out = self.out_dir / "out.json"
        gh_out = self.out_dir / "github_output.txt"
        gh_out.write_text("existing_key=keep\n", encoding="utf-8")

        rc, out, err = self.run_affected(
            "--python-out", str(py_out),
            "--suites-out", str(suites_out),
            "--json-out", str(json_out),
            "--github-output", str(gh_out),
        )
        self.assertEqual(rc, 0, err)

        self.assertEqual(py_out.read_text(encoding="utf-8").splitlines(), ALL_TESTS)
        # Live entries are NEVER listed in --suites-out.
        suites_lines = suites_out.read_text(encoding="utf-8").splitlines()
        self.assertEqual(suites_lines, ALL_SUITES)
        for live_name in ALL_LIVE_SUITES:
            self.assertNotIn(live_name, suites_lines)

        payload = json.loads(json_out.read_text(encoding="utf-8"))
        self.assertEqual(
            set(payload.keys()),
            {
                "version",
                "base",
                "changed",
                "full_python",
                "full_suites",
                "python",
                "suites",
                "live_suites",
                "notes",
                "estimate",
            },
        )
        self.assertEqual(payload["version"], 1)
        self.assertTrue(isinstance(payload["base"], str) and len(payload["base"]) >= 7)
        self.assertTrue(payload["full_python"])
        self.assertTrue(payload["full_suites"])
        self.assertEqual(payload["live_suites"], ALL_LIVE_SUITES)
        self.assertIsNone(payload["estimate"])

        gh_lines = gh_out.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            gh_lines,
            [
                "existing_key=keep",
                "python_count=%d" % len(ALL_TESTS),
                "suites_count=%d" % len(ALL_SUITES),
                "full_python=true",
                "full_suites=true",
            ],
        )
        self.assertIn("Total:", out)

    def test_check_fast_selection_call_with_args_git_and_impact(self):
        # Copy scripts into the synthetic repo with a stub run-tests.sh that
        # only records what check_fast.sh selected and passed to --only-from.
        shutil.copy2(str(SCRIPTS_DIR / "module_map.py"), str(self.root / "scripts/module_map.py"))
        shutil.copy2(str(AFFECTED_SCRIPT), str(self.root / "scripts/affected.py"))
        shutil.copy2(str(CHECK_FAST_SCRIPT), str(self.root / "scripts/check_fast.sh"))

        recorded = self.out_dir / "run_tests_selected.txt"
        stub = self.root / "run-tests.sh"
        stub.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" != \"--only-from\" ]; then echo \"bad args: $*\" >&2; exit 9; fi\n"
            "cp \"$2\" \"%s\"\n"
            "exit 0\n" % str(recorded),
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)

        # 1) Explicit file arguments -> --files-from path.
        proc = subprocess.run(
            ["/bin/sh", "scripts/check_fast.sh", "myflames/feat_b.py"],
            cwd=str(self.root),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("python-tests selection: 2 modules (partial)", proc.stdout)
        self.assertIn("PASS python-tests (2 modules)", proc.stdout)
        self.assertEqual(
            recorded.read_text(encoding="utf-8").splitlines(),
            ["test/test_feat_b.py", "test/test_feat_c.py"],
        )

        # 2) local/test_impact.json is automatically passed when present.
        recorded.unlink()
        self.write_json(
            "local/test_impact.json",
            {
                "version": 1,
                "commit": "abc",
                "generated": "2026-12-14T16:00:00Z",
                "python": {"test/test_feat_other.py": ["myflames/feat_b.py"]},
                "suites": {},
            },
        )
        proc = subprocess.run(
            ["/bin/sh", "scripts/check_fast.sh", "myflames/feat_b.py"],
            cwd=str(self.root),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("python-tests selection: 3 modules (partial)", proc.stdout)
        self.assertIn("PASS python-tests (3 modules)", proc.stdout)
        self.assertEqual(
            recorded.read_text(encoding="utf-8").splitlines(),
            ["test/test_feat_b.py", "test/test_feat_c.py", "test/test_feat_other.py"],
        )

        # 3) Docs-only argument selects 0 tests and never calls run-tests.sh.
        recorded.unlink()
        proc = subprocess.run(
            ["/bin/sh", "scripts/check_fast.sh", "docs/guide.md"],
            cwd=str(self.root),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("python-tests selection: 0 modules (partial)", proc.stdout)
        self.assertIn("PASS python-tests (no test modules to run)", proc.stdout)
        self.assertFalse(recorded.exists())

        # 4) Default git change set (no args) uses affected.py without --files-from.
        (self.root / "local/test_impact.json").unlink()
        self.commit_all("add harness scripts to base")
        self.git("branch", "-f", "master", "HEAD")
        self.write("myflames/feat_b.py", "B = 999\n")
        proc = subprocess.run(
            ["/bin/sh", "scripts/check_fast.sh"],
            cwd=str(self.root),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("python-tests selection: 2 modules (partial)", proc.stdout)
        self.assertIn("PASS python-tests (2 modules)", proc.stdout)
        self.assertEqual(
            recorded.read_text(encoding="utf-8").splitlines(),
            ["test/test_feat_b.py", "test/test_feat_c.py"],
        )

        # 5) Full selection prints '(full)' in selection summary.
        recorded.unlink()
        proc = subprocess.run(
            ["/bin/sh", "scripts/check_fast.sh", "pyproject.toml"],
            cwd=str(self.root),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn(
            "python-tests selection: %d modules (full)" % len(ALL_TESTS),
            proc.stdout,
        )
        self.assertIn("PASS python-tests (%d modules)" % len(ALL_TESTS), proc.stdout)
        self.assertEqual(recorded.read_text(encoding="utf-8").splitlines(), ALL_TESTS)

    def test_explicit_base_revision(self):
        self.write("myflames/feat_a.py", "A = 10\n")
        self.commit_all("first commit")
        self.write("myflames/feat_other.py", "OTHER = 10\n")
        self.commit_all("second commit")

        rc, data, _, err = self.run_json("--base", "HEAD~1")
        self.assertEqual(rc, 0, err)
        self.assertEqual(data["base"], "HEAD~1")
        self.assertEqual(data["changed"], ["myflames/feat_other.py"])
        self.assertEqual([e["test"] for e in data["python"]], ["test/test_feat_other.py"])
        self.assertEqual([e["suite"] for e in data["suites"]], ["feat-other.mjs"])


class AffectedStaticAndErrorTests(_RepoMixin, unittest.TestCase):
    """Tests that do not require git (--files-from, --estimate, invalid maps)."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory(prefix="myflames-affected-nogit-")
        self.addCleanup(self._tmpdir.cleanup)
        base_tmp = Path(self._tmpdir.name)
        self.root = base_tmp / "repo"
        self.root.mkdir()
        self.out_dir = base_tmp / "out"
        self.out_dir.mkdir()
        _populate_synthetic_repo(self.root)

    def test_files_from_replaces_git_and_ignores_comments(self):
        # self.root is NOT a git repository; --files-from must still succeed.
        files_list = self.out_dir / "changed.txt"
        files_list.write_text(
            "# comment line\n"
            "\n"
            "  myflames/feat_b.py  \n"
            "# another comment\n"
            "./docs/guide.md\n",
            encoding="utf-8",
        )
        py_out = self.out_dir / "py.txt"
        suites_out = self.out_dir / "suites.txt"
        gh_out = self.out_dir / "gh.txt"

        rc, data, _, err = self.run_json(
            "--files-from", str(files_list),
            "--python-out", str(py_out),
            "--suites-out", str(suites_out),
            "--github-output", str(gh_out),
        )
        self.assertEqual(rc, 0, err)
        self.assertIsNone(data["base"])
        self.assertEqual(data["changed"], ["docs/guide.md", "myflames/feat_b.py"])
        self.assertFalse(data["full_python"])
        self.assertFalse(data["full_suites"])
        self.assertEqual(
            py_out.read_text(encoding="utf-8").splitlines(),
            ["test/test_feat_b.py", "test/test_feat_c.py"],
        )
        self.assertEqual(
            suites_out.read_text(encoding="utf-8").splitlines(),
            ["feat-b.mjs", "feat-c.mjs"],
        )
        self.assertEqual(
            gh_out.read_text(encoding="utf-8").splitlines(),
            [
                "python_count=2",
                "suites_count=2",
                "full_python=false",
                "full_suites=false",
            ],
        )

    def test_estimate_with_duration_files(self):
        self.write_json(
            "scripts/test_durations.json",
            {
                "test_feat_b": 1.25,
                "test_feat_c": 2.5,
                "test_core": 99.0,
            },
        )
        self.write_json(
            "scripts/workspace_suite_durations.json",
            {
                "feat-b.mjs": 4.1,
                "feat-c.mjs": 5.2,
                "shell.mjs": 50.0,
            },
        )
        files_list = self.out_dir / "est.txt"
        files_list.write_text("myflames/feat_b.py\n", encoding="utf-8")

        rc, data, out, err = self.run_json("--files-from", str(files_list), "--estimate")
        self.assertEqual(rc, 0, err)
        self.assertEqual(
            data["estimate"],
            {"python_seconds": 3.75, "suites_seconds": 9.3},
        )
        self.assertIn("python=3.750s", out)
        self.assertIn("suites=9.300s", out)

    def test_invalid_map_exits_2_and_prints_problems(self):
        bad_map = _default_modules_map()
        bad_map["modules"]["feat-b"]["depends"] = ["nonexistent-module"]
        bad_map["modules"]["core"]["layer"] = "bogus-layer"
        self.write_json("scripts/modules.json", bad_map)

        files_list = self.out_dir / "any.txt"
        files_list.write_text("docs/guide.md\n", encoding="utf-8")
        rc, _, err = self.run_affected("--files-from", str(files_list))
        self.assertEqual(rc, 2)
        self.assertIn("nonexistent-module", err)
        self.assertIn("bogus-layer", err)

    def test_missing_files_from_exits_2(self):
        rc, _, err = self.run_affected("--files-from", str(self.out_dir / "missing.txt"))
        self.assertEqual(rc, 2)
        self.assertIn("cannot read", err)

    def test_invalid_impact_map_exits_2(self):
        bad_impact = self.out_dir / "bad_impact.json"
        bad_impact.write_text(json.dumps({"version": 99, "python": {}, "suites": {}}), encoding="utf-8")
        files_list = self.out_dir / "any.txt"
        files_list.write_text("myflames/feat_a.py\n", encoding="utf-8")
        rc, _, err = self.run_affected(
            "--files-from", str(files_list),
            "--impact", str(bad_impact),
        )
        self.assertEqual(rc, 2)
        self.assertIn("version must be 1", err)

    def test_subprocess_cli_exit_2_on_invalid_map(self):
        self.write("scripts/modules.json", "{not valid json\n")
        files_list = self.out_dir / "any.txt"
        files_list.write_text("docs/guide.md\n", encoding="utf-8")
        proc = subprocess.run(
            [
                sys.executable,
                str(AFFECTED_SCRIPT),
                "--root", str(self.root),
                "--files-from", str(files_list),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("invalid JSON", proc.stderr)


if __name__ == "__main__":
    unittest.main()
