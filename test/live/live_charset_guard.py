"""Live suite: K6 character-set guard and F2 guarded CLONE INSTANCE checks.

Exercises the real myflames SQL execution paths against running GA matrix
servers (scripts/ga-matrix.sh) and ProxySQL (scripts/cluster-matrix.sh):

1. K6 live on every running GA MySQL, Percona Server, VillageSQL and MariaDB
   server:
   - Discovers installed real SQL clients (mysql and mariadb where both exist).
   - Queries information_schema.CHARACTER_SETS for each server's supported
     multibyte charsets among gbk, big5, sjis, cp932 and gb18030.
   - Drives connector.MySQLConnection.run_write, connector.MySQLConnection.run_script
     and the Query editor (/api/editor/run) with non-ASCII SQL carrying a
     multibyte tail-byte escape canary (INSERT into a throwaway canary table):
     - Under each forced multibyte client charset (extra_flags overriding
       CLIENT_CHARSET_FLAGS, and mid-script SET NAMES <cs>), asserts the run
       is refused and the canary table remains empty.
     - Under utf8mb4, asserts the statement runs as a single literal/script
       without executing the canary and leaves the canary table empty.
2. K6 live through ProxySQL (127.0.0.1:36033):
   - Query editor refuses non-ASCII SQL before sending (ROUTED_CHARSET_PROBLEM)
     while ASCII reads continue to succeed.
   - connector.run_write and connector.run_script with forced multibyte
     charsets keep the canary table empty and refuse execution.
3. F2 live on MySQL 8.0 and 8.4 with the clone plugin:
   - Exercises lifecycle._invoke_charset_guarded_sql with CLONE INSTANCE behind
     dbops.charset_session_guard() in one DELIMITER-framed packet:
     - Under utf8mb4, verifies MySQL accepts and executes CLONE INSTANCE as a
       subsequent statement of one COM_QUERY packet (sql/sql_parse.cc:2167-2243,
       4753-4769).
     - Under gbk, verifies the charset guard aborts the packet before
       CLONE INSTANCE is parsed or executed.

Run: scripts/live-tests.sh charset   (or MYFLAMES_LIVE_LABS=1 with labs up)
"""
import os
import shutil
import sys
import unittest
import uuid
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _lab import (Lab, LabError, check_lab, conn_for, credentials_path,  # noqa: E402
                  ga_passwords, ga_servers, lab_password, make_ga_home,
                  make_home, redact, require_live)

from myflames import client_tools, connector, dbops, editor_session, lifecycle  # noqa: E402
from myflames.connector import ConnectorError, MySQLConnection  # noqa: E402

# Multibyte client charsets whose 2-byte sequences can pair the trailing byte
# of a 3-byte UTF-8 character with a following '\' (0x5C) or '`' (0x60):
# - gbk, big5, gb18030: '中' (E4 B8 AD) -> 0xAD + 0x5C / 0x60
# - sjis, cp932: 'あ' (E3 81 82) -> 0x82 + 0x5C / 0x60
MULTIBYTE_CHARSETS = (
    ("gbk", "\u4e2d"),
    ("big5", "\u4e2d"),
    ("sjis", "\u3042"),
    ("cp932", "\u3042"),
    ("gb18030", "\u4e2d"),
)

_REFUSAL_STATUSES = ("invalid", "refused", "declined")


def setUpModule():
    require_live()


def _unique(prefix):
    return "%s%s" % (prefix, uuid.uuid4().hex[:10])


def _scope_allows(section):
    """Optional MYFLAMES_LIVE_CHARSET_SCOPE filter ('ga', 'proxysql', 'all')."""
    scope = (os.environ.get("MYFLAMES_LIVE_CHARSET_SCOPE") or "all").strip().lower()
    if not scope or scope == "all":
        return True
    allowed = [part.strip() for part in scope.replace(",", " ").split() if part.strip()]
    return section in allowed


def _discover_clients():
    """Return a list of (label, path) for installed mysql and mariadb clients."""
    found = []
    seen = set()
    env_override = (os.environ.get("MYFLAMES_LIVE_CLIENTS") or "").strip()
    if env_override:
        for raw in env_override.split(os.pathsep):
            path = raw.strip()
            if path and os.path.isfile(path) and os.access(path, os.X_OK):
                real = os.path.realpath(path)
                if real not in seen:
                    seen.add(real)
                    found.append((os.path.basename(path), path))
        if found:
            return found
    discovered = client_tools.discover(names=("mysql", "mariadb"))
    for engine in ("mysql", "mariadb"):
        for inst in discovered.get("installations") or ():
            if inst.get("engine") != engine:
                continue
            prog = (inst.get("programs") or {}).get(engine) or (inst.get("programs") or {}).get("mysql")
            if not prog:
                continue
            path = prog.get("path")
            if not path or not os.path.isfile(path):
                continue
            real = os.path.realpath(path)
            if real not in seen:
                seen.add(real)
                label = "%s(%s)" % (engine, prog.get("version") or os.path.basename(path))
                found.append((label, path))
                break
    for name in ("mysql", "mariadb"):
        path = shutil.which(name)
        if path:
            real = os.path.realpath(path)
            if real not in seen:
                seen.add(real)
                found.append((name, path))
    return found


def _supported_charsets(conn):
    """Return the subset of MULTIBYTE_CHARSETS installed on the server."""
    rows = conn.query_rows(
        "SELECT LOWER(CHARACTER_SET_NAME) FROM information_schema.CHARACTER_SETS "
        "WHERE LOWER(CHARACTER_SET_NAME) IN ('gbk', 'big5', 'sjis', 'cp932', 'gb18030')"
    )
    present = set(row[0].strip().lower() for row in rows if row and row[0])
    return [(cs, ch) for cs, ch in MULTIBYTE_CHARSETS if cs in present]


def _canary_sql(lead_char, canary_table, code=1):
    """String-literal backslash-swallow canary: valid single SELECT under UTF-8,
    but inserts into canary_table if lexed under a multibyte client charset."""
    return "SELECT '%s\\'; INSERT INTO %s (code) VALUES (%d); -- '" % (lead_char, canary_table, code)


def _canary_ident_sql(lead_char, canary_table, code=2):
    """Backtick-identifier swallow canary: valid single SELECT under UTF-8,
    but inserts into canary_table if lexed under a multibyte client charset."""
    return "SELECT 1 AS `%s``; INSERT INTO %s (code) VALUES (%d); -- `" % (lead_char, canary_table, code)


def _canary_count(admin_conn, canary_table):
    rows = admin_conn.query_rows("SELECT COUNT(*) FROM %s" % canary_table)
    return int(rows[0][0]) if rows and rows[0] else -1


def _ga_connection(entry, binary=None):
    pw = ga_passwords()["MF_ADMIN_PASSWORD"]
    return MySQLConnection(
        host=entry.get("host") or "127.0.0.1",
        port=int(entry["port"]),
        user="mf_admin",
        password=pw,
        ssl_mode="PREFERRED",
        binary=binary,
    )


class _GACharsetGuardBase(object):
    """K6 live charset-guard checks against one running GA matrix server."""

    SERVER = None

    @classmethod
    def setUpClass(cls):
        require_live()
        if not _scope_allows("ga"):
            raise unittest.SkipTest("GA charset checks disabled by MYFLAMES_LIVE_CHARSET_SCOPE")
        try:
            servers = ga_servers()
        except LabError as exc:
            raise unittest.SkipTest("the GA matrix is not available here: %s" % redact(exc))
        entry = servers.get(cls.SERVER)
        if not entry or not entry.get("up"):
            raise unittest.SkipTest("GA server %s is not running (scripts/ga-matrix.sh up %s)"
                                    % (cls.SERVER, cls.SERVER))
        cls.clients = _discover_clients()
        if not cls.clients:
            raise unittest.SkipTest("no mysql or mariadb client binary installed on host")
        cls.home = make_ga_home("charset-ga")
        cls.ga_server = entry
        cls.lab = Lab()
        cls.profile = cls.lab.profile("ga-" + cls.SERVER)
        cls.conn_payload = conn_for(cls.profile)
        cls.admin_conn = _ga_connection(entry, binary=cls.clients[0][1])
        cls.supported = _supported_charsets(cls.admin_conn)
        cls.schema = _unique("mf_k6_")
        cls.canary_table = "%s.canary" % cls.schema
        cls.admin_conn.run_write(
            "CREATE DATABASE %s;\n"
            "CREATE TABLE %s (id INT AUTO_INCREMENT PRIMARY KEY, code INT NOT NULL) ENGINE=InnoDB;\n"
            % (cls.schema, cls.canary_table)
        )
        cls.TAB = "ga-charset-" + cls.SERVER

    @classmethod
    def tearDownClass(cls):
        try:
            if hasattr(cls, "lab"):
                cls.lab.api("/api/editor/close",
                            {"tab_id": cls.TAB, "connection": dict(cls.conn_payload), "discard": True})
        except Exception:
            pass
        try:
            if hasattr(cls, "admin_conn") and hasattr(cls, "schema"):
                cls.admin_conn.run_write("DROP DATABASE IF EXISTS %s;" % cls.schema)
        except Exception:
            pass

    def _assert_canary_empty(self, context):
        count = _canary_count(self.admin_conn, self.canary_table)
        self.assertEqual(count, 0, "canary table was written during %s on %s" % (context, self.SERVER))

    def test_01_run_write_multibyte_charsets_refuse_and_preserve_canary(self):
        self.assertTrue(self.supported, "server %s reported none of the target multibyte charsets" % self.SERVER)
        for label, binary in self.clients:
            conn = _ga_connection(self.ga_server, binary=binary)
            # Positive control under utf8mb4: executes as one literal, canary stays empty.
            utf8_sql = _canary_sql("\u4e2d", self.canary_table, 10)
            out = conn.run_write(utf8_sql + ";")
            self.assertIn("\u4e2d", out, "utf8mb4 run_write output missing payload on %s (%s)" % (self.SERVER, label))
            self._assert_canary_empty("run_write utf8mb4 (%s)" % label)

            for cs, ch in self.supported:
                flags = ["--default-character-set=" + cs, "--init-command=SET NAMES " + cs]
                for kind, sql in (
                    ("string", _canary_sql(ch, self.canary_table, 11)),
                    ("ident", _canary_ident_sql(ch, self.canary_table, 12)),
                ):
                    with self.subTest(client=label, charset=cs, kind=kind):
                        with self.assertRaises(ConnectorError,
                                               msg="run_write accepted %s/%s under %s on %s"
                                               % (cs, kind, label, self.SERVER)) as ctx:
                            conn.run_write(sql + ";", extra_flags=flags)
                        self._assert_canary_empty("run_write %s/%s (%s): %s" % (cs, kind, label, redact(ctx.exception)))

    def test_02_run_script_multibyte_charsets_refuse_and_preserve_canary(self):
        for label, binary in self.clients:
            conn = _ga_connection(self.ga_server, binary=binary)
            # Normal utf8mb4 script with trailing line comment before non-ASCII unit (F1).
            utf8_script = "SELECT 1 -- note\n;\n%s;\n" % _canary_sql("\u4e2d", self.canary_table, 20)
            out, err = conn.run_script(utf8_script)
            self.assertIn("\u4e2d", out, "utf8mb4 run_script missing payload on %s (%s): %s"
                          % (self.SERVER, label, redact(err)))
            self._assert_canary_empty("run_script utf8mb4 (%s)" % label)

            for cs, ch in self.supported:
                canary_stmt = _canary_sql(ch, self.canary_table, 21)
                flags = ["--default-character-set=" + cs, "--init-command=SET NAMES " + cs]
                # Forced client charset with trailing line comment before non-ASCII unit.
                with self.subTest(client=label, charset=cs, mode="forced-flags"):
                    script = "SELECT 1 -- note\n;\n%s;\n" % canary_stmt
                    with self.assertRaises(ConnectorError,
                                           msg="run_script accepted forced %s under %s on %s"
                                           % (cs, label, self.SERVER)) as ctx:
                        conn.run_script(script, extra_flags=flags)
                    self._assert_canary_empty("run_script forced %s (%s): %s"
                                              % (cs, label, redact(ctx.exception)))
                # Mid-script SET NAMES <cs> under utf8mb4 client.
                with self.subTest(client=label, charset=cs, mode="mid-script-set-names"):
                    script = "SET NAMES %s;\n%s;\n" % (cs, canary_stmt)
                    with self.assertRaises(ConnectorError,
                                           msg="run_script accepted mid-script SET NAMES %s under %s on %s"
                                           % (cs, label, self.SERVER)) as ctx:
                        conn.run_script(script)
                    self.assertIn("character set is not UTF-8", str(ctx.exception))
                    self._assert_canary_empty("run_script mid-script %s (%s)" % (cs, label))

    def test_03_editor_script_path_multibyte_charsets_refuse_and_preserve_canary(self):
        # 1. Open bound editor session and verify normal utf8mb4 non-ASCII run succeeds
        #    without executing the canary.
        warm = self.lab.api("/api/editor/run", {
            "tab_id": self.TAB, "connection": dict(self.conn_payload),
            "sql": "SELECT 1 AS ready", "wait": 20,
        })
        self.assertEqual(warm.get("status"), "complete",
                         "editor warmup failed on %s: %s" % (self.SERVER, redact(warm)))
        utf8_sql = _canary_sql("\u4e2d", self.canary_table, 30)
        res = self.lab.api("/api/editor/run", {
            "tab_id": self.TAB, "connection": dict(self.conn_payload),
            "sql": utf8_sql, "wait": 20,
        })
        self.assertEqual(res.get("status"), "complete",
                         "utf8mb4 editor run failed on %s: %s" % (self.SERVER, redact(res)))
        self._assert_canary_empty("editor utf8mb4")

        # 2. Mid-script SET NAMES <cs>; <canary> through the editor confirmation flow:
        #    even when the user confirms SET NAMES <cs>, the following non-ASCII unit's
        #    in-packet charset guard must abort the run before the canary executes.
        for cs, ch in self.supported:
            tab = "%s-mid-%s" % (self.TAB, cs)
            script = "SET NAMES %s;\n%s;" % (cs, _canary_sql(ch, self.canary_table, 31))
            try:
                with self.subTest(charset=cs, mode="editor-mid-script"):
                    warm_mid = self.lab.api("/api/editor/run", {
                        "tab_id": tab, "connection": dict(self.conn_payload),
                        "sql": "SELECT 1 AS ready", "wait": 20,
                    })
                    self.assertEqual(warm_mid.get("status"), "complete",
                                     "editor mid-script warmup failed on %s/%s: %s"
                                     % (self.SERVER, cs, redact(warm_mid)))
                    first = self.lab.api("/api/editor/run", {
                        "tab_id": tab, "connection": dict(self.conn_payload),
                        "sql": script, "wait": 20,
                    })
                    status = first.get("status")
                    final = first
                    if status == "confirm":
                        token = first.get("review_token") or (first.get("plan") or {}).get("review_token")
                        self.assertTrue(token, "confirm response lacked review_token on %s/%s" % (self.SERVER, cs))
                        final = self.lab.api("/api/editor/run", {
                            "tab_id": tab, "connection": dict(self.conn_payload),
                            "sql": script, "review_token": token, "confirmed": True, "wait": 20,
                        })
                    if final.get("status") in _REFUSAL_STATUSES:
                        pass
                    else:
                        run = final.get("run") or final
                        stmts = run.get("statements") or ()
                        self.assertEqual(run.get("state"), "error",
                                         "editor mid-script %s did not fail on %s: %s"
                                         % (cs, self.SERVER, redact(final)))
                        self.assertIn("utf-8", (run.get("message") or "").lower(),
                                      "editor mid-script %s missing charset refusal message on %s: %s"
                                      % (cs, self.SERVER, redact(run.get("message"))))
                        if len(stmts) >= 2:
                            self.assertEqual(stmts[1].get("status"), "not_run",
                                             "non-ASCII unit 2 ran under %s on %s" % (cs, self.SERVER))
                    self._assert_canary_empty("editor mid-script %s" % cs)
            finally:
                try:
                    self.lab.api("/api/editor/close",
                                 {"tab_id": tab, "connection": dict(self.conn_payload), "discard": True})
                except Exception:
                    pass

        # 3. Forced client charset on editor startup: editor reads @@character_set_client
        #    and refuses non-ASCII SQL before sending.
        for cs, ch in self.supported:
            tab = "%s-forced-%s" % (self.TAB, cs)
            forced_flags = ("--default-character-set=" + cs, "--init-command=SET NAMES " + cs)
            canary_sql = _canary_sql(ch, self.canary_table, 32)
            try:
                with self.subTest(charset=cs, mode="editor-forced-startup"):
                    with mock.patch.object(connector, "CLIENT_CHARSET_FLAGS", forced_flags):
                        warm_f = self.lab.api("/api/editor/run", {
                            "tab_id": tab, "connection": dict(self.conn_payload),
                            "sql": "SELECT 1 AS ready", "wait": 20,
                        })
                        self.assertEqual(warm_f.get("status"), "complete",
                                         "forced-%s editor warmup failed on %s: %s"
                                         % (cs, self.SERVER, redact(warm_f)))
                        refused_msg = ""
                        try:
                            res = self.lab.api("/api/editor/run", {
                                "tab_id": tab, "connection": dict(self.conn_payload),
                                "sql": canary_sql, "wait": 20,
                            })
                            self.assertIn(res.get("status"), _REFUSAL_STATUSES,
                                          "forced-%s editor did not refuse non-ASCII SQL on %s: %s"
                                          % (cs, self.SERVER, redact(res)))
                            refused_msg = (res.get("message") or res.get("error") or "").lower()
                        except LabError as exc:
                            refused_msg = str(exc).lower()
                        self.assertIn(cs, refused_msg,
                                      "forced-%s editor refusal did not name charset on %s: %s"
                                      % (cs, self.SERVER, refused_msg))
                    self._assert_canary_empty("editor forced %s" % cs)
            finally:
                try:
                    self.lab.api("/api/editor/close",
                                 {"tab_id": tab, "connection": dict(self.conn_payload), "discard": True})
                except Exception:
                    pass


class MySQL57CharsetGuardTest(_GACharsetGuardBase, unittest.TestCase):
    SERVER = "mysql-5.7"


class MySQL80CharsetGuardTest(_GACharsetGuardBase, unittest.TestCase):
    SERVER = "mysql-8.0"


class MySQL84CharsetGuardTest(_GACharsetGuardBase, unittest.TestCase):
    SERVER = "mysql-8.4"


class MySQL97CharsetGuardTest(_GACharsetGuardBase, unittest.TestCase):
    SERVER = "mysql-9.7"


class MySQL267CharsetGuardTest(_GACharsetGuardBase, unittest.TestCase):
    SERVER = "mysql-26.7"


class Percona80CharsetGuardTest(_GACharsetGuardBase, unittest.TestCase):
    SERVER = "percona-8.0"


class Percona84CharsetGuardTest(_GACharsetGuardBase, unittest.TestCase):
    SERVER = "percona-8.4"


class VillageSQL84CharsetGuardTest(_GACharsetGuardBase, unittest.TestCase):
    SERVER = "villagesql-8.4"


class VillageSQLPercona84CharsetGuardTest(_GACharsetGuardBase, unittest.TestCase):
    SERVER = "villagesql-percona-8.4"


class VillageSQL97CharsetGuardTest(_GACharsetGuardBase, unittest.TestCase):
    SERVER = "villagesql-9.7"


class MariaDB106CharsetGuardTest(_GACharsetGuardBase, unittest.TestCase):
    SERVER = "mariadb-10.6"


class MariaDB1011CharsetGuardTest(_GACharsetGuardBase, unittest.TestCase):
    SERVER = "mariadb-10.11"


class MariaDB114CharsetGuardTest(_GACharsetGuardBase, unittest.TestCase):
    SERVER = "mariadb-11.4"


class MariaDB118CharsetGuardTest(_GACharsetGuardBase, unittest.TestCase):
    SERVER = "mariadb-11.8"


class MariaDB123CharsetGuardTest(_GACharsetGuardBase, unittest.TestCase):
    SERVER = "mariadb-12.3"


class MariaDB130CharsetGuardTest(_GACharsetGuardBase, unittest.TestCase):
    SERVER = "mariadb-13.0"


class ProxySQLCharsetGuardTest(unittest.TestCase):
    """K6 live checks through the cluster-matrix ProxySQL frontend (127.0.0.1:36033)."""

    @classmethod
    def setUpClass(cls):
        require_live()
        if not _scope_allows("proxysql"):
            raise unittest.SkipTest("ProxySQL charset checks disabled by MYFLAMES_LIVE_CHARSET_SCOPE")
        if not os.path.exists(credentials_path()):
            raise unittest.SkipTest("cluster lab credentials absent at %s" % credentials_path())
        try:
            check_lab("ic", "proxysql")
        except LabError as exc:
            raise unittest.SkipTest("ProxySQL lab is not running: %s" % redact(exc))
        cls.clients = _discover_clients()
        if not cls.clients:
            raise unittest.SkipTest("no mysql or mariadb client binary installed on host")
        cls.home = make_home("charset-proxysql")
        cls.lab = Lab()
        cls.pw = lab_password()
        cls.profile = cls.lab.store.save(
            "profile", {"name": "proxysql-charset", "host": "127.0.0.1", "port": 36033,
                        "user": "mf_admin", "type": "development"},
            None, password=cls.pw, remember=True)
        cls.conn_payload = {"profile_id": cls.profile["id"], "host": "127.0.0.1", "port": 36033,
                            "user": "mf_admin", "password": "", "type": "development"}
        cls.proxy_conn = MySQLConnection(
            host="127.0.0.1", port=36033, user="mf_admin", password=cls.pw,
            ssl_mode="PREFERRED", binary=cls.clients[0][1],
        )
        cls.supported = _supported_charsets(cls.proxy_conn)
        cls.schema = _unique("mf_k6p_")
        cls.canary_table = "%s.canary" % cls.schema
        cls.proxy_conn.run_write(
            "CREATE DATABASE %s;\n"
            "CREATE TABLE %s (id INT AUTO_INCREMENT PRIMARY KEY, code INT NOT NULL) ENGINE=InnoDB;\n"
            % (cls.schema, cls.canary_table)
        )
        cls.TAB = "proxy-charset-tab"

    @classmethod
    def tearDownClass(cls):
        try:
            if hasattr(cls, "lab"):
                cls.lab.api("/api/editor/close",
                            {"tab_id": cls.TAB, "connection": dict(cls.conn_payload), "discard": True})
        except Exception:
            pass
        try:
            if hasattr(cls, "proxy_conn") and hasattr(cls, "schema"):
                cls.proxy_conn.run_write("DROP DATABASE IF EXISTS %s;" % cls.schema)
        except Exception:
            pass

    def _assert_canary_empty(self, context):
        count = _canary_count(self.proxy_conn, self.canary_table)
        self.assertEqual(count, 0, "ProxySQL canary table was written during %s" % context)

    def test_01_editor_refuses_non_ascii_through_proxysql_and_allows_ascii(self):
        ascii_res = self.lab.api("/api/editor/run", {
            "tab_id": self.TAB, "connection": dict(self.conn_payload),
            "sql": "SELECT 1 AS ok", "wait": 15,
        })
        self.assertEqual(ascii_res.get("status"), "complete",
                         "ASCII read through ProxySQL failed: %s" % redact(ascii_res))
        # 1. Plain non-ASCII SQL (no backslash ambiguity) must hit ROUTED_CHARSET_PROBLEM.
        plain_msg = ""
        try:
            refused_plain = self.lab.api("/api/editor/run", {
                "tab_id": self.TAB, "connection": dict(self.conn_payload),
                "sql": "SELECT '\u4e2d' AS label", "wait": 15,
            })
            self.assertIn(refused_plain.get("status"), _REFUSAL_STATUSES,
                          "ProxySQL editor did not refuse plain non-ASCII SQL: %s" % redact(refused_plain))
            plain_msg = (refused_plain.get("message") or refused_plain.get("error") or "").lower()
        except LabError as exc:
            plain_msg = str(exc).lower()
        self.assertIn("not bound to one server session", plain_msg,
                      "unexpected ProxySQL refusal for plain non-ASCII: %s" % plain_msg)

        # 2. Backslash-escape canary SQL is also refused before sending; canary stays empty.
        non_ascii_sql = _canary_sql("\u4e2d", self.canary_table, 40)
        canary_msg = ""
        try:
            refused = self.lab.api("/api/editor/run", {
                "tab_id": self.TAB, "connection": dict(self.conn_payload),
                "sql": non_ascii_sql, "wait": 15,
            })
            self.assertIn(refused.get("status"), _REFUSAL_STATUSES,
                          "ProxySQL editor did not refuse canary non-ASCII SQL: %s" % redact(refused))
            canary_msg = (refused.get("message") or refused.get("error") or "").lower()
        except LabError as exc:
            canary_msg = str(exc).lower()
        self.assertIn("not bound", canary_msg,
                      "unexpected ProxySQL refusal for canary non-ASCII: %s" % canary_msg)
        self._assert_canary_empty("editor non-ASCII through ProxySQL")

    def test_02_connector_paths_through_proxysql_preserve_canary(self):
        self.assertTrue(self.supported, "ProxySQL backend reported no target multibyte charsets")
        for label, binary in self.clients:
            conn = MySQLConnection(
                host="127.0.0.1", port=36033, user="mf_admin", password=self.pw,
                ssl_mode="PREFERRED", binary=binary,
            )
            for cs, ch in self.supported:
                canary_stmt = _canary_sql(ch, self.canary_table, 41)
                flags = ["--default-character-set=" + cs, "--init-command=SET NAMES " + cs]
                with self.subTest(client=label, charset=cs, path="run_write"):
                    with self.assertRaises(ConnectorError,
                                           msg="ProxySQL run_write accepted %s (%s)" % (cs, label)):
                        conn.run_write(canary_stmt + ";", extra_flags=flags)
                    self._assert_canary_empty("ProxySQL run_write %s (%s)" % (cs, label))
                with self.subTest(client=label, charset=cs, path="run_script"):
                    with self.assertRaises(ConnectorError,
                                           msg="ProxySQL run_script accepted %s (%s)" % (cs, label)):
                        conn.run_script("SELECT 1 -- note\n;\n%s;\n" % canary_stmt, extra_flags=flags)
                    self._assert_canary_empty("ProxySQL run_script %s (%s)" % (cs, label))


class _F2CloneCharsetBase(object):
    """F2 live check: CLONE INSTANCE behind charset_session_guard() in one packet."""

    SERVER = None

    @classmethod
    def setUpClass(cls):
        require_live()
        if not _scope_allows("ga"):
            raise unittest.SkipTest("GA/F2 checks disabled by MYFLAMES_LIVE_CHARSET_SCOPE")
        try:
            servers = ga_servers()
        except LabError as exc:
            raise unittest.SkipTest("the GA matrix is not available here: %s" % redact(exc))
        entry = servers.get(cls.SERVER)
        if not entry or not entry.get("up"):
            raise unittest.SkipTest("GA server %s is not running (scripts/ga-matrix.sh up %s)"
                                    % (cls.SERVER, cls.SERVER))
        cls.clients = _discover_clients()
        if not cls.clients:
            raise unittest.SkipTest("no mysql client binary installed on host")
        cls.ga_server = entry
        cls.admin_conn = _ga_connection(entry, binary=cls.clients[0][1])
        # Ensure the clone plugin is installed on this throwaway GA container.
        rows = cls.admin_conn.query_rows(
            "SELECT PLUGIN_STATUS FROM information_schema.PLUGINS WHERE PLUGIN_NAME = 'clone'"
        )
        if not rows or rows[0][0].upper() != "ACTIVE":
            try:
                cls.admin_conn.run_write("INSTALL PLUGIN clone SONAME 'mysql_clone.so';")
            except ConnectorError as exc:
                raise unittest.SkipTest("clone plugin unavailable on %s: %s" % (cls.SERVER, redact(exc)))

    def _clone_tool_and_conn(self):
        binary = self.clients[0][1]
        tool = {"name": "mysql", "path": binary, "realpath": os.path.realpath(binary)}
        conn_dict = {
            "host": self.ga_server.get("host") or "127.0.0.1",
            "port": int(self.ga_server["port"]),
            "user": "mf_admin",
            "password": ga_passwords()["MF_ADMIN_PASSWORD"],
            "ssl_mode": "PREFERRED",
        }
        return tool, conn_dict

    def test_01_clone_instance_accepted_in_guarded_packet_and_blocked_under_gbk(self):
        tool, conn_dict = self._clone_tool_and_conn()
        # Non-ASCII password triggers _invoke_charset_guarded_sql in lifecycle.clone_job.
        # Using a donor host outside clone_valid_donor_list exercises Sql_cmd_clone::execute
        # and returns ER_CLONE_DONOR_DENIED (3868) without altering the server datadir,
        # proving MySQL parsed and dispatched CLONE INSTANCE as a subsequent statement of
        # one COM_QUERY packet (sql/sql_parse.cc:2167-2243, 4753-4769).
        clone_sql = (
            "CLONE INSTANCE FROM 'mf_clone'@'127.0.0.1':33999 "
            "IDENTIFIED BY 'pw_\u4e2d' DATA DIRECTORY = '/tmp/mf_f2_never_created' REQUIRE NO SSL"
        )
        clone_args = (["--local-infile=0", "--batch", "--skip-column-names", "--unbuffered", "--skip-reconnect"]
                      + list(dbops.WRITE_CLIENT_FLAGS))
        marker_stmt = lifecycle.TAG + "SELECT CONCAT('mf_f2_', CONNECTION_ID());\n"

        # 1. Under utf8mb4: guard passes, CLONE INSTANCE is parsed and executed by
        #    Sql_cmd_clone::execute (fails with ER_CLONE_SYS_CONFIG 3869 from
        #    clone_remote_client, NOT syntax error 1064).
        job = lifecycle.LifecycleJob("clone", lambda _job: None, connection=conn_dict)
        with self.assertRaises(lifecycle.LifecycleError) as ctx:
            lifecycle._invoke_charset_guarded_sql(job, tool, conn_dict, clone_args, clone_sql,
                                                  prefix_sql=marker_stmt)
        code = getattr(ctx.exception, "server_error_code", None) or dbops.error_code(str(ctx.exception))
        self.assertEqual(code, 3869,
                         "expected ER_CLONE_SYS_CONFIG (3869) from Sql_cmd_clone::execute on %s, got %r (%s)"
                         % (self.SERVER, code, redact(ctx.exception)))

        # 2. Also verify CLONE INSTANCE literally as the 2nd statement of one packet
        #    (guard + CLONE INSTANCE without intermediate marker SELECT).
        two_stmt_job = lifecycle.LifecycleJob("clone", lambda _job: None, connection=conn_dict)
        guard = dbops.charset_session_guard()[0]
        delim = dbops.choose_packet_delimiter((guard, clone_sql))
        two_stmt_script = "%sDELIMITER %s\n%s\n%s\n%s\nDELIMITER ;\n" % (
            marker_stmt, delim, guard, clone_sql, delim)
        with self.assertRaises(lifecycle.LifecycleError) as ctx2:
            lifecycle._invoke(two_stmt_job, tool, conn_dict, clone_args, two_stmt_script)
        code2 = getattr(ctx2.exception, "server_error_code", None) or dbops.error_code(str(ctx2.exception))
        self.assertEqual(code2, 3869,
                         "expected ER_CLONE_SYS_CONFIG (3869) for 2-stmt guarded CLONE on %s, got %r (%s)"
                         % (self.SERVER, code2, redact(ctx2.exception)))

        # 3. Under forced gbk: charset guard raises ERROR 1242 -> CHARSET_GUARD_REFUSAL
        #    BEFORE CLONE INSTANCE is parsed or executed (never 3868).
        gbk_job = lifecycle.LifecycleJob("clone", lambda _job: None, connection=conn_dict)
        gbk_args = clone_args + ["--default-character-set=gbk", "--init-command=SET NAMES gbk"]
        with self.assertRaises(lifecycle.LifecycleError) as gbk_ctx:
            lifecycle._invoke_charset_guarded_sql(gbk_job, tool, conn_dict, gbk_args, clone_sql,
                                                  prefix_sql=marker_stmt)
        self.assertEqual(str(gbk_ctx.exception), dbops.CHARSET_GUARD_REFUSAL,
                         "expected charset guard refusal under gbk on %s, got: %s"
                         % (self.SERVER, redact(gbk_ctx.exception)))


class MySQL80CloneCharsetGuardTest(_F2CloneCharsetBase, unittest.TestCase):
    SERVER = "mysql-8.0"


class MySQL84CloneCharsetGuardTest(_F2CloneCharsetBase, unittest.TestCase):
    SERVER = "mysql-8.4"


if __name__ == "__main__":
    unittest.main()
