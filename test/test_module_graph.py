"""Tests for scripts/module_map.py and scripts/module_graph.py.

Every test builds a small synthetic repository inside a temporary directory
and never reads or modifies the real repository or ~/.myflames.

Run:
  python3 -m unittest discover -s test -p "test_module_graph.py" -v
"""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO / "scripts"


def _load_script(name):
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    spec = importlib.util.spec_from_file_location(name, str(SCRIPTS_DIR / (name + ".py")))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


module_map = _load_script("module_map")
module_graph = _load_script("module_graph")


class SyntheticRepoTestCase(unittest.TestCase):
    """Helper base class creating isolated synthetic repositories."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory(prefix="myflames-module-graph-")
        self.addCleanup(self._tmpdir.cleanup)
        self.root = Path(self._tmpdir.name)

    def write(self, relpath, content):
        path = self.root / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def write_json(self, relpath, data):
        return self.write(relpath, json.dumps(data, indent=2, ensure_ascii=False) + "\n")

    def write_suites(self, entries):
        return self.write_json("scripts/workspace-suites.json", {
            "version": 1,
            "entries": entries,
        })

    def write_map(self, modules, rules=None, relpath="scripts/modules.json", version=1, layers=None):
        data = {
            "version": version,
            "layers": list(module_map.LAYERS) if layers is None else layers,
            "rules": rules if rules is not None else {"full_run": ["pyproject.toml"], "no_tests": ["docs/*"]},
            "modules": modules,
        }
        return self.write_json(relpath, data)

    def run_cli(self, *args):
        """Invoke module_graph.main capturing (returncode, stdout, stderr)."""
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = module_graph.main(["--root", str(self.root)] + list(args))
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def build_clean_repo(self):
        """Create a small valid multi-layer repo that passes `check` cleanly."""
        self.write("myflames/__init__.py", "__version__ = '1.0.0'\n")
        self.write("myflames/core_a.py", "VAL = 1\n")
        self.write("myflames/plat_a.py", "from .core_a import VAL\n")
        self.write("myflames/feat_base.py", "from .plat_a import VAL\n")
        self.write("myflames/feat_top.py", "from .feat_base import VAL\n")
        self.write("apps/workspace/src/main.tsx", "import './app.css';\nexport const x = 1;\n")
        self.write("apps/workspace/src/app.css", "body { color: #000; }\n")
        self.write("scripts/unmapped_tool.py", "print('ok')\n")
        self.write("test/test_core.py", "import unittest\n")
        self.write("test/test_feat.py", "import unittest\n")
        self.write_suites({
            "app.mjs": {"kind": "suite"},
            "live-check.mjs": {"kind": "live"},
            "helper.mjs": {"kind": "helper"},
            "seed.py": {"kind": "fixture"},
        })
        self.write_map({
            "core": {
                "layer": "core",
                "description": "core primitives",
                "python": ["myflames/__init__.py", "myflames/core_a.py"],
                "workspace": [],
                "scripts": [],
                "tests": ["test/test_core.py"],
                "suites": [],
            },
            "platform": {
                "layer": "platform",
                "description": "platform runtime",
                "python": ["myflames/plat_a.py"],
                "workspace": [],
                "scripts": [],
                "tests": ["test/test_core.py"],
                "suites": [],
            },
            "feat_base": {
                "layer": "feature",
                "description": "base feature",
                "depends": [],
                "python": ["myflames/feat_base.py"],
                "workspace": [],
                "scripts": [],
                "tests": ["test/test_feat.py"],
                "suites": ["live-check.mjs"],
            },
            "feat_top": {
                "layer": "feature",
                "description": "top feature",
                "depends": ["feat_base"],
                "python": ["myflames/feat_top.py"],
                "workspace": [],
                "scripts": [],
                "tests": ["test/test_feat.py"],
                "suites": [],
            },
            "ui": {
                "layer": "shell",
                "description": "workspace shell",
                "python": [],
                "workspace": ["apps/workspace/src/*"],
                "scripts": [],
                "tests": [],
                "suites": ["app.mjs"],
            },
        })


class TestMapValidationAndOwnership(SyntheticRepoTestCase):

    def test_valid_map_loads_and_check_passes(self):
        self.build_clean_repo()
        mmap = module_map.load(self.root)
        self.assertEqual(list(mmap.modules.keys()), ["core", "platform", "feat_base", "feat_top", "ui"])
        self.assertEqual(mmap.full_run, ["pyproject.toml"])
        self.assertEqual(mmap.no_tests, ["docs/*"])
        self.assertEqual(mmap.tests_for("core"), ["test/test_core.py"])
        self.assertEqual(mmap.suites_for("ui"), ["app.mjs"])
        self.assertEqual(module_map.dependents(mmap, "feat_base"), ["feat_top"])
        self.assertEqual(module_map.dependents(mmap, "feat_top"), [])

        code, out, err = self.run_cli("check")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), "module map: OK (5 modules, 0 baseline violations)")
        self.assertEqual(err, "")

    def test_transitive_dependents(self):
        self.write("myflames/a.py", "")
        self.write("myflames/b.py", "")
        self.write("myflames/c.py", "")
        self.write("myflames/d.py", "")
        self.write_map({
            "a": {"layer": "feature", "depends": [], "python": ["myflames/a.py"]},
            "b": {"layer": "feature", "depends": ["a"], "python": ["myflames/b.py"]},
            "c": {"layer": "feature", "depends": ["b"], "python": ["myflames/c.py"]},
            "d": {"layer": "feature", "depends": ["b"], "python": ["myflames/d.py"]},
        })
        mmap = module_map.load(self.root)
        self.assertEqual(module_map.dependents(mmap, "a"), ["b", "c", "d"])
        self.assertEqual(module_map.dependents(mmap, "b"), ["c", "d"])
        self.assertEqual(module_map.dependents(mmap, "c"), [])

    def test_owner_exact_globs_and_cli(self):
        self.write("myflames/parser.py", "")
        self.write("myflames/teach/cache_family/lesson.py", "")
        self.write("apps/workspace/src/charts/flamegraph.ts", "")
        self.write("scripts/release_notes.py", "")
        self.write("scripts/other.py", "")
        self.write_map({
            "core": {"layer": "core", "python": ["myflames/parser.py"]},
            "teach": {"layer": "feature", "depends": [], "python": ["myflames/teach/*"]},
            "charts": {"layer": "shell", "workspace": ["apps/workspace/src/charts/*"]},
            "release": {"layer": "tooling", "scripts": ["scripts/release_*.py"]},
        })
        mmap = module_map.load(self.root)
        self.assertEqual(mmap.owner("myflames/parser.py"), "core")
        self.assertEqual(mmap.owner("myflames/teach/cache_family/lesson.py"), "teach")
        self.assertEqual(mmap.owner("apps/workspace/src/charts/flamegraph.ts"), "charts")
        self.assertEqual(mmap.owner("scripts/release_notes.py"), "release")
        self.assertIsNone(mmap.owner("scripts/other.py"))
        self.assertTrue(mmap.matches("myflames/teach/a/b.py", ["myflames/teach/*"]))
        self.assertFalse(mmap.matches("myflames/Teach/a.py", ["myflames/teach/*"]))

        code, out, err = self.run_cli(
            "owner",
            "myflames/parser.py",
            "myflames/teach/cache_family/lesson.py",
            "scripts/other.py",
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            out.splitlines(),
            [
                "myflames/parser.py\tcore",
                "myflames/teach/cache_family/lesson.py\tteach",
                "scripts/other.py\tunmapped",
            ],
        )

    def test_unknown_layer_rejected(self):
        self.write("myflames/a.py", "")
        self.write_map({
            "bad": {"layer": "widgets", "python": ["myflames/a.py"]},
        })
        with self.assertRaises(module_map.MapError) as ctx:
            module_map.load(self.root)
        self.assertTrue(any("unknown layer" in p for p in ctx.exception.problems))

        code, _, err = self.run_cli("check")
        self.assertEqual(code, 1)
        self.assertIn("ERROR:", err)
        self.assertIn("unknown layer", err)

    def test_file_owned_twice_rejected(self):
        self.write("myflames/a.py", "")
        self.write("apps/workspace/src/app.ts", "")
        self.write("scripts/tool.py", "")
        self.write_map({
            "mod1": {
                "layer": "core",
                "python": ["myflames/*"],
                "workspace": ["apps/workspace/src/*"],
                "scripts": ["scripts/*"],
            },
            "mod2": {
                "layer": "platform",
                "python": ["myflames/a.py"],
                "workspace": ["apps/workspace/src/app.ts"],
                "scripts": ["scripts/tool.py"],
            },
        })
        with self.assertRaises(module_map.MapError) as ctx:
            module_map.load(self.root)
        joined = "\n".join(ctx.exception.problems)
        self.assertIn("myflames/a.py", joined)
        self.assertIn("apps/workspace/src/app.ts", joined)
        self.assertIn("scripts/tool.py", joined)
        self.assertTrue(all("owned by multiple modules" in p for p in ctx.exception.problems))

        code, _, err = self.run_cli("check")
        self.assertEqual(code, 1)
        self.assertIn("owned by multiple modules", err)

    def test_depends_validation_errors(self):
        self.write("myflames/core.py", "")
        self.write("myflames/a.py", "")
        self.write("myflames/b.py", "")
        self.write("myflames/c.py", "")
        self.write_map({
            "core_mod": {
                "layer": "core",
                "depends": ["feat_a"],
                "python": ["myflames/core.py"],
            },
            "feat_a": {
                "layer": "feature",
                "depends": ["feat_a", "missing_mod", "core_mod", "feat_b"],
                "python": ["myflames/a.py"],
            },
            "feat_b": {
                "layer": "feature",
                "depends": ["feat_c"],
                "python": ["myflames/b.py"],
            },
            "feat_c": {
                "layer": "feature",
                "depends": ["feat_a"],
                "python": ["myflames/c.py"],
            },
        })
        with self.assertRaises(module_map.MapError) as ctx:
            module_map.load(self.root)
        joined = "\n".join(ctx.exception.problems)
        self.assertIn("only allowed on feature modules", joined)
        self.assertIn("depends on itself", joined)
        self.assertIn("depends on unknown module 'missing_mod'", joined)
        self.assertIn("depends on non-feature module 'core_mod'", joined)
        self.assertIn("cyclic feature depends", joined)

        code, _, err = self.run_cli("check")
        self.assertEqual(code, 1)
        self.assertIn("only allowed on feature modules", err)
        self.assertIn("cyclic feature depends", err)

    def test_unknown_suite_and_helper_suite_rejected(self):
        self.write("myflames/a.py", "")
        self.write_suites({
            "real.mjs": {"kind": "suite"},
            "helper.mjs": {"kind": "helper"},
        })
        self.write_map({
            "a": {
                "layer": "core",
                "python": ["myflames/a.py"],
                "suites": ["real.mjs", "ghost.mjs", "helper.mjs"],
            },
        })
        with self.assertRaises(module_map.MapError) as ctx:
            module_map.load(self.root)
        joined = "\n".join(ctx.exception.problems)
        self.assertIn("unknown suite name 'ghost.mjs'", joined)
        self.assertIn("unknown suite name 'helper.mjs'", joined)

    def test_tests_glob_matching_nothing_rejected(self):
        self.write("myflames/a.py", "")
        self.write("test/test_real.py", "")
        self.write_map({
            "a": {
                "layer": "core",
                "python": ["myflames/a.py"],
                "tests": ["test/test_real.py", "test/test_missing_*.py"],
            },
        })
        with self.assertRaises(module_map.MapError) as ctx:
            module_map.load(self.root)
        joined = "\n".join(ctx.exception.problems)
        self.assertIn("test/test_missing_*.py", joined)
        self.assertIn("matches no test/test_*.py file", joined)

    def test_unmapped_source_test_and_suite_detected(self):
        self.build_clean_repo()
        self.write("myflames/orphan.py", "X = 1\n")
        self.write("apps/workspace/src/orphan.json", "{}\n")
        self.write("test/test_orphan.py", "")
        self.write_suites({
            "app.mjs": {"kind": "suite"},
            "live-check.mjs": {"kind": "live"},
            "orphan-suite.mjs": {"kind": "suite"},
            "orphan-live.mjs": {"kind": "live"},
            "helper.mjs": {"kind": "helper"},
        })
        # Map ui explicitly so orphan.json is unmapped.
        self.write_map({
            "core": {"layer": "core", "python": ["myflames/__init__.py", "myflames/core_a.py"],
                     "tests": ["test/test_core.py"]},
            "platform": {"layer": "platform", "python": ["myflames/plat_a.py"]},
            "feat_base": {"layer": "feature", "depends": [], "python": ["myflames/feat_base.py"],
                          "tests": ["test/test_feat.py"], "suites": ["live-check.mjs"]},
            "feat_top": {"layer": "feature", "depends": ["feat_base"], "python": ["myflames/feat_top.py"]},
            "ui": {"layer": "shell", "workspace": ["apps/workspace/src/main.tsx", "apps/workspace/src/app.css"],
                   "suites": ["app.mjs"]},
        })

        code, _, err = self.run_cli("check")
        self.assertEqual(code, 1)
        self.assertIn("unmapped source file: myflames/orphan.py", err)
        self.assertIn("unmapped source file: apps/workspace/src/orphan.json", err)
        self.assertIn("unmapped test file: test/test_orphan.py", err)
        self.assertIn("unmapped suite: orphan-suite.mjs", err)
        self.assertIn("unmapped suite: orphan-live.mjs", err)
        self.assertNotIn("helper.mjs", err)
        self.assertNotIn("unmapped_tool.py", err)


class TestPythonImports(SyntheticRepoTestCase):

    def test_python_import_forms_and_syntax_error(self):
        self.write("myflames/__init__.py", "VERSION = '1'\n")
        self.write("myflames/top.py", "TOP = 1\n")
        self.write("myflames/helper.py", "HELP = 1\n")
        self.write("myflames/pkg/__init__.py", "PKG_CONST = 1\n")
        self.write("myflames/pkg/sub.py", "SUB = 1\n")
        self.write("myflames/pkg/nest/__init__.py", "NEST = 1\n")
        self.write(
            "myflames/pkg/nest/deep.py",
            "\n".join([
                "import os",
                "import json as _json",
                "import myflames.top",
                "from . import sib",
                "from .. import sub",
                "from .. import PKG_CONST",
                "from ..sub import SUB",
                "from ... import helper",
                "from myflames.pkg import sub as sub_alias, PKG_CONST as c2",
                "",
                "def inside_fn():",
                "    from myflames import __init__ as _i",
                "    import myflames.pkg.nest",
                "    from . import local_only_symbol",
                "    return _i",
            ]) + "\n",
        )
        self.write("myflames/pkg/nest/sib.py", "SIB = 1\n")
        self.write(
            "myflames/caller.py",
            "\n".join([
                "from . import helper",
                "from .pkg import sub",
                "from .pkg import nest",
                "from .pkg import PKG_CONST",
            ]) + "\n",
        )
        self.write("myflames/broken.py", "def bad(:\n    pass\n")

        errors = []
        imports = module_map.python_imports(self.root, errors=errors)

        self.assertEqual(
            imports["myflames/caller.py"],
            {
                "myflames/helper.py",
                "myflames/pkg/sub.py",
                "myflames/pkg/nest/__init__.py",
                "myflames/pkg/__init__.py",
            },
        )

        deep_targets = imports["myflames/pkg/nest/deep.py"]
        self.assertEqual(
            deep_targets,
            {
                "myflames/top.py",
                "myflames/pkg/nest/sib.py",
                "myflames/pkg/sub.py",
                "myflames/pkg/__init__.py",
                "myflames/helper.py",
                "myflames/__init__.py",
                "myflames/pkg/nest/__init__.py",
            },
        )
        # Syntax error is reported, not raised as a crash.
        self.assertEqual(len(errors), 1)
        self.assertIn("myflames/broken.py", errors[0])
        self.assertEqual(imports["myflames/broken.py"], set())

        # Calling without errors list also does not crash.
        imports_no_err = module_map.python_imports(self.root)
        self.assertEqual(imports_no_err["myflames/broken.py"], set())

        # `check` reports syntax error and exits 1 without traceback.
        self.write_map({"all": {"layer": "feature", "depends": [], "python": ["myflames/*"]}})
        code, _, err = self.run_cli("check")
        self.assertEqual(code, 1)
        self.assertIn("ERROR:", err)
        self.assertIn("myflames/broken.py", err)


class TestTypeScriptImports(SyntheticRepoTestCase):

    def test_typescript_import_forms_and_resolution(self):
        self.write("apps/workspace/src/static_mod.ts", "export const a = 1;\n")
        self.write("apps/workspace/src/types.ts", "export type T = string;\n")
        self.write("apps/workspace/src/reexp.ts", "export const r = 2;\n")
        self.write("apps/workspace/src/star.ts", "export const s = 3;\n")
        self.write("apps/workspace/src/styles.css", "body {}\n")
        self.write("apps/workspace/src/lazy.tsx", "export default function Lazy() { return null; }\n")
        self.write("apps/workspace/src/multi.ts", "export const x = 1; export const y = 2;\n")
        self.write("apps/workspace/src/rawdata.css", ".a {}\n")
        self.write("apps/workspace/src/sub/index.ts", "export const idx = 1;\n")
        self.write("apps/workspace/src/sub/child.ts", "import { a } from '../static_mod';\nexport const c = a;\n")
        self.write("apps/workspace/src/subx/index.tsx", "export const idxx = 1;\n")
        self.write("apps/workspace/src/legacy.mjs", "export const m = 1;\n")
        self.write("apps/workspace/src/commented.ts", "export const nope = 1;\n")
        self.write(
            "apps/workspace/src/entry.tsx",
            "\n".join([
                "import React from 'react';",
                "import { state } from '@codemirror/state';",
                "import { a } from './static_mod';",
                "import type { T } from './types';",
                "export { r } from './reexp';",
                "export * from './star';",
                "import './styles.css';",
                "import {",
                "  x,",
                "  y,",
                "} from './multi';",
                "import rawCss from './rawdata.css?raw';",
                "import { idx } from './sub';",
                "import { idxx } from './subx';",
                "import { m } from './legacy';",
                "// import { nope } from './commented';",
                "/* import './commented'; */",
                "const url = 'https://example.com'; import { a as a2 } from './static_mod';",
                "export async function load() {",
                "  const bare = await import('lodash');",
                "  const mod = await import(/* chunk */ './lazy?raw');",
                "  return [bare, mod, url, rawCss, a, a2, x, y, idx, idxx, m];",
                "}",
            ]) + "\n",
        )

        ws_imp = module_map.workspace_imports(self.root)
        self.assertEqual(
            ws_imp["apps/workspace/src/entry.tsx"],
            {
                "apps/workspace/src/static_mod.ts",
                "apps/workspace/src/types.ts",
                "apps/workspace/src/reexp.ts",
                "apps/workspace/src/star.ts",
                "apps/workspace/src/styles.css",
                "apps/workspace/src/multi.ts",
                "apps/workspace/src/rawdata.css",
                "apps/workspace/src/sub/index.ts",
                "apps/workspace/src/subx/index.tsx",
                "apps/workspace/src/legacy.mjs",
                "apps/workspace/src/lazy.tsx",
            },
        )
        self.assertEqual(
            ws_imp["apps/workspace/src/sub/child.ts"],
            {"apps/workspace/src/static_mod.ts"},
        )
        self.assertNotIn("apps/workspace/src/commented.ts", ws_imp["apps/workspace/src/entry.tsx"])


class TestViolationsAndBaseline(SyntheticRepoTestCase):

    def test_layer_and_undeclared_violation_rules(self):
        self.write("myflames/core_a.py", "from .core_b import B\nfrom .plat import P\n")
        self.write("myflames/core_b.py", "B = 1\n")
        self.write("myflames/plat.py", "from .core_b import B\nfrom .feat_a import FA\nP = 1\n")
        self.write(
            "myflames/feat_a.py",
            "\n".join([
                "from .core_b import B",
                "from .plat import P",
                "from .feat_a_helper import H",
                "from .feat_b import FB",
                "from .feat_c import FC",
                "from .shell_mod import S",
                "FA = 1",
            ]) + "\n",
        )
        self.write("myflames/feat_a_helper.py", "from .feat_a import FA\nH = 1\n")
        self.write("myflames/feat_b.py", "FB = 1\n")
        self.write("myflames/feat_c.py", "FC = 1\n")
        self.write(
            "myflames/shell_mod.py",
            "from .core_b import B\nfrom .plat import P\nfrom .feat_a import FA\nS = 1\n",
        )
        self.write("myflames/tool_mod.py", "from .shell_mod import S\n")

        self.write_map({
            "core_a": {"layer": "core", "python": ["myflames/core_a.py"]},
            "core_b": {"layer": "core", "python": ["myflames/core_b.py"]},
            "plat": {"layer": "platform", "python": ["myflames/plat.py"]},
            "feat_a": {
                "layer": "feature",
                "depends": ["feat_b"],
                "python": ["myflames/feat_a.py", "myflames/feat_a_helper.py"],
            },
            "feat_b": {"layer": "feature", "depends": [], "python": ["myflames/feat_b.py"]},
            "feat_c": {"layer": "feature", "depends": [], "python": ["myflames/feat_c.py"]},
            "shell": {"layer": "shell", "python": ["myflames/shell_mod.py"]},
            "tooling": {"layer": "tooling", "python": ["myflames/tool_mod.py"]},
        })

        mmap = module_map.load(self.root)
        imp = module_map.python_imports(self.root)
        viols = module_map.violations(mmap, imp)
        lines = [str(v) for v in viols]
        self.assertEqual(
            lines,
            [
                "myflames/core_a.py -> myflames/plat.py [layer]",
                "myflames/feat_a.py -> myflames/feat_c.py [undeclared]",
                "myflames/feat_a.py -> myflames/shell_mod.py [layer]",
                "myflames/plat.py -> myflames/feat_a.py [layer]",
            ],
        )

    def test_baseline_init_check_stale_and_prune(self):
        self.write("myflames/core_a.py", "from .plat_a import P\n")
        self.write("myflames/plat_a.py", "P = 1\n")
        self.write("myflames/feat_a.py", "FA = 1\n")
        self.write_map({
            "core": {"layer": "core", "python": ["myflames/core_a.py"]},
            "plat": {"layer": "platform", "python": ["myflames/plat_a.py"]},
            "feat": {"layer": "feature", "depends": [], "python": ["myflames/feat_a.py"]},
        })

        # Without baseline, violation fails check.
        code, _, err = self.run_cli("check")
        self.assertEqual(code, 1)
        self.assertIn("new violation not in baseline", err)
        self.assertIn("myflames/core_a.py -> myflames/plat_a.py [layer]", err)

        # init-baseline writes current violations.
        code, out, err = self.run_cli("init-baseline")
        self.assertEqual(code, 0, err)
        self.assertIn("Wrote 1 baseline violations", out)

        # init-baseline refuses existing file without --force.
        code, _, err = self.run_cli("init-baseline")
        self.assertEqual(code, 1)
        self.assertIn("already exists", err)

        # check now passes with 1 baseline violation.
        code, out, err = self.run_cli("check")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), "module map: OK (3 modules, 1 baseline violations)")

        # Fix the old violation AND introduce a brand new one.
        self.write("myflames/core_a.py", "C = 1\n")
        self.write("myflames/plat_a.py", "from .feat_a import FA\nP = 1\n")

        code, _, err = self.run_cli("check")
        self.assertEqual(code, 1)
        self.assertIn("new violation not in baseline: myflames/plat_a.py -> myflames/feat_a.py [layer]", err)
        self.assertIn("prune-baseline", err)
        self.assertIn("myflames/core_a.py -> myflames/plat_a.py [layer]", err)

        # prune-baseline removes stale entry ONLY and never adds the new violation.
        code, out, err = self.run_cli("prune-baseline")
        self.assertEqual(code, 0, err)
        self.assertIn("Pruned 1 stale baseline entries (0 remaining).", out)
        baseline_data = json.loads((self.root / "scripts/module_baseline.json").read_text(encoding="utf-8"))
        self.assertEqual(baseline_data, {"version": 1, "violations": []})

        # init-baseline --force overwrites with the new violation.
        code, out, err = self.run_cli("init-baseline", "--force")
        self.assertEqual(code, 0, err)
        baseline_data = json.loads((self.root / "scripts/module_baseline.json").read_text(encoding="utf-8"))
        self.assertEqual(
            baseline_data,
            {"version": 1, "violations": ["myflames/plat_a.py -> myflames/feat_a.py [layer]"]},
        )
        code, out, err = self.run_cli("check")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), "module map: OK (3 modules, 1 baseline violations)")


class TestSuggestDependsAndReport(SyntheticRepoTestCase):

    def test_suggest_depends_weighted_cycle_and_write(self):
        # feat_a -> feat_b has weight 3; feat_b -> feat_a has weight 1.
        # feat_b -> feat_c has weight 2; feat_c -> feat_a has weight 1 (would close A->B->C->A).
        self.write("myflames/a1.py", "from .b1 import B1\nfrom .b2 import B2\n")
        self.write("myflames/a2.py", "from .b1 import B1\nA2 = 1\n")
        self.write("myflames/b1.py", "from .a2 import A2\nfrom .c1 import C1\nB1 = 1\n")
        self.write("myflames/b2.py", "from .c1 import C1\nB2 = 1\n")
        self.write("myflames/c1.py", "from .a2 import A2\nC1 = 1\n")
        self.write("myflames/core_u.py", "U = 1\n")

        # Put modules intentionally out of layer/name order to verify --write reorders them.
        self.write_map({
            "feat_c": {"layer": "feature", "description": "C", "depends": [], "python": ["myflames/c1.py"]},
            "core_u": {"layer": "core", "description": "Core", "python": ["myflames/core_u.py"]},
            "feat_b": {"layer": "feature", "description": "B", "depends": [], "python": ["myflames/b1.py", "myflames/b2.py"]},
            "feat_a": {"layer": "feature", "description": "A", "depends": [], "python": ["myflames/a1.py", "myflames/a2.py"]},
        })

        code, out, err = self.run_cli("suggest-depends")
        self.assertEqual(code, 0, err)
        self.assertIn("feat_a: feat_b", out)
        self.assertIn("feat_b: feat_c", out)
        self.assertIn("feat_c: (none)", out)
        self.assertIn("feat_b -> feat_a (weight 1)", out)
        self.assertIn("feat_c -> feat_a (weight 1)", out)

        code, out, err = self.run_cli("suggest-depends", "--write")
        self.assertEqual(code, 0, err)
        text = (self.root / "scripts/modules.json").read_text(encoding="utf-8")
        self.assertTrue(text.endswith("\n"))
        raw = json.loads(text)
        # Module keys ordered by layers then name.
        self.assertEqual(list(raw["modules"].keys()), ["core_u", "feat_a", "feat_b", "feat_c"])
        self.assertEqual(raw["modules"]["feat_a"]["depends"], ["feat_b"])
        self.assertEqual(raw["modules"]["feat_b"]["depends"], ["feat_c"])
        self.assertEqual(raw["modules"]["feat_c"]["depends"], [])
        self.assertEqual(raw["modules"]["core_u"]["description"], "Core")
        self.assertNotIn("depends", raw["modules"]["core_u"])
        # Rewritten map still loads cleanly.
        mmap = module_map.load(self.root)
        self.assertEqual(mmap.modules["feat_a"].depends, ["feat_b"])

    def test_suggest_depends_tie_breaks_by_name(self):
        self.write("myflames/a.py", "from .b import B\nA = 1\n")
        self.write("myflames/b.py", "from .a import A\nB = 1\n")
        self.write_map({
            "alpha": {"layer": "feature", "depends": [], "python": ["myflames/a.py"]},
            "beta": {"layer": "feature", "depends": [], "python": ["myflames/b.py"]},
        })
        code, out, err = self.run_cli("suggest-depends")
        self.assertEqual(code, 0, err)
        self.assertIn("alpha: beta", out)
        self.assertIn("beta: (none)", out)
        self.assertIn("beta -> alpha (weight 1)", out)

    def test_report_fan_in_and_fan_out_top_15_limit(self):
        imports_lines = []
        for idx in range(20):
            name = "m%02d" % idx
            self.write("myflames/%s.py" % name, "X = %d\n" % idx)
            imports_lines.append("from .%s import X as X%d" % (name, idx))
        self.write("myflames/hub.py", "\n".join(imports_lines) + "\n")
        self.write_map({"all": {"layer": "feature", "depends": [], "python": ["myflames/*"]}})
        code, out, err = self.run_cli("report", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(len(data["fan_in"]), 15)
        self.assertEqual(len(data["fan_out"]), 1)
        self.assertEqual(data["fan_out"][0]["file"], "myflames/hub.py")
        self.assertEqual(data["fan_out"][0]["count"], 20)

    def test_report_json_keys_cycles_fan_and_violations(self):
        # Cross-module cycle between feat_a/a.py and feat_b/b.py;
        # intra-module cycle between feat_a/a1.py and feat_a/a2.py (must NOT be in cross-module cycles).
        self.write("myflames/a.py", "from .b import B\nA = 1\n")
        self.write("myflames/b.py", "from .a import A\nB = 1\n")
        self.write("myflames/a1.py", "from .a2 import A2\nA1 = 1\n")
        self.write("myflames/a2.py", "from .a1 import A1\nA2 = 1\n")
        self.write("myflames/unmapped.py", "U = 1\n")
        self.write_map({
            "feat_a": {"layer": "feature", "depends": [], "python": ["myflames/a.py", "myflames/a1.py", "myflames/a2.py"]},
            "feat_b": {"layer": "feature", "depends": [], "python": ["myflames/b.py"]},
        })

        code, out, err = self.run_cli("report", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(
            set(data.keys()),
            {"modules", "edges", "cycles", "fan_in", "fan_out", "violations", "unmapped"},
        )
        self.assertEqual(data["unmapped"], ["myflames/unmapped.py"])
        self.assertEqual(len(data["cycles"]), 1)
        self.assertEqual(data["cycles"][0]["modules"], ["feat_a", "feat_b"])
        self.assertEqual(
            [item["file"] for item in data["cycles"][0]["files"]],
            ["myflames/a.py", "myflames/b.py"],
        )
        self.assertEqual(data["violations"]["total"], 2)
        self.assertEqual(data["violations"]["by_kind"], {"layer": 0, "undeclared": 2})
        self.assertEqual(len(data["violations"]["by_module_pair"]), 2)
        self.assertEqual(len(data["edges"]), 2)
        self.assertTrue(len(data["fan_in"]) > 0)
        self.assertTrue(len(data["fan_out"]) > 0)

        # Plain text report also works.
        code, text_out, err = self.run_cli("report")
        self.assertEqual(code, 0, err)
        self.assertIn("Cross-module cycles (1):", text_out)
        self.assertIn("Unmapped files (1):", text_out)


class TestExitCodesAndMapFlag(SyntheticRepoTestCase):

    def test_exit_codes_0_1_2_and_custom_map_path(self):
        self.build_clean_repo()
        alt_map = self.root / "custom_map.json"
        alt_map.write_text((self.root / "scripts/modules.json").read_text(encoding="utf-8"), encoding="utf-8")

        # Exit 0 via subprocess with --map after subcommand.
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "module_graph.py"), "check",
             "--root", str(self.root), "--map", str(alt_map)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("module map: OK", proc.stdout)

        # Exit 1 on check failure.
        self.write("myflames/extra.py", "X = 1\n")
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "module_graph.py"),
             "--root", str(self.root), "--map", str(alt_map), "check"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("ERROR: unmapped source file: myflames/extra.py", proc.stderr)

        # Exit 2 on invalid JSON in map.
        bad_map = self.write("bad.json", "{not valid json\n")
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "module_graph.py"),
             "--root", str(self.root), "--map", str(bad_map), "check"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("invalid JSON", proc.stderr)

        # Exit 2 on unreadable/missing map.
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "module_graph.py"),
             "--root", str(self.root), "--map", str(self.root / "missing.json"), "check"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("cannot read", proc.stderr)

        # Exit 2 on usage error (missing subcommand).
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "module_graph.py")],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
        self.assertEqual(proc.returncode, 2)

        # Exit 2 on invalid JSON in baseline.
        self.write("scripts/module_baseline.json", "[not object\n")
        code, _, err = self.run_cli("check")
        self.assertEqual(code, 2)
        self.assertIn("invalid JSON", err)

        # Exit 2 on invalid JSON in scripts/workspace-suites.json.
        (self.root / "scripts/module_baseline.json").unlink()
        self.write("scripts/workspace-suites.json", "{bad\n")
        code, _, err = self.run_cli("check")
        self.assertEqual(code, 2)
        self.assertIn("invalid JSON", err)

        # Exit 2 on unknown CLI flag.
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "module_graph.py"), "check", "--no-such-flag"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
