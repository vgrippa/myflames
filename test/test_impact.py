"""The impact hook (scripts/impact/sitecustomize.py) and scripts/impact_map.py."""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "scripts" / "impact" / "sitecustomize.py"
MAP = ROOT / "scripts" / "impact_map.py"
spec = importlib.util.spec_from_file_location("impact_map_under_test", str(MAP))
impact_map = importlib.util.module_from_spec(spec)
spec.loader.exec_module(impact_map)

MODERN = sys.version_info >= (3, 12)


class HookTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="impact-hook-")
        self.addCleanup(self.temporary.cleanup)
        self.repo = Path(self.temporary.name) / "repo"
        (self.repo / "scripts" / "impact").mkdir(parents=True)
        shutil.copy(str(HOOK), str(self.repo / "scripts" / "impact" / "sitecustomize.py"))
        (self.repo / "myflames").mkdir()
        (self.repo / "myflames" / "inside.py").write_text("def f():\n    return 1\n", encoding="utf-8")
        (self.repo / "other.py").write_text("def g():\n    return 2\n", encoding="utf-8")
        self.out = Path(self.temporary.name) / "out"

    def run_python(self, code, set_out=True, set_label=True, label="test/test_demo.py", timeout=60):
        env = os.environ.copy()
        for key in ("MYFLAMES_IMPACT_OUT", "MYFLAMES_IMPACT_LABEL"):
            env.pop(key, None)
        if set_out:
            env["MYFLAMES_IMPACT_OUT"] = str(self.out)
        if set_label:
            env["MYFLAMES_IMPACT_LABEL"] = label
        env["PYTHONPATH"] = os.pathsep.join(
            [str(self.repo / "scripts" / "impact"), str(self.repo)])
        process = subprocess.run([sys.executable, "-c", textwrap.dedent(code)], env=env, cwd=str(self.repo),
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
        self.assertEqual(process.returncode, 0, process.stdout.decode())
        return process.stdout.decode()

    def records(self):
        return sorted(self.out.glob("*.txt")) if self.out.exists() else []

    @unittest.skipUnless(MODERN, "needs sys.monitoring (Python 3.12+)")
    def test_records_exactly_the_executed_repository_file(self):
        self.run_python("""
            import json, other
            import myflames.inside as inside
            inside.f()
            other.g()
        """)
        files = self.records()
        self.assertEqual(len(files), 1, files)
        self.assertRegex(files[0].name, r"^test__test_demo\.py~\d+\.txt$")
        self.assertEqual(files[0].read_text(encoding="utf-8").splitlines(), ["myflames/inside.py"])

    @unittest.skipUnless(MODERN, "needs sys.monitoring (Python 3.12+)")
    def test_each_file_is_recorded_once_per_process(self):
        self.run_python("""
            import myflames.inside as inside
            for _ in range(5):
                inside.f()
            import importlib
            importlib.reload(inside)
        """)
        lines = self.records()[0].read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines, ["myflames/inside.py"])

    @unittest.skipUnless(MODERN, "needs sys.monitoring (Python 3.12+)")
    def test_dotdot_and_relative_import_paths_are_normalized(self):
        (self.repo / "tests").mkdir()
        self.run_python("""
            import os, sys
            sys.path.insert(0, os.path.join(os.getcwd(), "tests", ".."))
            import myflames.inside as inside
            inside.f()
        """)
        self.assertEqual(self.records()[0].read_text(encoding="utf-8").splitlines(), ["myflames/inside.py"])

    def test_no_op_without_the_environment(self):
        code = "import myflames.inside as inside; inside.f()"
        self.run_python(code, set_out=False, set_label=True)
        self.assertEqual(self.records(), [])
        self.run_python(code, set_out=True, set_label=False)
        self.assertEqual(self.records(), [])
        self.assertFalse(self.out.exists())

    @unittest.skipUnless(MODERN, "needs sys.monitoring (Python 3.12+)")
    def test_import_only_records_nothing_and_calling_function_records_it(self):
        (self.repo / "myflames" / "imported_only.py").write_text(
            "VALUE = 42\n"
            "class Box:\n"
            "    TAG = 'box'\n"
            "    def get(self):\n"
            "        return self.TAG\n"
            "def run():\n"
            "    return VALUE\n",
            encoding="utf-8",
        )
        # Importing a module (executing module and class bodies) records nothing.
        self.run_python("""
            import myflames.imported_only as imported_only
            assert imported_only.VALUE == 42
            assert imported_only.Box.TAG == 'box'
        """)
        self.assertEqual(self.records(), [])

        # Calling a function in inside.py while only importing imported_only.py
        # records only inside.py.
        self.run_python("""
            import myflames.imported_only as imported_only
            import myflames.inside as inside
            assert imported_only.VALUE == 42
            inside.f()
        """)
        files = self.records()
        self.assertEqual(len(files), 1, files)
        self.assertEqual(files[0].read_text(encoding="utf-8").splitlines(), ["myflames/inside.py"])

        # Calling a function in imported_only.py records it.
        self.out = Path(self.temporary.name) / "out_called"
        self.run_python("""
            import myflames.imported_only as imported_only
            assert imported_only.run() == 42
        """)
        files = self.records()
        self.assertEqual(len(files), 1, files)
        self.assertEqual(
            files[0].read_text(encoding="utf-8").splitlines(),
            ["myflames/imported_only.py"],
        )

    @unittest.skipUnless(MODERN and hasattr(os, "fork"), "needs sys.monitoring and fork")
    def test_a_forked_child_writes_its_own_file(self):
        (self.repo / "myflames" / "child_only.py").write_text(
            "VALUE = 3\ndef read_value():\n    return VALUE\n",
            encoding="utf-8",
        )
        self.run_python("""
            import os, sys
            import myflames.inside as inside
            inside.f()
            pid = os.fork()
            if pid == 0:
                import myflames.child_only
                myflames.child_only.read_value()
                os._exit(0)
            os.waitpid(pid, 0)
        """)
        files = self.records()
        self.assertEqual(len(files), 2, files)
        contents = sorted(path.read_text(encoding="utf-8").strip() for path in files)
        self.assertEqual(contents, ["myflames/child_only.py", "myflames/inside.py"])

    @unittest.skipUnless(MODERN and os.name != "nt", "needs sys.monitoring and POSIX symlinks")
    def test_refuses_symlink_at_record_path(self):
        self.out.mkdir(parents=True, exist_ok=True)
        target = Path(self.temporary.name) / "target.txt"
        target.write_text("untouched\n", encoding="utf-8")
        self.run_python("""
            import os
            link = os.path.join(os.environ["MYFLAMES_IMPACT_OUT"], "test__test_demo.py~%%d.txt" %% os.getpid())
            os.symlink(%r, link)
            import myflames.inside as inside
            assert inside.f() == 1
        """ % str(target))
        self.assertEqual(target.read_text(encoding="utf-8"), "untouched\n")
        links = list(self.out.glob("*.txt"))
        self.assertEqual(len(links), 1)
        self.assertTrue(links[0].is_symlink())

    @unittest.skipUnless(
        MODERN and os.name != "nt" and hasattr(os, "mkfifo"),
        "needs sys.monitoring and POSIX FIFOs",
    )
    def test_refuses_fifo_at_record_path(self):
        self.out.mkdir(parents=True, exist_ok=True)
        self.run_python("""
            import os
            fifo = os.path.join(os.environ["MYFLAMES_IMPACT_OUT"], "test__test_demo.py~%d.txt" % os.getpid())
            os.mkfifo(fifo)
            import myflames.inside as inside
            assert inside.f() == 1
        """, timeout=20)
        fifos = list(self.out.glob("*.txt"))
        self.assertEqual(len(fifos), 1, fifos)
        self.assertTrue(stat.S_ISFIFO(fifos[0].lstat().st_mode))

        # Even with an active reader (so O_NONBLOCK open succeeds), fstat S_ISREG
        # must refuse the FIFO and write nothing to it.
        self.out = Path(self.temporary.name) / "out_fifo_reader"
        self.out.mkdir(parents=True, exist_ok=True)
        self.run_python("""
            import errno, os
            fifo = os.path.join(os.environ["MYFLAMES_IMPACT_OUT"], "test__test_demo.py~%d.txt" % os.getpid())
            os.mkfifo(fifo)
            reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
            try:
                import myflames.inside as inside
                assert inside.f() == 1
                try:
                    data = os.read(reader, 4096)
                except OSError as exc:
                    assert exc.errno == errno.EAGAIN, exc
                    data = b""
                assert data == b"", data
            finally:
                os.close(reader)
        """, timeout=20)
        fifos = list(self.out.glob("*.txt"))
        self.assertEqual(len(fifos), 1, fifos)
        self.assertTrue(stat.S_ISFIFO(fifos[0].lstat().st_mode))

    @unittest.skipUnless(MODERN and os.name != "nt", "needs sys.monitoring and POSIX hard links")
    def test_refuses_hardlink_at_record_path(self):
        self.out.mkdir(parents=True, exist_ok=True)
        target = Path(self.temporary.name) / "target.txt"
        target.write_text("untouched\n", encoding="utf-8")
        self.run_python("""
            import os
            link = os.path.join(os.environ["MYFLAMES_IMPACT_OUT"], "test__test_demo.py~%%d.txt" %% os.getpid())
            os.link(%r, link)
            import myflames.inside as inside
            assert inside.f() == 1
        """ % str(target))
        self.assertEqual(target.read_text(encoding="utf-8"), "untouched\n")
        links = list(self.out.glob("*.txt"))
        self.assertEqual(len(links), 1, links)
        self.assertEqual(links[0].stat().st_nlink, 2)

    @unittest.skipUnless(MODERN, "needs sys.monitoring (Python 3.12+)")
    def test_sanitizes_label_and_keeps_record_inside_output_dir(self):
        before_parent = set(os.listdir(str(self.out.parent)))
        self.run_python("""
            import myflames.inside as inside
            assert inside.f() == 1
        """, label="../escape:dir\\sub")
        files = self.records()
        self.assertEqual(len(files), 1, files)
        record_file = files[0]
        self.assertEqual(record_file.resolve().parent, self.out.resolve())
        self.assertRegex(record_file.name, r"^\.\.__escape_dir_sub~\d+\.txt$")
        self.assertEqual(record_file.read_text(encoding="utf-8").splitlines(), ["myflames/inside.py"])
        after_parent = set(os.listdir(str(self.out.parent)))
        self.assertEqual(after_parent - before_parent, {self.out.name})
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(record_file.stat().st_mode), 0o600)


class MapTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="impact-map-")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)

    def write(self, name, text):
        (self.directory / name).write_text(text, encoding="utf-8")

    def test_build_merges_labels_and_skips_bad_files(self):
        self.write("test__test_a.py~100.txt", "myflames/a.py\nmyflames/b.py\n")
        self.write("test__test_a.py~101.txt", "myflames/b.py\nmyflames/c.py\n")
        self.write("locks.mjs~200.txt", "myflames/locks.py\n")
        self.write("test__test_empty.py~300.txt", "")
        self.write("notalabel~400.txt", "myflames/x.py\n")
        (self.directory / "test__test_bad.py~500.txt").write_bytes(b"\xff\xfe\x00bad\n")
        output = self.directory / "map.json"
        process = subprocess.run(
            [sys.executable, str(MAP), "build", str(self.directory), "-o", str(output),
             "--commit", "abc123"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(process.returncode, 0, process.stderr.decode())
        data = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["commit"], "abc123")
        self.assertRegex(data["generated"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(data["python"], {"test/test_a.py": ["myflames/a.py", "myflames/b.py", "myflames/c.py"]})
        self.assertEqual(data["suites"], {"locks.mjs": ["myflames/locks.py"]})
        warnings = process.stderr.decode()
        self.assertIn("test__test_empty.py~300.txt", warnings)
        self.assertIn("test__test_bad.py~500.txt", warnings)
        self.assertIn("notalabel", warnings)

    def test_commit_defaults_to_null_and_missing_directory_is_a_usage_error(self):
        self.write("test__test_a.py~1.txt", "myflames/a.py\n")
        self.assertIsNone(impact_map.build(str(self.directory))["commit"])
        process = subprocess.run(
            [sys.executable, str(MAP), "build", str(self.directory / "nope"), "-o", str(self.directory / "o.json")],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(process.returncode, 2)


if __name__ == "__main__":
    unittest.main()
