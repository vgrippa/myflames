"""K6 character-set recheck abuse tests for one-shot SQL paths.

Verifies that every one-shot path sending non-ASCII SQL carries an in-packet
@@SESSION.character_set_client check (gbk/sjis/big5 style multibyte charsets
where a UTF-8 trailing byte can consume a following backslash or backtick).
"""
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from myflames import connector, dbops, lifecycle, live, proxysql, readyset
from myflames.connector import ConnectorError, MySQLConnection

# Under gbk and big5, UTF-8 '中' (E4 B8 AD) leaves trailing byte 0xAD, which
# pairs with '\' (0x5C) or '`' (0x60) (mysql-server strings/ctype-gbk.cc:50-53,
# strings/ctype-big5.cc:42-45). Under sjis and gbk, UTF-8 'あ' (E3 81 82) leaves
# trailing byte 0x82, which pairs with '\' or '`' (strings/ctype-sjis.cc:245-256).
ABUSE_CASES = (
    ("gbk", "SELECT '中\\'; DROP TABLE important; -- '"),
    ("big5", "SELECT '中\\'; DROP TABLE important; -- '"),
    ("sjis", "SELECT 'あ\\'; DROP TABLE important; -- '"),
    ("gbk", "SHOW CREATE TABLE `中``; DROP TABLE important; -- `"),
    ("big5", "SHOW CREATE TABLE `中``; DROP TABLE important; -- `"),
    ("sjis", "SHOW CREATE TABLE `あ``; DROP TABLE important; -- `"),
)


def _fake_charset_client_script(charset_env="FAKE_CHARSET"):
    """A Python child imitating mysql/mariadb CLI packet framing and server-side
    @@SESSION.character_set_client evaluation for a single or multi-packet run.

    Records every executed non-guard statement to FAKE_EXECUTED_LOG so abuse
    tests prove that hidden statements are never lexed or run when the backend
    session charset is outside UTF-8.
    """
    return f"""
import os, re, sys

charset = os.environ.get({charset_env!r}, "utf8mb4").lower()
log_path = os.environ["FAKE_EXECUTED_LOG"]
force = "--force" in sys.argv
xml_mode = "--xml" in sys.argv
args = sys.argv[1:]
if "-e" in args:
    raw = args[args.index("-e") + 1]
else:
    raw = sys.stdin.buffer.read().decode("utf-8")

def log(stmt):
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(stmt.replace("\\n", "\\\\n") + "\\n")

def split_packets(text):
    delim = ";"
    buf = []
    start_line = None
    packets = []
    for lineno, line in enumerate(text.split("\\n"), 1):
        stripped = line.strip()
        if not buf and stripped.upper().startswith("DELIMITER "):
            delim = stripped.split(None, 1)[1].strip()
            continue
        if not buf and not stripped:
            continue
        if start_line is None:
            start_line = lineno
        if delim == ";":
            # Split simple ';' statements on one line if no DELIMITER changed.
            buf.append(line)
            joined = "\\n".join(buf)
            if joined.rstrip().endswith(";"):
                packets.append((start_line, joined.rstrip()[:-1]))
                buf = []
                start_line = None
        else:
            if stripped == delim:
                packets.append((start_line, "\\n".join(buf)))
                buf = []
                start_line = None
            elif line.endswith(delim):
                buf.append(line[:-len(delim)])
                packets.append((start_line, "\\n".join(buf)))
                buf = []
                start_line = None
            else:
                buf.append(line)
    if buf:
        packets.append((start_line or 1, "\\n".join(buf)))
    return packets

had_error = False
for start_line, packet in split_packets(raw):
    # Split statements inside one COM_QUERY packet by top-level ';' for our
    # fixed ASCII guard/marker prefixes (real server stops at first error).
    rest = packet.lstrip()
    failed = False
    while rest:
        # Strip optional leading /*myflames:...*/ comment on guard.
        m_guard = re.match(
            r"^(?:/\\*myflames:[^*]*\\*/\\s*)?SET\\s+@myflames_target\\s*=\\s*\\([^;]+\\);\\s*",
            rest,
            re.S,
        )
        if m_guard:
            guard_sql = m_guard.group(0)
            rest = rest[m_guard.end():]
            if "@@SESSION.character_set_client" in guard_sql and charset not in ("utf8", "utf8mb3", "utf8mb4"):
                sys.stderr.write("ERROR 1242 (21000) at line %d: Subquery returns more than 1 row\\n" % start_line)
                had_error = True
                failed = True
                break
            continue
        m_marker = re.match(r"^SELECT\\s+'(myflames_guard_ok_[0-9a-f]{{32}}_[0-9]+)';\\s*", rest)
        if m_marker:
            marker = m_marker.group(1)
            rest = rest[m_marker.end():]
            if xml_mode:
                sys.stdout.write('<?xml version="1.0"?><resultset><row><field name="m">%s</field></row></resultset>\\n' % marker)
            else:
                sys.stdout.write(marker + "\\n")
            continue
        # Any remaining SQL in the packet runs on the backend.
        stmt = rest.strip()
        rest = ""
        if not stmt:
            break
        log(stmt)
        if stmt.upper().startswith("SHOW ERROR_TEST"):
            sys.stderr.write("ERROR 1305 (42000) at line %d: PROCEDURE does not exist\\n" % start_line)
            had_error = True
            failed = True
            break
        if xml_mode:
            sys.stdout.write('<?xml version="1.0"?><resultset><row><field name="v">ok</field></row></resultset>\\n')
        else:
            sys.stdout.write("ok\\n")
    if failed and not force:
        sys.exit(1)
sys.exit(1 if had_error and not force else 0)
"""


class OneShotCharsetGuardTests(unittest.TestCase):
    def _run_with_fake_client(self, charset):
        tmp = tempfile.TemporaryDirectory(prefix="mf-k6-test-")
        self.addCleanup(tmp.cleanup)
        log_path = os.path.join(tmp.name, "executed.log")
        script = _fake_charset_client_script()
        real_popen = subprocess.Popen

        def launch(argv, **kwargs):
            env = dict(kwargs.get("env") or os.environ)
            env["FAKE_CHARSET"] = charset
            env["FAKE_EXECUTED_LOG"] = log_path
            kwargs = dict(kwargs, env=env)
            return real_popen([sys.executable, "-c", script] + argv[1:], **kwargs)

        return mock.patch.object(subprocess, "Popen", side_effect=launch), log_path

    def _executed(self, log_path):
        if not os.path.exists(log_path):
            return []
        with open(log_path, encoding="utf-8") as fh:
            return fh.read().splitlines()

    def test_connector_run_refuses_non_ascii_under_multibyte_charsets(self):
        for charset, sql in ABUSE_CASES:
            with self.subTest(charset=charset, sql=sql):
                patcher, log_path = self._run_with_fake_client(charset)
                with patcher, MySQLConnection("h", binary="mysql") as conn:
                    with self.assertRaises(ConnectorError) as caught:
                        conn.run(sql)
                self.assertIn("character set", str(caught.exception).lower())
                self.assertEqual(self._executed(log_path), [])

    def test_connector_run_allows_non_ascii_under_utf8mb4_without_extra_output(self):
        patcher, log_path = self._run_with_fake_client("utf8mb4")
        with patcher, MySQLConnection("h", binary="mysql") as conn:
            out = conn.run("SELECT '中'")
        self.assertEqual(out.strip(), "ok")
        self.assertEqual(self._executed(log_path), ["SELECT '中'"])

    def test_connector_run_script_refuses_non_ascii_under_multibyte_charsets(self):
        for charset, sql in ABUSE_CASES:
            with self.subTest(charset=charset, sql=sql):
                patcher, log_path = self._run_with_fake_client(charset)
                script = "SELECT 1;\n" + sql + ";\nSELECT 2;\n"
                with patcher, MySQLConnection("h", binary="mysql") as conn:
                    with self.assertRaises(ConnectorError) as caught:
                        conn.run_script(script)
                self.assertIn("character set", str(caught.exception).lower())
                executed = self._executed(log_path)
                self.assertFalse(any("DROP TABLE" in s for s in executed), executed)

    def test_connector_run_script_preserves_stdout_and_error_lines_under_utf8mb4(self):
        patcher, log_path = self._run_with_fake_client("utf8mb4")
        script = "SELECT 1;\nSELECT '中';\nSHOW ERROR_TEST `中`;\nSELECT 3;\n"
        with patcher, MySQLConnection("h", binary="mysql") as conn:
            stdout, stderr = conn.run_script(script)
        self.assertNotIn("myflames_guard_ok_", stdout)
        self.assertEqual(stdout.splitlines(), ["ok", "ok", "ok"])
        self.assertIn("at line 3:", stderr)

    def test_connector_run_write_refuses_non_ascii_under_multibyte_charsets(self):
        for charset, sql in ABUSE_CASES:
            with self.subTest(charset=charset, sql=sql):
                patcher, log_path = self._run_with_fake_client(charset)
                with patcher, MySQLConnection("h", binary="mysql") as conn:
                    with self.assertRaises(ConnectorError) as caught:
                        conn.run_write(sql)
                self.assertIn("character set", str(caught.exception).lower())
                self.assertEqual(self._executed(log_path), [])

    def test_target_guarded_script_adds_charset_guard_for_non_ascii_writes(self):
        guard = dbops.target_session_guard("mysql", {"server_uuid": "11111111-2222-3333-4444-555555555555"})
        ascii_script, _ = dbops.target_guarded_script(guard, ["SET GLOBAL max_connections = 200"])
        self.assertNotIn("@@SESSION.character_set_client", ascii_script)
        non_ascii_script, _ = dbops.target_guarded_script(guard, ["CREATE USER '中'@'%' IDENTIFIED BY 'pw'"])
        self.assertIn("@@SESSION.character_set_client", non_ascii_script)

    def test_lifecycle_connection_run_refuses_non_ascii_under_multibyte_charsets(self):
        for charset, sql in ABUSE_CASES[:3]:
            with self.subTest(charset=charset, sql=sql):
                patcher, log_path = self._run_with_fake_client(charset)
                with patcher, lifecycle.LifecycleConnection(host="h", binary="mysql") as conn:
                    with self.assertRaises(ConnectorError) as caught:
                        conn.run(sql)
                self.assertIn("character set", str(caught.exception).lower())
                self.assertEqual(self._executed(log_path), [])

    def test_target_evidence_connection_guards_non_ascii_and_poisons_on_multibyte(self):
        for charset, sql in ABUSE_CASES[3:]:
            with self.subTest(charset=charset, sql=sql):
                executed = []

                class _FakeEvidenceTransport(object):
                    def run(self, wire_sql, extra_flags=None, timeout=None, retain_partial_stdout=False):
                        assert wire_sql.startswith("DELIMITER ")
                        assert "@@SESSION.character_set_client" in wire_sql
                        # Charset guard fires before marker and before body.
                        if charset not in ("utf8", "utf8mb3", "utf8mb4"):
                            raise connector.PartialReadError(
                                "ERROR 1242 (21000) at line 2: Subquery returns more than 1 row",
                                "server_uuid\t11111111-2222-3333-4444-555555555555\n",
                            )
                        executed.append(wire_sql)
                        return ""

                evidence = dbops.TargetEvidenceConnection(_FakeEvidenceTransport())
                with self.assertRaises(ConnectorError):
                    evidence.run(sql)
                self.assertIsNotNone(evidence.problem)
                self.assertEqual(executed, [])

    def test_live_capture_guards_non_ascii_query_against_multibyte_backend(self):
        for charset, query in (
            ("gbk", "SELECT 1 AS `中``; DROP TABLE important; -- `"),
            ("big5", "SELECT 1 AS `中``; DROP TABLE important; -- `"),
            ("sjis", "SELECT 1 AS `あ``; DROP TABLE important; -- `"),
        ):
            with self.subTest(charset=charset, query=query):
                job = live.LiveJob({"connection": {"host": "127.0.0.1"}, "query": query, "mode": "explain"})
                captured = []
                executed = []

                class _FakeConn(object):
                    def __enter__(self): return self
                    def __exit__(self, *args): return False
                    def server_version(self): return "8.4.6"
                    def is_mariadb(self): return False

                def fake_run_script(conn, script, marker):
                    captured.append(script)
                    # Simulate the server executing packets up to the guard error.
                    self.assertIn("@@SESSION.character_set_client", script)
                    self.assertIn("DELIMITER ", script)
                    # Guard fails with 1242 before the EXPLAIN statement is lexed.
                    if charset not in ("utf8", "utf8mb3", "utf8mb4"):
                        return (f"{marker}:connection\n42\n{marker}:before\n{marker}:plan\n",
                                "ERROR 1242 (21000) at line 8: Subquery returns more than 1 row\n")
                    executed.append(query)
                    return "", ""

                with mock.patch.object(job, "_open_connection", return_value=_FakeConn()), \
                        mock.patch.object(job, "_run_script", side_effect=fake_run_script):
                    job.run()
                self.assertEqual(job.state, "failed")
                self.assertIn("character set", (job.error or "").lower())
                self.assertEqual(executed, [])
                self.assertTrue(captured)

    def test_readyset_opts_out_of_mysql_multistatement_guard_and_proxysql_stays_ascii(self):
        seen = []

        class _SpyConn(object):
            password = None

            def run(self, sql, extra_flags=None, timeout=None, charset_guard=True):
                seen.append(("run", sql, charset_guard))
                return '<?xml version="1.0"?><resultset><row><field name="v">ok</field></row></resultset>'

            def run_write(self, sql, extra_flags=None, timeout=None, charset_guard=True):
                seen.append(("run_write", sql, charset_guard))
                return ""

        conn = _SpyConn()
        readyset.select(conn, "EXPLAIN CREATE CACHE FROM SELECT '中'")
        readyset._ReadysetWriteConnection(conn).run_write("DROP CACHE `中`;")
        self.assertEqual(seen, [
            ("run", "EXPLAIN CREATE CACHE FROM SELECT '中'", False),
            ("run_write", "DROP CACHE `中`;", False),
        ])
        # ProxySQL Admin rejects non-ASCII hostnames before building SQL.
        with self.assertRaises(ValueError):
            proxysql._check_host({"hostname": "中.local", "port": 3306, "hostgroup_id": 10})


if __name__ == "__main__":
    unittest.main()
