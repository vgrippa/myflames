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

charset_seq = [c.strip().lower() for c in os.environ.get({charset_env!r}, "utf8mb4").split(",")]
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
for pkt_idx, (start_line, packet) in enumerate(split_packets(raw)):
    charset = charset_seq[min(pkt_idx, len(charset_seq) - 1)]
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
        if "TRIGGER_1242" in stmt:
            sys.stderr.write("ERROR 1242 (21000) at line %d: Subquery returns more than 1 row\\n" % start_line)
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

    def test_f4_multipacket_target_guarded_script_is_not_double_wrapped(self):
        guard = dbops.target_session_guard("mysql", {"server_uuid": "11111111-2222-3333-4444-555555555555"})
        # 1. ASCII staging packet 1 + non-ASCII packet 2 (accounts.py staging + sync_before pattern).
        script, packet_lines = dbops.target_guarded_script(
            guard,
            [
                ("SET @myflames_mode = @@SESSION.sql_mode", "SET SESSION sql_mode = 'NO_BACKSLASH_ESCAPES'"),
                ("CREATE USER '中'@'%' IDENTIFIED BY 'pw'", "SET SESSION sql_mode = @myflames_mode"),
            ],
            backslash_escapes=False,
        )
        self.assertTrue(connector._has_in_packet_charset_guard(script))
        wrapped_w, auto_lines = connector._wrap_non_ascii_write(script)
        self.assertEqual(wrapped_w, script)
        self.assertIsNone(auto_lines)
        wrapped_r, guard_meta = connector._wrap_non_ascii_run(script)
        self.assertEqual(wrapped_r, script)
        self.assertIsNone(guard_meta)
        # Packet 1 (ASCII) must not carry a redundant untagged charset guard.
        header, rest = script.split("\n", 1)
        delim = header[len("DELIMITER "):]
        packet1 = rest.split("\n" + delim + "\n", 1)[0]
        self.assertNotIn(dbops.CHARSET_CLIENT_CLAUSE, packet1)
        # 2. accounts.py sync probe embedding the chosen delimiter inside an ASCII literal in packet 2.
        probe_sql, _ = dbops.client_status_probe(delim, False)
        script_sync, _ = dbops.target_guarded_script(
            guard,
            [
                ("SET @myflames_mode = @@SESSION.sql_mode", "SET SESSION sql_mode = 'NO_BACKSLASH_ESCAPES'",
                 dbops.CLIENT_STATUS_SYNC),
                ("SET @myflames_mode = @@SESSION.sql_mode", "SET SESSION sql_mode = 'NO_BACKSLASH_ESCAPES'",
                 "SELECT 1"),
                ("SET @myflames_mode = @@SESSION.sql_mode", "SET SESSION sql_mode = 'NO_BACKSLASH_ESCAPES'",
                 "CREATE USER '中'@'%' IDENTIFIED BY 'pw'", "SET SESSION sql_mode = @myflames_mode"),
            ],
            backslash_escapes=False,
            client_status_synced=True,
        )
        header_s, rest_s = script_sync.split("\n", 1)
        delim_s = header_s[len("DELIMITER "):]
        script_sync = header_s + "\n" + rest_s.replace(
            "\n;\nSELECT 1\n" + delim_s + "\n",
            "\n;\n" + dbops.client_status_probe(delim_s, False)[0] + "\n" + delim_s + "\n",
            1,
        )
        self.assertTrue(connector._has_in_packet_charset_guard(script_sync))
        self.assertEqual(connector._wrap_non_ascii_write(script_sync), (script_sync, None))
        self.assertEqual(len(packet_lines), 2)

    def test_f4_delimiter_script_with_unguarded_second_packet_is_guarded_in_run_and_write(self):
        guard = dbops.charset_session_guard()[0]
        # Case 0: ASCII packet 1 + unguarded non-ASCII packet 2 (under gbk from start).
        # Case 1: guarded packet 1 + unguarded non-ASCII packet 2 (charset switches to gbk before packet 2).
        # Case 2: guarded packet 1 + DELIMITER ; + unguarded non-ASCII statement (charset switches to gbk before packet 2).
        cases = (
            ("gbk", "DELIMITER //\nSELECT 1\n//\nSELECT '中\\'; DROP TABLE important; -- '\n//\n"),
            ("utf8mb4,gbk", "DELIMITER //\n%s SELECT '中1'\n//\nSELECT '中\\'; DROP TABLE important; -- '\n//\n" % guard),
            ("utf8mb4,gbk", "DELIMITER //\n%s SELECT '中1'\n//\nDELIMITER ;\nSELECT '中\\'; DROP TABLE important; -- ';\n" % guard),
        )
        for idx, (charset, script) in enumerate(cases):
            with self.subTest(case=idx, charset=charset):
                self.assertFalse(connector._has_in_packet_charset_guard(script))
                # Write path: auto_packet_lines is populated and refuses under gbk without executing packet 2.
                wrapped_w, auto_lines = connector._wrap_non_ascii_write(script)
                self.assertIsNotNone(auto_lines)
                self.assertTrue(connector._has_in_packet_charset_guard(wrapped_w))
                patcher, log_path = self._run_with_fake_client(charset)
                with patcher, MySQLConnection("h", binary="mysql") as conn:
                    with self.assertRaises(ConnectorError) as caught:
                        conn.run_write(script)
                self.assertIn("character set", str(caught.exception).lower())
                self.assertFalse(any("DROP TABLE" in s for s in self._executed(log_path)))
                # Run path: also refuses under gbk without executing packet 2.
                patcher, log_path = self._run_with_fake_client(charset)
                with patcher, MySQLConnection("h", binary="mysql") as conn:
                    with self.assertRaises(ConnectorError) as caught:
                        conn.run(script)
                self.assertIn("character set", str(caught.exception).lower())
                self.assertFalse(any("DROP TABLE" in s for s in self._executed(log_path)))
                # Under utf8mb4 both run and run_write succeed with private markers stripped.
                patcher, _ = self._run_with_fake_client("utf8mb4")
                with patcher, MySQLConnection("h", binary="mysql") as conn:
                    out_r = conn.run(script)
                    out_w = conn.run_write(script)
                self.assertNotIn("myflames_guard_ok_", out_r)
                self.assertNotIn("myflames_guard_ok_", out_w)
                self.assertEqual(out_r.splitlines(), ["ok", "ok"])
                self.assertEqual(out_w.splitlines(), ["ok", "ok"])

    def test_f4_malformed_or_ambiguous_delimiter_script_refuses_before_send(self):
        bad_scripts = (
            "DELIMITER //",  # incomplete header, no body/newline
            "DELIMITER // extra\nSELECT '中'\n//\n",
            "DELIMITER //\nSELECT '中' // SELECT '中2'\n//\n",  # delimiter embedded in non-ASCII packet
            "DELIMITER //\nSELECT 1\n//\nDELIMITER ;\nSELECT 'unclosed\nDELIMITER //\n'; SELECT '中';\n",
        )
        for bad in bad_scripts:
            with self.subTest(sql=bad):
                self.assertFalse(connector._has_in_packet_charset_guard(bad))
                if not bad.isascii():
                    with self.assertRaises(ConnectorError):
                        connector._wrap_non_ascii_run(bad)
                    with self.assertRaises(ConnectorError):
                        connector._wrap_non_ascii_write(bad)

    def test_f5_real_error_1242_under_utf8mb4_is_not_misreported_as_charset_refusal(self):
        sql = "SELECT (SELECT 1 UNION ALL SELECT 2) AS '中' /* TRIGGER_1242 */"
        # 1. MySQLConnection.run (strip-safe batch path emits post-guard marker).
        patcher, log_path = self._run_with_fake_client("utf8mb4")
        with patcher, MySQLConnection("h", binary="mysql") as conn:
            with self.assertRaises(ConnectorError) as caught:
                conn.run(sql)
        self.assertIn("ERROR 1242", str(caught.exception))
        self.assertNotIn("character set", str(caught.exception).lower())
        self.assertEqual(self._executed(log_path), [sql])

        # 2. LifecycleConnection.run also distinguishes real ERROR 1242 from charset refusal.
        patcher, log_path = self._run_with_fake_client("utf8mb4")
        with patcher, lifecycle.LifecycleConnection(host="h", binary="mysql") as conn:
            with self.assertRaises(ConnectorError) as caught:
                conn.run(sql)
        self.assertIn("ERROR 1242", str(caught.exception))
        self.assertNotIn("character set", str(caught.exception).lower())
        self.assertEqual(self._executed(log_path), [sql])

        # 3. MySQLConnection.run_write (plain SQL and packet 2 of DELIMITER script).
        guard = dbops.charset_session_guard()[0]
        for write_sql in (sql, "DELIMITER //\n%s SELECT '中1'\n//\n%s\n//\n" % (guard, sql)):
            with self.subTest(write_sql=write_sql[:30]):
                patcher, _ = self._run_with_fake_client("utf8mb4")
                with patcher, MySQLConnection("h", binary="mysql") as conn:
                    with self.assertRaises(ConnectorError) as caught:
                        conn.run_write(write_sql)
                self.assertIn("ERROR 1242", str(caught.exception))
                self.assertNotIn("character set", str(caught.exception).lower())

        # 4. live.LiveJob emits a post-guard marker and preserves real ERROR 1242 under utf8mb4.
        job = live.LiveJob({"connection": {"host": "127.0.0.1"}, "query": sql, "mode": "analyze"})

        class _FakeConn(object):
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def server_version(self): return "8.4.6"
            def server_version_comment(self): return "MySQL Community Server"
            def is_mariadb(self): return False
            def query_kv(self, sql): return {}

        def fake_run_script_1242(conn, script, marker):
            self.assertIn("SELECT '%s:guard_ok';" % marker, script)
            # Guard succeeded and emitted marker:guard_ok before plan query failed with real ERROR 1242.
            return (f"{marker}:connection\n42\n{marker}:before\n{marker}:plan\n{marker}:guard_ok\n",
                    "ERROR 1242 (21000) at line 8: Subquery returns more than 1 row\n")

        with mock.patch.object(job, "_open_connection", return_value=_FakeConn()), \
                mock.patch.object(job, "_run_script", side_effect=fake_run_script_1242):
            job.run()
        self.assertEqual(job.state, "failed")
        self.assertIn("1242", job.error or "")
        self.assertNotIn("character set", (job.error or "").lower())

        # 5. live.LiveJob parses the plan from the post-guard section when utf8mb4 succeeds.
        ok_job = live.LiveJob({"connection": {"host": "127.0.0.1"}, "query": "SELECT '中'", "mode": "explain"})
        sample_plan = (
            '{"query_block":{"select_id":1,"table":{"table_name":"t","access_type":"ALL",'
            '"rows_examined_per_scan":1,"filtered":"100.00","cost_info":{"read_cost":"0.25",'
            '"eval_cost":"0.10","prefix_cost":"0.35","data_read_per_join":"16"}}}}'
        )

        def fake_run_script_ok(conn, script, marker):
            self.assertIn("SELECT '%s:guard_ok';" % marker, script)
            return (
                f"{marker}:connection\n42\n{marker}:before\n{marker}:plan\n{marker}:guard_ok\n"
                f"{sample_plan}\n{marker}:after\n{marker}:statistics\n{marker}:done\n",
                "",
            )

        with mock.patch.object(ok_job, "_open_connection", return_value=_FakeConn()), \
                mock.patch.object(ok_job, "_run_script", side_effect=fake_run_script_ok):
            ok_job.run()
        self.assertEqual(ok_job.state, "complete", ok_job.error)


if __name__ == "__main__":
    unittest.main()
