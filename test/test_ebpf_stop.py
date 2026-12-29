"""Tests for eBPF early stop (catalog stop probes, new maxima/cap, and galera_host trace_stop)."""

import os
import re
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from myflames import ebpf_catalog, galera_host, sftp

_POPEN = subprocess.Popen
_KILLPG = getattr(os, "killpg", None)

VERSIONS = ("0.14.0", "0.17.0", "0.19.1", "0.20.2", "0.24.0", "0.26.0")

EXPECTED_MAXIMA = {
    "cpu_profile": 120,
    "off_cpu": 120,
    "run_queue_latency": 600,
    "block_io_latency": 600,
    "fsync_by_file": 600,
    "slow_fs_ops": 120,
    "tcp_sessions": 600,
    "tcp_retransmits_drops": 600,
    "syscalls": 30,
    "page_faults_oom": 600,
}


def _entry_options(entry):
    opts = {"seconds": 15}
    if "acknowledge_overhead" in entry.needs:
        opts["acknowledge_overhead"] = True
    if "min_ms" in entry.options:
        opts["min_ms"] = 25
    if "port" in entry.options:
        opts["port"] = 3307
    return opts


def _interval_cleanup_lines(program_text, seconds):
    marker = "interval:s:%d {" % seconds
    lines = program_text.splitlines()
    start = lines.index(marker)
    end = lines.index("}", start)
    block = lines[start + 1 : end]
    assert block and block[-1] == "  exit();", block
    return block[:-1]


def _expected_stop_probe(version, stop_number, cleanup_lines):
    ver = ebpf_catalog.parse_version(version)
    arg_prefix = "args->" if ver[:2] < (0, 20) else "args."
    probe_lines = [
        "tracepoint:syscalls:sys_enter_kill /kptr(%spid) == %d && kptr(%ssig) == 0/ {"
        % (arg_prefix, stop_number, arg_prefix)
    ]
    probe_lines.extend(cleanup_lines)
    probe_lines.append("  exit();")
    probe_lines.append("}")
    return "\n".join(probe_lines)


def _expected_margin(entry_id, seconds, version):
    ver = ebpf_catalog.parse_version(version)
    if entry_id == "off_cpu":
        if ver[:2] < (0, 17):
            return 160
        if ver[:2] < (0, 20):
            return max(150, 20 + (seconds * 9 + 4) // 5)
        if ver[:2] < (0, 26):
            return 50
        return 55
    if entry_id == "cpu_profile":
        if ver[:2] < (0, 17):
            return 140
        if ver[:2] < (0, 20):
            return max(95, 15 + (seconds * 7 + 4) // 5)
        if ver[:2] < (0, 26):
            return 45
        return 35
    if entry_id == "tcp_retransmits_drops":
        return 20
    return 15


class TestEbpfCatalogEarlyStop(unittest.TestCase):
    """Verify stop_number rendering, validation, supports_early_stop, maxima, and 660 s cap."""

    def test_stop_bounds_sit_above_linux_pids(self):
        self.assertEqual(ebpf_catalog.STOP_MIN, 1 << 30)
        self.assertEqual(ebpf_catalog.STOP_MAX, (1 << 31) - 1)
        self.assertGreater(ebpf_catalog.STOP_MIN, ebpf_catalog._MAX_LINUX_PID)

    def test_program_with_and_without_stop_number_for_all_entries_and_versions(self):
        pid = 4242
        for entry in ebpf_catalog.CATALOG:
            opts = _entry_options(entry)
            for ver in VERSIONS:
                with self.subTest(entry=entry.id, version=ver):
                    base_default = ebpf_catalog.program(entry.id, opts, ver, pid)
                    base_none = ebpf_catalog.program(entry.id, opts, ver, pid, stop_number=None)
                    self.assertEqual(base_none, base_default)
                    self.assertNotIn("sys_enter_kill", base_none)

                    cleanup_lines = _interval_cleanup_lines(base_none, opts["seconds"])
                    for num in (ebpf_catalog.STOP_MIN, 1987654321, ebpf_catalog.STOP_MAX):
                        with_stop = ebpf_catalog.program(entry.id, opts, ver, pid, stop_number=num)
                        self.assertTrue(with_stop.startswith(base_none + "\n"))
                        suffix = with_stop[len(base_none) + 1 :]
                        self.assertEqual(
                            suffix,
                            _expected_stop_probe(ver, num, cleanup_lines),
                        )
                        self.assertNotIn("%%", with_stop)
                        self.assertIsNone(re.search(r"^\s*(BEGIN|END)\b", with_stop, re.MULTILINE))

    def test_program_refuses_invalid_stop_numbers(self):
        bad_numbers = (
            True,
            False,
            "1987654321",
            "",
            1987654321.0,
            float(ebpf_catalog.STOP_MIN),
            0,
            -1,
            ebpf_catalog.STOP_MIN - 1,
            ebpf_catalog.STOP_MAX + 1,
            1,
            4242,
            ebpf_catalog._MAX_LINUX_PID,
        )
        for bad in bad_numbers:
            with self.subTest(stop_number=repr(bad)):
                with self.assertRaises(ValueError):
                    ebpf_catalog.program("cpu_profile", {"seconds": 10}, "0.20.2", 4242, stop_number=bad)

    def test_supports_early_stop_rules(self):
        for ver in ("0.14.0", "0.17.0", "0.19.1", "0.20.2", "0.24.0", "0.24.9"):
            for btf in (True, False, None):
                with self.subTest(version=ver, btf=btf):
                    self.assertIs(ebpf_catalog.supports_early_stop(ver, btf), True)

        for ver in ("0.25.0", "0.25.1", "0.26.0", "1.0.0"):
            self.assertIs(ebpf_catalog.supports_early_stop(ver, True), True)
            for btf in (False, None, 1, "true"):
                with self.subTest(version=ver, btf=btf):
                    self.assertIs(ebpf_catalog.supports_early_stop(ver, btf), False)

        for bad_ver in (None, "", "invalid"):
            with self.subTest(version=repr(bad_ver)):
                with self.assertRaises(ValueError):
                    ebpf_catalog.supports_early_stop(bad_ver, True)

    def test_new_catalog_maxima_and_kill_budget_with_660_cap(self):
        actual_maxima = {entry.id: entry.options["seconds"][1] for entry in ebpf_catalog.CATALOG}
        self.assertEqual(actual_maxima, EXPECTED_MAXIMA)

        entries_meta = {
            item["id"]: item
            for item in ebpf_catalog.entries("0.20.2", {"btf": True, "sudo": {"status": "allowed"}})
        }
        for entry_id, expected_max in EXPECTED_MAXIMA.items():
            self.assertEqual(entries_meta[entry_id]["options"]["seconds"]["max"], expected_max)

        # Boundary checks: 600 accepted and 601 refused on expanded entries.
        for entry_id in (
            "run_queue_latency",
            "block_io_latency",
            "fsync_by_file",
            "tcp_sessions",
            "tcp_retransmits_drops",
            "page_faults_oom",
        ):
            prog = ebpf_catalog.program(entry_id, {"seconds": 600}, "0.20.2", 4242, stop_number=1987654321)
            self.assertIn("interval:s:600 {", prog)
            with self.assertRaises(ValueError):
                ebpf_catalog.program(entry_id, {"seconds": 601}, "0.20.2", 4242)

        for entry in ebpf_catalog.CATALOG:
            max_sec = entry.options["seconds"][1]
            for ver in VERSIONS:
                with self.subTest(entry=entry.id, version=ver, max_sec=max_sec):
                    budget = ebpf_catalog.kill_budget(entry.id, {"seconds": max_sec}, ver)
                    margin = _expected_margin(entry.id, max_sec, ver)
                    self.assertGreaterEqual(budget, max_sec + margin)
                    self.assertLessEqual(budget, 660)

        doc = (ebpf_catalog.kill_budget.__doc__ or "").lower()
        self.assertIn("660 s", doc)
        self.assertNotIn("capped at 600 s", doc)


class TestGaleraHostTraceStop(unittest.TestCase):
    """Verify STOP_ARGV, _command trace_stop allowlist, and run(..., trace_stop=True) guards."""

    ALIAS = "[galera.test]:2222"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="myflames-stop-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = os.path.realpath(self.temp.name)
        self.processes = []
        self.spawns = []
        self.addCleanup(self.reap_processes)
        patches = (
            mock.patch.dict(
                os.environ,
                HOME=self.root,
                USERPROFILE=self.root,
                MYFLAMES_SSH_HOME=self.root,
                MYFLAMES_SECRET_BACKEND="vault",
            ),
            mock.patch.object(tempfile, "tempdir", self.root),
            mock.patch.object(sftp, "find_ssh", return_value="/test/ssh"),
            mock.patch.object(sftp, "known_hosts_config", return_value=([], [])),
            mock.patch.object(
                sftp,
                "_session_option_keys",
                return_value=frozenset(("forkafterauthentication", "sessiontype", "stdinnull")),
            ),
            mock.patch.object(sftp, "_knows_transport_option", return_value=False),
            mock.patch.object(sftp, "_knows_use_keychain", return_value=True),
        )
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.record = dict(
            id="a" * 32,
            name="Galera host",
            host="galera.test",
            user="operator",
            port=2222,
            auth="agent",
            key_path="",
            _known_hosts=os.path.join(self.root, "trusted hosts"),
        )

    def reap_processes(self):
        for process in self.processes:
            if _KILLPG is not None:
                try:
                    _KILLPG(process.pid, signal.SIGKILL)
                except OSError:
                    pass
            if process.poll() is None:
                process.kill()
            process.wait(timeout=3)
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    stream.close()

    def test_stop_argv_builder_and_validation(self):
        for num in (ebpf_catalog.STOP_MIN, 1987654321, ebpf_catalog.STOP_MAX):
            argv = galera_host.STOP_ARGV(num)
            self.assertIsInstance(argv, tuple)
            self.assertEqual(argv, ("kill", "-0", str(num)))

        bad_numbers = (
            True,
            False,
            "1987654321",
            1987654321.0,
            0,
            -1,
            ebpf_catalog.STOP_MIN - 1,
            ebpf_catalog.STOP_MAX + 1,
            1,
            4242,
            4194304,
        )
        for bad in bad_numbers:
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(ValueError):
                    galera_host.STOP_ARGV(bad)

    def test_command_accepts_only_exact_stop_shape_and_refuses_other_modes(self):
        for num in (ebpf_catalog.STOP_MIN, 1987654321, ebpf_catalog.STOP_MAX):
            argv = galera_host.STOP_ARGV(num)
            self.assertEqual(galera_host._command(argv, trace_stop=True), "kill -0 %d" % num)
            self.assertEqual(galera_host._command(list(argv), trace_stop=True), "kill -0 %d" % num)
            for other_flags in (
                {},
                {"read_only": True},
                {"remote_action": True},
                {"trace": True},
            ):
                with self.subTest(num=num, other_flags=other_flags):
                    with self.assertRaises(ValueError):
                        galera_host._command(argv, **other_flags)

        bad_argvs = [
            # Extra or missing arguments
            ("kill", "-0"),
            ("kill",),
            ("kill", "-0", "1987654321", "extra"),
            ("kill", "-0", "1987654321", "1987654322"),
            # Other signals or flags
            ("kill", "-9", "1987654321"),
            ("kill", "-15", "1987654321"),
            ("kill", "-TERM", "1987654321"),
            ("kill", "-KILL", "1987654321"),
            ("kill", "-INT", "1987654321"),
            ("kill", "-s", "0", "1987654321"),
            ("kill", "0", "1987654321"),
            ("kill", "-00", "1987654321"),
            ("kill", "--", "1987654321"),
            # Out of range or malformed number tokens
            ("kill", "-0", "0"),
            ("kill", "-0", "1"),
            ("kill", "-0", "4242"),
            ("kill", "-0", "4194304"),
            ("kill", "-0", str(ebpf_catalog.STOP_MIN - 1)),
            ("kill", "-0", str(ebpf_catalog.STOP_MAX + 1)),
            ("kill", "-0", "01073741824"),
            ("kill", "-0", "01987654321"),
            ("kill", "-0", "+1073741824"),
            ("kill", "-0", "-1073741824"),
            ("kill", "-0", " 1073741824"),
            ("kill", "-0", "1073741824 "),
            ("kill", "-0", "1073_741_824"),
            ("kill", "-0", "1073741824.0"),
            ("kill", "-0", "\u0661\u0660\u0667\u0663\u0667\u0664\u0661\u0668\u0662\u0664"),
            ("kill", "-0", 1987654321),
            # Sudo prefix, path prefix, or non-kill commands
            ("sudo", "-n", "--", "kill", "-0", "1987654321"),
            ("sudo", "kill", "-0", "1987654321"),
            ("/bin/kill", "-0", "1987654321"),
            ("/usr/bin/kill", "-0", "1987654321"),
            ("pkill", "-0", "1987654321"),
            ("/usr/bin/bpftrace", "-f", "json", "-"),
            ("systemctl", "stop", "mysqld.service"),
        ]
        for bad in bad_argvs:
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(ValueError):
                    galera_host._command(bad, trace_stop=True)

    def test_run_refuses_stdin_combined_modes_and_preserves_guards(self):
        argv = galera_host.STOP_ARGV(1987654321)
        with mock.patch.object(subprocess, "Popen") as spawn, mock.patch.object(sftp, "ssh_options") as options:
            for bad_flag in (1, None, "true"):
                with self.subTest(trace_stop=repr(bad_flag)):
                    with self.assertRaises(ValueError):
                        galera_host.run(
                            argv, self.record, None, 1, host_key_alias=self.ALIAS, trace_stop=bad_flag
                        )

            for combined in (
                {"trace_stop": True, "read_only": True},
                {"trace_stop": True, "remote_action": True},
                {"trace_stop": True, "trace": True},
                {"trace_stop": True, "read_only": True, "trace": True},
            ):
                with self.subTest(combined=combined):
                    with self.assertRaises(ValueError):
                        galera_host.run(argv, self.record, None, 1, host_key_alias=self.ALIAS, **combined)

            for stdin_val in (b"", b"exit();", "exit();", 1):
                with self.subTest(stdin_bytes=repr(stdin_val)):
                    with self.assertRaises(ValueError):
                        galera_host.run(
                            argv,
                            self.record,
                            None,
                            1,
                            host_key_alias=self.ALIAS,
                            trace_stop=True,
                            stdin_bytes=stdin_val,
                        )

            with self.assertRaises(ValueError):
                galera_host.run(
                    argv, self.record, None, 1, host_key_alias=self.ALIAS, trace_stop=True, parse_only=True
                )

            for bad_alias in (None, "", 123):
                with self.assertRaises(ValueError):
                    galera_host.run(argv, self.record, None, 1, host_key_alias=bad_alias, trace_stop=True)

            for secret_in_cmd in ("1987654321", "kill", "-0"):
                with self.assertRaises(ValueError):
                    galera_host.run(
                        argv, self.record, secret_in_cmd, 1, host_key_alias=self.ALIAS, trace_stop=True
                    )

            options.assert_not_called()

            def fail_login():
                raise RuntimeError("login guard blocked")

            with self.assertRaises(RuntimeError):
                galera_host.run(
                    argv,
                    self.record,
                    None,
                    1,
                    host_key_alias=self.ALIAS,
                    trace_stop=True,
                    before_login=fail_login,
                )

            spawn.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "local process boundary uses POSIX")
    def test_run_trace_stop_executes_with_devnull_stdin_and_guards(self):
        argv = galera_host.STOP_ARGV(1987654321)
        events = []

        def on_before():
            events.append("before_login")

        def on_spawn():
            events.append("on_spawn")

        def spawn_exit_1(args, **kwargs):
            self.spawns.append((list(args), dict(kwargs)))
            proc = _POPEN(
                [sys.executable, "-u", "-c", 'import sys; sys.stderr.write("kill: (1987654321) - No such process\\n"); sys.exit(1)'],
                **kwargs
            )
            self.processes.append(proc)
            return proc

        with mock.patch.object(subprocess, "Popen", side_effect=spawn_exit_1), mock.patch.object(
            sftp, "ssh_options", wraps=sftp.ssh_options
        ) as opts_spy:
            result = galera_host.run(
                argv,
                self.record,
                None,
                3,
                host_key_alias=self.ALIAS,
                before_login=on_before,
                on_spawn=on_spawn,
                trace_stop=True,
            )

        self.assertEqual(events, ["before_login", "on_spawn"])
        opts_spy.assert_called_once()
        self.assertEqual(opts_spy.call_args[1]["host_key_alias"], self.ALIAS)
        self.assertIs(opts_spy.call_args[1]["pin_known_hosts"], True)
        self.assertEqual(self.spawns[0][0][-1], "kill -0 1987654321")
        self.assertEqual(self.spawns[0][1]["stdin"], subprocess.DEVNULL)
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["outcome"], "error")
        self.assertIn("No such process", result["output"])


if __name__ == "__main__":
    unittest.main()
