"""
End-to-end integration tests that run the connector and collectors against
real MySQL 8.4 and MariaDB 11.4 containers.

This module is skipped automatically when Docker is not available so CI can
run the rest of the suite in plain Python environments. When Docker IS
available the whole class takes roughly 60–90 seconds because it boots the
containers, seeds them, creates two different user accounts (one with
``mysql_native_password``, one with ``caching_sha2_password``), and then
drives the real ``myflames.connector`` against them.

Run directly:
    python3 -m unittest test.test_connector_integration -v

The live classes are steered by MYFLAMES_LIVE_DOCKER and
MYFLAMES_REQUIRE_LIVE; see test/_live_switches.py.
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import unittest
import uuid

TEST_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(TEST_DIR))
sys.path.insert(0, TEST_DIR)

import _live_switches

from myflames import live
from myflames.connector import MySQLConnection, ConnectorError
from myflames.collectors import (
    collect_schema,
    collect_stats,
    collect_session_variables,
    extract_table_names,
)
from myflames.advisor import advise
from myflames.parser import parse_explain, analyze_plan


# ---------------------------------------------------------------------------
# Docker availability probe
# ---------------------------------------------------------------------------

def _docker_problem():
    """Return None when Docker is usable, else a description of the problem.

    "Usable" means the Docker daemon is reachable AND a mysql client
    binary is on PATH (the connector needs one to talk to the container
    even though the server runs inside Docker).
    """
    if not shutil.which("docker"):
        return "no docker binary on PATH"
    if not (shutil.which("mysql") or shutil.which("mariadb")):
        return "no mysql or mariadb client binary on PATH"
    # A CI runner's daemon can still be starting when the tests begin (docker
    # info timed out after 5 s once): when live tests are required, keep trying
    # for a minute (the last try may run up to 15 s past it); otherwise answer
    # quickly so a machine without Docker skips.
    required = _live_switches.live_required()
    deadline = time.time() + (60 if required else 0)
    while True:
        try:
            r = subprocess.run(
                ["docker", "info", "--format", "{{.ServerVersion}}"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=15 if required else 5,
            )
        except Exception as exc:
            problem = "docker info failed: {}".format(exc)
        else:
            if r.returncode == 0:
                return None
            problem = "docker daemon not reachable: {}".format(
                r.stderr.decode("utf-8", errors="replace").strip())
        if time.time() >= deadline:
            return problem
        time.sleep(2)


_DOCKER_PROBLEM = _docker_problem()
_HAVE_DOCKER = _DOCKER_PROBLEM is None


# ---------------------------------------------------------------------------
# Docker helpers
# ---------------------------------------------------------------------------

def _docker(*args, check=True, capture=True):
    """Run a docker command and return the CompletedProcess."""
    kw = {}
    if capture:
        kw["stdout"] = subprocess.PIPE
        kw["stderr"] = subprocess.PIPE
    r = subprocess.run(["docker"] + list(args), **kw)
    if check and r.returncode != 0:
        msg = ""
        if r.stderr is not None:
            msg = r.stderr.decode("utf-8", errors="replace")
        raise RuntimeError("docker {} failed: {}".format(args[0], msg))
    return r


def _wait_ready(container, cmd, timeout=90):
    """Poll a container until *cmd* returns zero or *timeout* expires."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = subprocess.run(
            ["docker", "exec", container] + cmd,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if r.returncode == 0:
            return True
        time.sleep(1)
    return False


def _free_port():
    """Return a free TCP port on localhost."""
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ---------------------------------------------------------------------------
# Base test case
# ---------------------------------------------------------------------------

@_live_switches.maybe_skip(_HAVE_DOCKER)
class BaseLiveServerTest(unittest.TestCase):
    """Base class that spins up ONE container per subclass.

    Subclasses override :attr:`IMAGE`, :attr:`IS_MARIADB`, and :meth:`_setup_auth`
    to create the two user accounts we test with.
    """

    IMAGE = None            # e.g. "mysql:8.4"
    IS_MARIADB = False
    ROOT_PASSWORD = "rootpass-" + uuid.uuid4().hex[:6]
    #: Extra mysqld args appended to the docker image entrypoint. MySQL 8.4
    #: disables ``mysql_native_password`` by default — we explicitly enable
    #: it so the native-password user can actually authenticate.
    MYSQLD_ARGS = ()

    @classmethod
    def setUpClass(cls):
        _live_switches.require_live_docker(_DOCKER_PROBLEM)
        cls.container = "myflames-it-" + uuid.uuid4().hex[:8]
        cls.port = _free_port()
        env_var = "MARIADB_ROOT_PASSWORD" if cls.IS_MARIADB else "MYSQL_ROOT_PASSWORD"
        try:
            _docker(
                "run", "-d", "--rm",
                "--name", cls.container,
                "-e", env_var + "=" + cls.ROOT_PASSWORD,
                "-p", "{}:3306".format(cls.port),
                cls.IMAGE, *cls.MYSQLD_ARGS,
            )
        except RuntimeError as exc:
            # The image isn't cached and couldn't be pulled (e.g. a Docker Hub
            # registry outage or network timeout in CI). With
            # MYFLAMES_REQUIRE_LIVE=1 that fails the class; otherwise it
            # skips, consistent with how this module skips when Docker is
            # absent.
            _live_switches.fail_or_skip(
                "could not start {} (image pull/run failed): {}".format(cls.IMAGE, exc)
            )
        # Wait for the server to accept connections (use docker exec to bypass
        # the "first user created without TLS" issue on caching_sha2).
        ready_cmd = (
            ["mariadb-admin", "--protocol=TCP", "-h127.0.0.1",
             "-uroot", "-p" + cls.ROOT_PASSWORD, "ping"]
            if cls.IS_MARIADB
            else ["mysqladmin", "--protocol=TCP", "-h127.0.0.1",
                  "-uroot", "-p" + cls.ROOT_PASSWORD, "ping"]
        )
        if not _wait_ready(cls.container, ready_cmd, timeout=120):
            _docker("logs", cls.container, check=False)
            _live_switches.fail_or_skip(
                "Server in container {} did not become ready".format(cls.container)
            )
        cls._setup_auth()
        cls._seed_data()

    @classmethod
    def tearDownClass(cls):
        try:
            _docker("rm", "-f", "-v", cls.container, check=False)
        except Exception:
            pass

    # ---- subclass hooks ------------------------------------------------

    @classmethod
    def _exec_root_sql(cls, sql):
        """Run SQL via ``docker exec`` as root inside the container.

        Uses ``--protocol=TCP --host=127.0.0.1`` so both MySQL and MariaDB
        use the TCP listener rather than the unix socket — MariaDB's root
        is bound to ``unix_socket`` plugin by default and MySQL's image
        sometimes has no socket at the path the client looks for.
        """
        bin_ = "mariadb" if cls.IS_MARIADB else "mysql"
        cmd = [
            "docker", "exec", cls.container,
            bin_, "--protocol=TCP", "-h127.0.0.1",
            "-uroot", "-p" + cls.ROOT_PASSWORD, "-N", "-s", "-r",
            "-e", sql,
        ]
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if r.returncode != 0:
            raise RuntimeError(
                "root SQL failed: {}".format(r.stderr.decode("utf-8", errors="replace"))
            )
        return r.stdout.decode("utf-8", errors="replace")

    @classmethod
    def _setup_auth(cls):
        """Create two test users — one native, one caching_sha2."""
        cls.native_pw = "native-" + uuid.uuid4().hex[:8]
        cls.sha2_pw   = "sha2-"   + uuid.uuid4().hex[:8]
        # Both users get all privs on testdb so the advisor has something
        # to look at. We also grant PROCESS so SHOW VARIABLES works cleanly
        # across versions.
        cls._exec_root_sql("CREATE DATABASE IF NOT EXISTS testdb;")
        if cls.IS_MARIADB:
            # MariaDB doesn't implement caching_sha2_password; fall back to
            # the native equivalent and mark the user as such. The test still
            # exercises a second independent account so it's meaningful.
            cls._exec_root_sql(
                "CREATE USER IF NOT EXISTS 'user_native'@'%' IDENTIFIED BY '{}';"
                .format(cls.native_pw)
            )
            cls._exec_root_sql(
                "CREATE USER IF NOT EXISTS 'user_sha2'@'%' IDENTIFIED BY '{}';"
                .format(cls.sha2_pw)
            )
        else:
            cls._exec_root_sql(
                "CREATE USER IF NOT EXISTS 'user_native'@'%' "
                "IDENTIFIED WITH mysql_native_password BY '{}';".format(cls.native_pw)
            )
            cls._exec_root_sql(
                "CREATE USER IF NOT EXISTS 'user_sha2'@'%' "
                "IDENTIFIED WITH caching_sha2_password BY '{}';".format(cls.sha2_pw)
            )
        cls._exec_root_sql("GRANT ALL ON testdb.* TO 'user_native'@'%';")
        cls._exec_root_sql("GRANT ALL ON testdb.* TO 'user_sha2'@'%';")
        cls._exec_root_sql("GRANT PROCESS ON *.* TO 'user_native'@'%';")
        cls._exec_root_sql("GRANT PROCESS ON *.* TO 'user_sha2'@'%';")
        cls._exec_root_sql("FLUSH PRIVILEGES;")

    @classmethod
    def _seed_data(cls):
        """Populate a small schema the tests can run EXPLAIN ANALYZE against."""
        cls._exec_root_sql("USE testdb;")
        cls._exec_root_sql(
            "CREATE TABLE IF NOT EXISTS testdb.users ("
            "  id INT PRIMARY KEY AUTO_INCREMENT,"
            "  country VARCHAR(2),"
            "  status VARCHAR(20),"
            "  KEY idx_country (country)"
            ") ENGINE=InnoDB;"
        )
        cls._exec_root_sql(
            "CREATE TABLE IF NOT EXISTS testdb.orders ("
            "  id INT PRIMARY KEY AUTO_INCREMENT,"
            "  user_id INT,"
            "  amount DECIMAL(10,2),"
            "  KEY idx_user (user_id)"
            ") ENGINE=InnoDB;"
        )
        # A few hundred rows is enough to make EXPLAIN ANALYZE meaningful
        # without making the test slow.
        if cls.IS_MARIADB:
            cls._exec_root_sql("SET max_recursive_iterations=20000;")
        else:
            cls._exec_root_sql("SET cte_max_recursion_depth=20000;")
        cls._exec_root_sql(
            "INSERT INTO testdb.users (country, status) "
            "WITH RECURSIVE s(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM s WHERE n<500) "
            "SELECT IF(n%3=0,'US','UK'), 'active' FROM s;"
        )
        cls._exec_root_sql(
            "INSERT INTO testdb.orders (user_id, amount) "
            "WITH RECURSIVE s(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM s WHERE n<500) "
            "SELECT (n%500)+1, n*1.0 FROM s;"
        )
        cls._exec_root_sql("ANALYZE TABLE testdb.users, testdb.orders;")

    # ---- shared assertions --------------------------------------------

    def _connect(self, user, password):
        return MySQLConnection(
            host="127.0.0.1",
            port=self.port,
            user=user,
            password=password,
            database="testdb",
            # MySQL's throwaway image supplies TLS certificates. Full SHA-2
            # authentication must use TLS rather than fetch an untrusted key.
            ssl_mode="DISABLED" if self.IS_MARIADB else "REQUIRED",
        )

    def _assert_pipeline(self, user, password):
        """Run the full pipeline end-to-end against the given user and
        assert every collector and the advisor produced something."""
        with self._connect(user, password) as conn:
            # 1. Version round-trip confirms auth works
            version = conn.server_version()
            self.assertTrue(version)

            # 2. Run analysis (the workspace capture job) returns a plan
            # parse_explain can digest.
            sql = (
                "SELECT u.country, COUNT(*) FROM users u "
                "JOIN orders o ON o.user_id = u.id "
                "WHERE u.status = 'active' GROUP BY u.country"
            )
            job = live.LiveJob({'connection': {
                'host': '127.0.0.1', 'port': self.port, 'user': user, 'password': password,
                'database': 'testdb', 'ssl_mode': 'DISABLED' if self.IS_MARIADB else 'REQUIRED'},
                'query': sql, 'mode': 'analyze'})
            job.run()
            self.assertEqual(job.state, 'complete', job.error)
            raw = job.result['raw']
            self.assertTrue(raw.strip(), "EXPLAIN ANALYZE returned empty output")

            # 3. Parser digests it and analyze_plan runs
            root = parse_explain(raw)
            self.assertIsInstance(root, dict)
            self.assertIn("children", root)
            analysis = analyze_plan(root)

            # 4. Collectors pull schema, stats, variables
            tables = extract_table_names(sql, default_schema="testdb")
            self.assertIn("testdb.users", tables)
            self.assertIn("testdb.orders", tables)

            schema = collect_schema(conn, tables)
            self.assertIn("testdb.users", schema)
            self.assertEqual(schema["testdb.users"]["engine"], "InnoDB")
            # The index we created must be discovered
            idx_names = [i.get("name") for i in schema["testdb.users"]["indexes"]]
            self.assertIn("idx_country", idx_names)

            stats = collect_stats(conn, tables)
            self.assertIn("testdb.users", stats)
            self.assertGreater(stats["testdb.users"]["table_rows"], 0)

            variables = collect_session_variables(conn)
            self.assertIn("innodb_buffer_pool_size", variables)
            self.assertIn("sort_buffer_size", variables)
            self.assertIn("optimizer_switch", variables)

            # 5. Advisor populates the environment hints
            advise(analysis, schema=schema, stats=stats, variables=variables)
            self.assertIn("environment_warnings", analysis)
            self.assertIn("environment_suggestions", analysis)
            self.assertIn("collected_variables", analysis)

    # ---- test methods (override IMAGE/IS_MARIADB in subclasses) -------

    def test_native_password_user(self):
        self._assert_pipeline("user_native", self.native_pw)

    def test_caching_sha2_password_user(self):
        self._assert_pipeline("user_sha2", self.sha2_pw)

    def test_wrong_password_fails_cleanly(self):
        with self._connect("user_native", "definitely-wrong") as conn:
            with self.assertRaises(ConnectorError) as ctx:
                conn.run("SELECT 1")
            self.assertIn("access", str(ctx.exception).lower())

    def test_no_collect_schema_toggle(self):
        """Verify the collector functions honour being skipped (they're
        called conditionally by the CLI; we simulate the skip directly)."""
        with self._connect("user_native", self.native_pw) as conn:
            tables = ["testdb.users"]
            # When the CLI passes --no-collect-schema, schema == {} is the
            # expected contract. Here we just verify the empty path is safe.
            advise({"full_scans": []}, schema={}, stats={}, variables={})


    # ---- lifecycle job KILL QUERY with real clients ----------------------
    #
    # LifecycleJob._kill_query on a session that a real mysql client opened
    # through the job's own tool path (lifecycle._invoke), whose marker line
    # carries the session's server identity (_session_marker_statement).

    def _lifecycle(self):
        from myflames import lifecycle as lc
        connection = {"host": "127.0.0.1", "port": self.port, "user": "user_native",
                      "password": self.native_pw, "ssl_mode": "DISABLED" if self.IS_MARIADB else "REQUIRED"}
        errors = []

        class Recording(lc.LifecycleConnection):
            """The real transport; keeps each error the KILL QUERY packet got."""
            def run(self, *args, **kwargs):
                try:
                    return super(Recording, self).run(*args, **kwargs)
                except ConnectorError as exc:
                    errors.append(exc)
                    raise
        job = lc.LifecycleJob("dump", lambda job: None, connection, Recording)
        with lc._connect(lc.LifecycleConnection, connection) as conn:
            server = lc.read_server(conn, connection)
        job.bind_server(server)
        tools = lc.detect_tools()
        name = next((n for n in ("mysql", "mariadb") if lc._tool(tools, n).get("available")), None)
        if name is None:
            self.fail("no usable mysql or mariadb client for the lifecycle job: %r" % (tools,))
        # Every session the job's marker names, as the job read it.
        job.seen = []
        emit = job.emit

        def recorded(text, stream="status"):
            emit(text, stream)
            connection_id, session = job._session()
            if connection_id and (not job.seen or job.seen[-1][0] != connection_id):
                job.seen.append((connection_id, session))
        job.emit = recorded
        return lc, job, server, connection, dict(lc._tool(tools, name), name=name), errors

    def _start_sleep(self, lc, job, connection, tool, seconds=30):
        """A tool session running SELECT SLEEP(seconds), started the way a
        restore starts its client: (thread, outcome, session id, session)."""
        outcome = {}

        def run():
            began = time.monotonic()
            try:
                outcome["stdout"] = lc._invoke(
                    job, tool, connection, ["--batch", "--skip-column-names", "--unbuffered", "--skip-reconnect"],
                    lc._session_marker_statement(job) + "SELECT SLEEP(%d);\n" % seconds)[0]
            except Exception as exc:  # pragma: no cover - reported below
                outcome["error"] = exc
            outcome["seconds"] = time.monotonic() - began
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not job.seen and thread.is_alive():
            time.sleep(0.05)
        if not job.seen:
            thread.join(1)
            self.fail("the tool printed no session marker: %r" % (outcome,))
        connection_id, session = job.seen[-1]
        return thread, outcome, connection_id, session

    def _sleeping(self, connection_id):
        return self._exec_root_sql(
            "SELECT COUNT(*) FROM information_schema.PROCESSLIST WHERE ID = %d AND INFO LIKE 'SELECT SLEEP(%%'"
            % connection_id).strip() == "1"

    def _expected_session(self, server):
        fields = ("server_id", "hostname", "port", "version") if self.IS_MARIADB else ("server_uuid",)
        return {"engine": server["engine"], "identity": {f: str(server["identity"][f]) for f in fields}}

    def test_lifecycle_marker_line_carries_the_tool_sessions_identity(self):
        lc, job, server, connection, tool, errors = self._lifecycle()
        self.assertEqual(server["engine"], "mariadb" if self.IS_MARIADB else "mysql")
        thread, outcome, connection_id, session = self._start_sleep(lc, job, connection, tool, seconds=1)
        thread.join(30)
        self.assertNotIn("error", outcome)
        self.assertEqual(session, (self._expected_session(server), False))
        self.assertEqual([e["text"] for e in job.events if e["text"] == lc.SESSION_OTHER_SERVER], [])

    def test_lifecycle_kill_query_ends_a_running_tool_statement(self):
        lc, job, server, connection, tool, errors = self._lifecycle()
        thread, outcome, connection_id, session = self._start_sleep(lc, job, connection, tool)
        self.assertTrue(self._sleeping(connection_id))
        self.assertIs(job._kill_query(), True)
        thread.join(25)
        self.assertFalse(thread.is_alive())
        self._assert_interrupted(outcome)
        self.assertEqual(job.cancel_error, "")
        self.assertFalse(self._sleeping(connection_id))

    def _assert_interrupted(self, outcome):
        """KILL QUERY ended the SLEEP early: MySQL's SLEEP returns 1, MariaDB's
        statement fails with ERROR 1317 (Query execution was interrupted)."""
        self.assertLess(outcome["seconds"], 25)
        if self.IS_MARIADB:
            self.assertIn("ERROR 1317", str(outcome.get("error")))
        else:
            self.assertNotIn("error", outcome)
            self.assertEqual(outcome["stdout"].strip().splitlines()[-1], "1")  # After the marker line.

    def test_lifecycle_kill_query_on_an_ended_session_says_so_only_with_its_identity(self):
        lc, job, server, connection, tool, errors = self._lifecycle()
        thread, outcome, connection_id, session = self._start_sleep(lc, job, connection, tool, seconds=0)
        thread.join(30)
        self.assertNotIn("error", outcome)
        # Only the identity the bound job checked before it started: unconfirmed.
        self.assertIs(job._kill_query(connection_id, (None, False)), False)
        self.assertEqual(errors[-1].server_error_code, 1094)
        self.assertTrue(errors[-1].guard_markers)
        self.assertIn("Unknown thread id", job.cancel_error)
        self.assertIn("could not be confirmed", job.events[-1]["text"])
        # The identity the tool's own session printed: the session ended.
        self.assertIs(job._kill_query(connection_id, session), True)
        self.assertEqual(errors[-1].server_error_code, 1094)
        self.assertEqual(job.cancel_error, "")
        self.assertEqual(job.events[-1]["text"], lc.SESSION_ALREADY_ENDED)

    def test_lifecycle_kill_query_on_another_servers_identity_kills_nothing(self):
        lc, job, server, connection, tool, errors = self._lifecycle()
        thread, outcome, connection_id, session = self._start_sleep(lc, job, connection, tool)
        try:
            wrong = dict(session[0]["identity"])
            if self.IS_MARIADB:
                wrong["server_id"] = str(int(wrong["server_id"]) + 1)
            else:
                wrong["server_uuid"] = str(uuid.uuid4())
            self.assertIs(job._kill_query(connection_id, ({"engine": server["engine"], "identity": wrong}, False)),
                          False)
            self.assertEqual(errors[-1].server_error_code, 1242)
            self.assertEqual(errors[-1].guard_markers, ())
            self.assertEqual(job.cancel_error, lc.KILL_OTHER_SERVER)
            time.sleep(1)
            self.assertTrue(thread.is_alive())
            self.assertTrue(self._sleeping(connection_id))
        finally:
            self.assertIs(job._kill_query(connection_id, session), True)
            thread.join(25)
        self._assert_interrupted(outcome)

    def test_lifecycle_mysql_shell_marker_carries_its_main_sessions_identity(self):
        if self.IS_MARIADB:
            self.skipTest("MySQL Shell is offered for MySQL servers only")
        lc, job, server, connection, tool, errors = self._lifecycle()
        shell = lc._tool(lc.detect_tools(), "mysqlsh")
        if not shell.get("available"):
            self.skipTest("MySQL Shell is not installed")
        outcome = {}

        def run():
            try:
                outcome["stdout"] = lc._invoke(job, dict(shell, name="mysqlsh"), connection, ["--py"],
                                               lc._shell_script(job, 'session.run_sql("SELECT SLEEP(30)")'))[0]
            except Exception as exc:  # pragma: no cover - reported below
                outcome["error"] = exc
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and not job.seen and thread.is_alive():
            time.sleep(0.05)
        self.assertTrue(job.seen, outcome)
        connection_id, session = job.seen[-1]
        self.assertEqual(session, (self._expected_session(server), True))
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not self._sleeping(connection_id):
            time.sleep(0.2)
        self.assertTrue(self._sleeping(connection_id))
        self.assertIs(job._kill_query(), True)
        thread.join(30)
        self.assertFalse(thread.is_alive())
        self.assertIs(job._kill_query(connection_id, session), True)
        self.assertEqual(job.events[-1]["text"], lc.SHELL_SESSION_ALREADY_ENDED)


# ---------------------------------------------------------------------------
# Concrete server classes
# ---------------------------------------------------------------------------

@_live_switches.maybe_skip(_HAVE_DOCKER)
class TestLiveMySQL84(BaseLiveServerTest):
    # Pinned to the same image tag as scripts/ga-matrix.sh.
    IMAGE = "mysql:8.4.11"
    IS_MARIADB = False
    # mysql_native_password is NOT loaded by default on MySQL 8.4 — enable
    # it via mysqld startup args so we can test a native-password user.
    MYSQLD_ARGS = ("--mysql-native-password=ON",)

    def test_fresh_sha2_auth_without_tls_does_not_fetch_a_server_key(self):
        # A distinct account has no cached successful authentication that
        # could hide the full-authentication requirement.
        self._exec_root_sql("CREATE USER 'fresh_sha2'@'%' IDENTIFIED BY 'throwaway-sha2';")
        try:
            with MySQLConnection(host="127.0.0.1", port=self.port,
                                 user="fresh_sha2", password="throwaway-sha2",
                                 ssl_mode="DISABLED") as conn:
                with self.assertRaisesRegex(ConnectorError, "[Ss]ecure connection"):
                    conn.run("SELECT 1")
        finally:
            self._exec_root_sql("DROP USER 'fresh_sha2'@'%';")


@_live_switches.maybe_skip(_HAVE_DOCKER)
class TestLiveMariaDB114(BaseLiveServerTest):
    # Pinned to the same image tag as scripts/ga-matrix.sh.
    IMAGE = "mariadb:11.4.13"
    IS_MARIADB = True


# Prevent the abstract base class from being collected by unittest's loader.
del BaseLiveServerTest


if __name__ == "__main__":
    unittest.main()
