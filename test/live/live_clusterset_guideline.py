"""Live suite: ClusterSet Routing Guideline and routing-option guard (K12).

Runs against the throwaway ClusterSet lab (``scripts/clusterset-matrix.sh up``)
using runner containers on ``mf-cs-net`` with this checkout mounted read-only
(like ``test/live/live_shell.py`` and ``scripts/clusterset-live.py``).

Because ``scripts/clusterset-matrix.sh`` ships MySQL Router 8.4 by default (which
does not support Routing Guidelines, Shell Error 51800), ``setUpClass``
temporarily swaps in a MySQL Router 9.7 container (``mf-mysql-router:9.7``
built from ``mysql:9.7.2``) to create and activate a Routing Guideline on
metadata 2.4.0, then restores ``mf-cs-router`` in ``tearDownClass``.

Covers:
1. Plan ``set_primary_cluster:csb`` through ``/api/live/cluster/plan`` with an
   active Routing Guideline, then mutate out-of-band:
   - a guideline route (``rg.set_route_option``),
   - a guideline destination (``rg.set_destination_option``),
   - ``unreachable_quorum_allowed_traffic`` on ClusterSet defaults and on
     ``csa`` (``v2_clusters.router_options``),
   - a Router row's options (``v2_routers.options``),
   and verify both that ``/api/live/cluster/action`` refuses with nothing sent
   and that ``ShellWriter`` executing the real line-1 ``_ROUTING_GUARD_CODE``
   inside MySQL Shell 9.7 and 8.4 refuses with ``outcome == "identity_mismatch"``
   before line 2 runs.
2. Confirm an unchanged plan runs cleanly (``status == "done"``,
   ``outcome_class == "verified"``) on both MySQL Shell 8.4 and 9.x.
3. When ``mf-cs-runner-8032`` is available, confirm MySQL Shell 8.0.32 refuses
   cleanly before send on the MySQL 8.4 ClusterSet.

Run: ``scripts/live-tests.sh clusterset`` (or ``MYFLAMES_LIVE_LABS=1`` with
``scripts/clusterset-matrix.sh up`` already running).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _lab import REPO, _passwords_from, redact, require_live, wait_for  # noqa: E402


NETWORK = "mf-cs-net"
RUNNER_9 = os.environ.get("CLUSTERSET_RUNNER_9", "mf-cs-runner")
RUNNER_84 = os.environ.get("CLUSTERSET_RUNNER_84", "myflames-lab-runner:8.4")
RUNNER_8032 = os.environ.get("CLUSTERSET_RUNNER_8032", "mf-cs-runner-8032")
ROUTER_9_IMAGE = "mf-mysql-router:9.7"
ROUTER_9_CONTAINER = "mf-cs-router-rg"
ROUTER_9_NAME = ROUTER_9_CONTAINER + "::"
GUIDELINE_NAME = "rg_live"
ORIG_DEST_MATCH = (
    "$.server.memberRole = SECONDARY AND "
    "($.server.clusterRole = PRIMARY OR $.server.clusterRole = UNDEFINED)"
)
MUTATED_DEST_MATCH = "$.server.memberRole = SECONDARY AND $.server.clusterRole = PRIMARY"


def setUpModule():
    require_live()


def _clusterset_lab_dir():
    return os.environ.get("CLUSTERSET_LAB") or os.path.join(REPO, "local", "clusterset-matrix")


def _clusterset_creds_path():
    return os.environ.get("CREDS_FILE") or os.path.join(_clusterset_lab_dir(), "credentials.env")


def _load_creds(path):
    values = {}
    with open(path, encoding="utf-8") as handle:
        for raw in handle:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            values[key.strip()] = val.strip().strip("'\"")
    if not values.get("MF_ADMIN_PASSWORD"):
        raise ValueError("MF_ADMIN_PASSWORD missing in %s" % path)
    return values


def _redact_all(text, secrets):
    out = redact(text)
    for secret in sorted(set(s for s in secrets if s), key=len, reverse=True):
        out = out.replace(secret, "[redacted]")
    return out


def _docker(*args, input_text=None, timeout=600):
    proc = subprocess.run(
        ["docker"] + list(args),
        input=input_text,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        universal_newlines=True,
        timeout=timeout,
    )
    return proc.returncode, proc.stdout or ""


def _container_exists(name):
    code, out = _docker("ps", "-a", "--format", "{{.Names}}")
    return code == 0 and name in out.splitlines()


def _container_running(name):
    code, out = _docker("ps", "--format", "{{.Names}}")
    return code == 0 and name in out.splitlines()


def _image_exists(name):
    code, _ = _docker("image", "inspect", name)
    return code == 0


def _ensure_router_9_image(secrets):
    if _image_exists(ROUTER_9_IMAGE):
        return
    dockerfile = "FROM mysql:9.7.2\nRUN microdnf -y install mysql-router-community && microdnf clean all\n"
    proc = subprocess.run(
        ["docker", "build", "-q", "-t", ROUTER_9_IMAGE, "-"],
        input=dockerfile,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        universal_newlines=True,
        timeout=900,
    )
    if proc.returncode != 0:
        env = dict(os.environ, DOCKER_BUILDKIT="0")
        proc = subprocess.run(
            ["docker", "build", "-q", "-t", ROUTER_9_IMAGE, "-"],
            input=dockerfile,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            timeout=900,
            env=env,
        )
    if proc.returncode != 0:
        raise unittest.SkipTest("cannot build %s: %s" % (ROUTER_9_IMAGE, _redact_all(proc.stdout, secrets)[-400:]))


_IPC_INSIDE_SCRIPT = r"""
import json
import os
import sys
import tempfile
import time
import types
import uuid

sys.path.insert(0, "/work")
home = tempfile.mkdtemp(prefix="mf-k12-live-")
os.chmod(home, 0o700)
os.environ["HOME"] = home
os.environ["USERPROFILE"] = home
os.environ["MYFLAMES_SECRET_BACKEND"] = "vault"

from myflames import cluster_shell, dbops, ui
from myflames.connector import MySQLConnection
from myflames.live import connection_options
from myflames.reviewed_writes import Refusal
from myflames.workspace_store import ENDPOINT_FIELDS, WorkspaceStore

ipc = sys.argv[1]
with open(os.path.join(ipc, "spec.json"), encoding="utf-8") as handle:
    spec = json.load(handle)

pw = os.environ["MF_ADMIN_PASSWORD"]
user = os.environ.get("MF_ADMIN_USER") or "mf_admin"

store = WorkspaceStore()
ws = types.SimpleNamespace(store=store)
GROUP = "ClusterSet live lab"
for node in ("a1", "a2", "b1", "b2", "c1"):
    host = "mf-cs-" + node
    store.save(
        "profile",
        {
            "name": host,
            "host": host,
            "port": 3306,
            "user": user,
            "group": GROUP,
            "type": "development",
            "ssl_mode": "PREFERRED",
        },
        host,
        password=pw,
        remember=True,
    )


def conn_for_node(node):
    profile = store.get("profile", "mf-cs-" + node)
    value = {k: profile[k] for k in ENDPOINT_FIELDS if profile.get(k) not in (None, "")}
    value.update(profile_id=profile["id"], group_name=GROUP)
    return value


def clean(value):
    if isinstance(value, dict):
        return {
            k: "[redacted]" if str(k).lower() in ("password", "review_token", "secret", "token") else clean(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if isinstance(value, str):
        return value.replace(pw, "[redacted]")
    return value


source = spec["source"]
action = spec["action"]
parameters = spec.get("parameters") or {}
active = conn_for_node(source)
report = ui.api_response("/api/live/cluster", {"connection": active}, ws)
plan = ui.api_response(
    "/api/live/cluster/plan",
    {"connection": active, "action": action, "parameters": parameters},
    ws,
)

if spec.get("wait_mutation"):
    with open(os.path.join(ipc, "planned.json"), "w", encoding="utf-8") as handle:
        routing = ((plan.get("expect") or {}).get("server_identity") or {}).get("adminapi", {}).get("routing") or {}
        json.dump(
            {
                "metadata_version": (report.get("metadata") or {}).get("schema_version"),
                "has_routing": bool(routing),
                "guidelines": routing.get("guidelines") or {},
                "routers": routing.get("routers") or [],
                "clusters": routing.get("clusters") or {},
                "defaults": routing.get("defaults") or {},
                "guideline_attributes": routing.get("guideline_attributes"),
            },
            handle,
        )
    deadline = time.monotonic() + 120.0
    go_path = os.path.join(ipc, "mutated.flag")
    while not os.path.exists(go_path):
        if time.monotonic() >= deadline:
            raise TimeoutError("Timed out waiting for host mutation signal")
        time.sleep(0.05)

mode = spec["mode"]
sh = cluster_shell.find_shell(refresh=True)
if mode == "api":
    reviewed = dict(plan)
    token = reviewed.pop("review_token")
    apply_req = {
        "connection": active,
        "action": action,
        "parameters": parameters,
        "plan": reviewed,
        "review_token": token,
        "confirmed": True,
        "typed": plan.get("typed_guard"),
        "progress_id": uuid.uuid4().hex,
    }
    before_audit = {r["id"] for r in dbops.audit_report(store)["records"]}
    result = ui.api_response("/api/live/cluster/action", apply_req, ws)
    after_audit = [r for r in dbops.audit_report(store)["records"] if r["id"] not in before_audit]
    after_report = ui.api_response("/api/live/cluster", {"connection": active}, ws)
    print(
        "K12_RESULT="
        + json.dumps(
            clean(
                {
                    "mode": "api",
                    "shell_version": (sh or {}).get("version"),
                    "metadata_version": (report.get("metadata") or {}).get("schema_version"),
                    "plan_statements": plan["statements"],
                    "result": result,
                    "audit_count": len(after_audit),
                    "audit_status": after_audit[0]["status"] if after_audit else None,
                    "primary_after": (after_report.get("clusterset") or {}).get("primary_cluster"),
                }
            ),
            ensure_ascii=True,
        ),
        flush=True,
    )
elif mode == "shell_guard":
    line1 = cluster_shell.target_session_guard(plan["expect"]["server_identity"])[0]
    script = line1 + "\n" + plan["statements"][0]
    opts = connection_options(dict(active, password=pw))
    caught = None
    with MySQLConnection(**opts) as conn:
        writer = cluster_shell.ShellWriter(conn, sh)
        try:
            writer.run_write(script, timeout=120)
        except Refusal as exc:
            caught = {
                "type": type(exc).__name__,
                "outcome": exc.outcome,
                "guard_sent": getattr(exc, "guard_sent", None),
                "message": str(exc),
                "stderr": str(writer.stderr),
                "stdout": str(writer.stdout),
            }
    after_report = ui.api_response("/api/live/cluster", {"connection": active}, ws)
    print(
        "K12_RESULT="
        + json.dumps(
            clean(
                {
                    "mode": "shell_guard",
                    "shell_version": (sh or {}).get("version"),
                    "metadata_version": (report.get("metadata") or {}).get("schema_version"),
                    "caught": caught,
                    "primary_after": (after_report.get("clusterset") or {}).get("primary_cluster"),
                }
            ),
            ensure_ascii=True,
        ),
        flush=True,
    )
else:
    raise ValueError("Unknown mode: " + mode)
"""


class ClusterSetGuidelineLiveTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        require_live()
        creds_path = _clusterset_creds_path()
        if not os.path.isfile(creds_path):
            raise unittest.SkipTest(
                "ClusterSet lab is not up (run: scripts/clusterset-matrix.sh up): missing %s" % creds_path
            )
        cls.creds_path = creds_path
        try:
            cls.creds = _load_creds(creds_path)
        except (OSError, ValueError) as exc:
            raise unittest.SkipTest("ClusterSet credentials unavailable: %s" % exc)
        cls.secrets = list(_passwords_from(creds_path)) + [
            cls.creds.get("MF_ADMIN_PASSWORD"),
            cls.creds.get("ROOT_PASSWORD"),
            cls.creds.get("MF_READ_PASSWORD"),
        ]
        if not _container_running("mf-cs-a1"):
            raise unittest.SkipTest("ClusterSet container mf-cs-a1 is not running (run: scripts/clusterset-matrix.sh up)")
        for runner in (RUNNER_9, RUNNER_84):
            if not _image_exists(runner):
                raise unittest.SkipTest("Required MySQL Shell runner image missing: %s" % runner)

        cls.swapped_router = False
        cls.created_guideline = False

        _ensure_router_9_image(cls.secrets)
        cls._setup_guideline_router()

    @classmethod
    def tearDownClass(cls):
        errors = []
        try:
            cls._teardown_guideline_router()
        except Exception as exc:  # noqa: BLE001
            errors.append(_redact_all(str(exc), cls.secrets))
        if errors:
            raise AssertionError("tearDownClass failed: " + "; ".join(errors))

    @classmethod
    def _runner_py(cls, script, runner_image=RUNNER_9, db_user="mf_admin", db_host="mf-cs-a1"):
        key = "ROOT_PASSWORD" if db_user == "root" else "MF_ADMIN_PASSWORD"
        shell_cmd = (
            "set -e; umask 077; "
            f"pw=$(sed -n 's/^{key}=//p' /run/creds.env | sed \"s/^['\\\"]//; s/['\\\"]$//\"); "
            f"printf '[client]\\nuser=%s\\npassword=%s\\nhost=%s\\nport=3306\\n' '{db_user}' \"$pw\" '{db_host}' > /tmp/my.cnf; "
            "exec mysqlsh --defaults-file=/tmp/my.cnf --py --no-wizard --quiet-start=2"
        )
        code, out = _docker(
            "run", "-i", "--rm",
            "--network", NETWORK,
            "-v", "%s:/run/creds.env:ro" % cls.creds_path,
            "-e", "LC_ALL=C",
            runner_image,
            "sh", "-c", shell_cmd,
            input_text=script,
        )
        return code, _redact_all(out, cls.secrets)

    @classmethod
    def _setup_guideline_router(cls):
        if _container_exists(ROUTER_9_CONTAINER):
            _docker("rm", "-fv", ROUTER_9_CONTAINER)
        if _container_running("mf-cs-router"):
            _docker("stop", "mf-cs-router")
            cls.swapped_router = True
        cls._runner_py(
            """
cs = dba.get_cluster_set()
c = dba.get_cluster("csa")
routers = cs.list_routers().get("routers") or {}
for name in list(routers):
    if name.startswith("mf-cs-router"):
        c.remove_router_metadata(name)
"""
        )
        code, out = _docker(
            "run", "-d", "--name", ROUTER_9_CONTAINER, "--hostname", ROUTER_9_CONTAINER,
            "--network", NETWORK, "--entrypoint", "sh", ROUTER_9_IMAGE,
            "-c", "until [ -f /tmp/r/mysqlrouter.conf ]; do sleep 1; done; exec mysqlrouter -c /tmp/r/mysqlrouter.conf",
        )
        if code != 0:
            raise AssertionError("could not start Router 9.7: %s" % _redact_all(out, cls.secrets))
        pw = cls.creds["MF_ADMIN_PASSWORD"]
        code, out = _docker(
            "exec", "-i", ROUTER_9_CONTAINER,
            "mysqlrouter", "--bootstrap", "mf_admin@mf-cs-a1:3306",
            "--directory", "/tmp/r", "--conf-bind-address=0.0.0.0",
            "--conf-target-cluster=primary", "--user=mysql", "--force",
            input_text=pw + "\n",
        )
        if code != 0:
            raise AssertionError("Router 9.7 bootstrap failed: %s" % _redact_all(out, cls.secrets))

        def router_checked_in():
            rc, r_out = cls._runner_py(
                "import json; cs = dba.get_cluster_set(); "
                "print('RTRS=' + json.dumps(dict(cs.list_routers().get('routers') or {}), default=lambda v: dict(v.items())))"
            )
            if rc != 0:
                return False
            for line in r_out.splitlines():
                if line.startswith("RTRS="):
                    routers = json.loads(line[5:])
                    info = routers.get(ROUTER_9_NAME) or {}
                    if info.get("supportedRoutingGuidelinesVersion"):
                        return True
            return False

        wait_for(router_checked_in, timeout=30.0, interval=1.0, what="Router 9.7 check-in")

        rc, out = cls._runner_py(
            f"""
cs = dba.get_cluster_set()
names = [r[0] for r in session.run_sql("SELECT name FROM mysql_innodb_cluster_metadata.routing_guidelines").fetch_all()]
if "{GUIDELINE_NAME}" not in names:
    cs.create_routing_guideline("{GUIDELINE_NAME}")
cs.set_routing_option("guideline", "{GUIDELINE_NAME}")
"""
        )
        if rc != 0:
            raise AssertionError("Could not create/activate Routing Guideline: %s" % out)
        cls.created_guideline = True

    @classmethod
    def _teardown_guideline_router(cls):
        if cls.created_guideline:
            cls._runner_py(
                f"""
cs = dba.get_cluster_set()
if cs.status().get("primaryCluster") != "csa":
    cs.set_primary_cluster("csa")
cs.set_routing_option("guideline", None)
cs.set_routing_option("unreachable_quorum_allowed_traffic", None)
dba.get_cluster("csa").set_routing_option("unreachable_quorum_allowed_traffic", None)
routers = cs.list_routers().get("routers") or {{}}
if "{ROUTER_9_NAME}" in routers:
    cs.set_routing_option("{ROUTER_9_NAME}", "read_only_targets", None)
    cs.set_routing_option("{ROUTER_9_NAME}", "unreachable_quorum_allowed_traffic", None)
try:
    cs.remove_routing_guideline("{GUIDELINE_NAME}")
except Exception:
    pass
if "{ROUTER_9_NAME}" in routers:
    dba.get_cluster("csa").remove_router_metadata("{ROUTER_9_NAME}")
"""
            )
        if _container_exists(ROUTER_9_CONTAINER):
            _docker("rm", "-fv", ROUTER_9_CONTAINER)
        if cls.swapped_router and _container_exists("mf-cs-router"):
            _docker("start", "mf-cs-router")
            pw = cls.creds["MF_ADMIN_PASSWORD"]
            _docker(
                "exec", "-i", "mf-cs-router",
                "mysqlrouter", "--bootstrap", "mf_admin@mf-cs-a1:3306",
                "--directory", "/router/run", "--conf-bind-address=0.0.0.0",
                "--conf-target-cluster=primary", "--user=mysql", "--force",
                input_text=pw + "\n",
            )
            _docker("restart", "mf-cs-router")

    def _run_scenario(self, runner_image, spec, mutate_fn=None, restore_fn=None):
        ipc = tempfile.mkdtemp(prefix="mf-k12-ipc-")
        os.chmod(ipc, 0o777)
        try:
            payload = dict(spec, wait_mutation=bool(mutate_fn))
            with open(os.path.join(ipc, "spec.json"), "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
            cname = "mf-cs-k12-%d-%d" % (os.getpid(), int(time.monotonic() * 1000) % 1000000)
            cmd = [
                "docker", "run", "-i", "--rm", "--name", cname,
                "--network", NETWORK,
                "--mount", "type=bind,source=%s,target=/work,readonly" % REPO,
                "--mount", "type=bind,source=%s,target=%s" % (ipc, ipc),
                "-e", "MF_ADMIN_PASSWORD",
                "-e", "MF_ADMIN_USER",
                "-e", "PYTHONDONTWRITEBYTECODE=1",
                "--entrypoint", "python3",
                runner_image, "-", ipc,
            ]
            env = dict(
                os.environ,
                MF_ADMIN_PASSWORD=self.creds["MF_ADMIN_PASSWORD"],
                MF_ADMIN_USER=self.creds.get("MF_ADMIN_USER") or "mf_admin",
            )
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                universal_newlines=True,
                env=env,
            )
            proc.stdin.write(_IPC_INSIDE_SCRIPT)
            proc.stdin.close()
            planned = None
            mutated = False
            try:
                if mutate_fn:
                    planned_path = os.path.join(ipc, "planned.json")
                    deadline = time.monotonic() + 120.0
                    while not os.path.exists(planned_path):
                        if proc.poll() is not None:
                            out = proc.stdout.read()
                            self.fail("runner exited before planning (%s): %s" % (
                                proc.returncode, _redact_all(out, self.secrets)[-2000:]))
                        if time.monotonic() >= deadline:
                            self.fail("timed out waiting for plan inside %s" % runner_image)
                        time.sleep(0.05)
                    with open(planned_path, encoding="utf-8") as handle:
                        planned = json.load(handle)
                    mutate_fn()
                    mutated = True
                    with open(os.path.join(ipc, "mutated.flag"), "w", encoding="utf-8") as handle:
                        handle.write("ok\n")
                out, _ = proc.communicate(timeout=180)
            finally:
                if proc.poll() is None:
                    _docker("rm", "-fv", cname, timeout=30)
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
                if mutated and restore_fn:
                    restore_fn()
            safe_out = _redact_all(out, self.secrets)
            self.assertNotIn(self.creds["MF_ADMIN_PASSWORD"], out, "password leaked in container output")
            self.assertEqual(proc.returncode, 0, "runner %s exited %s:\n%s" % (
                runner_image, proc.returncode, safe_out[-2500:]))
            for line in safe_out.splitlines():
                if line.startswith("K12_RESULT="):
                    return planned, json.loads(line[len("K12_RESULT="):])
            self.fail("missing K12_RESULT in %s output:\n%s" % (runner_image, safe_out[-2000:]))
        finally:
            shutil.rmtree(ipc, ignore_errors=True)

    def _apply_shell(self, script):
        code, out = self._runner_py(script, runner_image=RUNNER_9)
        self.assertEqual(code, 0, "out-of-band ClusterSet Shell mutation failed:\n%s" % out[-2000:])

    def test_01_active_guideline_and_routing_drift_refuses_through_api_and_shell(self):
        mutations = (
            (
                "guideline_route",
                f'cs = dba.get_cluster_set(); cs.get_routing_guideline("{GUIDELINE_NAME}").set_route_option("rw", "enabled", False)',
                f'cs = dba.get_cluster_set(); cs.get_routing_guideline("{GUIDELINE_NAME}").set_route_option("rw", "enabled", True)',
            ),
            (
                "guideline_destination",
                f'cs = dba.get_cluster_set(); cs.get_routing_guideline("{GUIDELINE_NAME}").set_destination_option("PrimaryClusterSecondary", "match", "{MUTATED_DEST_MATCH}")',
                f'cs = dba.get_cluster_set(); cs.get_routing_guideline("{GUIDELINE_NAME}").set_destination_option("PrimaryClusterSecondary", "match", "{ORIG_DEST_MATCH}")',
            ),
            (
                "unreachable_quorum_allowed_traffic",
                'dba.get_cluster("csa").set_routing_option("unreachable_quorum_allowed_traffic", "read")',
                'dba.get_cluster("csa").set_routing_option("unreachable_quorum_allowed_traffic", None)',
            ),
            (
                "router_options",
                f'dba.get_cluster_set().set_routing_option("{ROUTER_9_NAME}", "read_only_targets", "all")',
                f'dba.get_cluster_set().set_routing_option("{ROUTER_9_NAME}", "read_only_targets", None)',
            ),
        )
        for name, mutate_py, restore_py in mutations:
            for runner in (RUNNER_9, RUNNER_84):
                with self.subTest(mutation=name, mode="api", runner=runner):
                    planned, data = self._run_scenario(
                        runner,
                        {
                            "source": "a1",
                            "action": "set_primary_cluster:csb",
                            "parameters": {"timeout": 60},
                            "mode": "api",
                        },
                        mutate_fn=lambda py=mutate_py: self._apply_shell(py),
                        restore_fn=lambda py=restore_py: self._apply_shell(py),
                    )
                    self.assertGreaterEqual(tuple(int(x) for x in planned["metadata_version"].split(".")), (2, 3, 0))
                    self.assertTrue(planned["has_routing"])
                    self.assertTrue(planned["guidelines"], "active guideline SHA-256 hash missing from review")
                    self.assertIsNotNone(planned["guideline_attributes"])
                    result = data["result"]
                    self.assertEqual(result["status"], "refused", result)
                    self.assertEqual(result["outcome_class"], "failed, nothing changed", result)
                    self.assertEqual(result["sent"], [])
                    self.assertEqual(result["not_sent"], data["plan_statements"])
                    self.assertEqual(data["audit_count"], 1)
                    self.assertEqual(data["audit_status"], "refused")
                    self.assertEqual(data["primary_after"], "csa")

            for runner in (RUNNER_9, RUNNER_84):
                with self.subTest(mutation=name, mode="shell_guard", runner=runner):
                    planned, data = self._run_scenario(
                        runner,
                        {
                            "source": "a1",
                            "action": "set_primary_cluster:csb",
                            "parameters": {"timeout": 60},
                            "mode": "shell_guard",
                        },
                        mutate_fn=lambda py=mutate_py: self._apply_shell(py),
                        restore_fn=lambda py=restore_py: self._apply_shell(py),
                    )
                    self.assertTrue(planned["guidelines"])
                    caught = data["caught"]
                    self.assertIsNotNone(caught, "expected ShellWriter Refusal on %s for %s" % (runner, name))
                    self.assertEqual(caught["outcome"], "identity_mismatch", caught)
                    self.assertIs(caught["guard_sent"], True, caught)
                    self.assertIn("MYFLAMES_IDENTITY_MISMATCH", caught["stderr"])
                    self.assertEqual(data["primary_after"], "csa")

    def test_02_unchanged_plan_runs_with_active_guideline(self):
        # Execute switchover to csb with MySQL Shell 8.4, then back to csa with 9.x.
        _, to_csb = self._run_scenario(
            RUNNER_84,
            {
                "source": "a1",
                "action": "set_primary_cluster:csb",
                "parameters": {"timeout": 60},
                "mode": "api",
            },
        )
        self.assertEqual(to_csb["result"]["status"], "done", to_csb)
        self.assertEqual(to_csb["result"]["outcome_class"], "verified", to_csb)
        self.assertEqual(to_csb["primary_after"], "csb")

        _, to_csa = self._run_scenario(
            RUNNER_9,
            {
                "source": "b1",
                "action": "set_primary_cluster:csa",
                "parameters": {"timeout": 60},
                "mode": "api",
            },
        )
        self.assertEqual(to_csa["result"]["status"], "done", to_csa)
        self.assertEqual(to_csa["result"]["outcome_class"], "verified", to_csa)
        self.assertEqual(to_csa["primary_after"], "csa")

    def test_03_shell_8032_refuses_clusterset_on_mysql_84(self):
        if not _image_exists(RUNNER_8032):
            self.skipTest("optional Shell 8.0.32 runner %s is absent" % RUNNER_8032)
        _, data = self._run_scenario(
            RUNNER_8032,
            {
                "source": "a1",
                "action": "check_clusterset",
                "parameters": {},
                "mode": "api",
            },
        )
        result = data["result"]
        self.assertEqual(data["shell_version"], "8.0.32")
        self.assertEqual(result["status"], "refused", result)
        self.assertEqual(result["outcome_class"], "failed, nothing changed", result)
        self.assertEqual(result["not_sent"], data["plan_statements"])
        self.assertIn("Unsupported server version", result["message"])


if __name__ == "__main__":
    unittest.main()
