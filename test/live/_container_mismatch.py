"""Live scenario, inside the lab network: a line-1 identity mismatch on a real
mysqlsh in Python mode stops before line 2 and is classified as
identity_mismatch the way the product reads it.

Run by test/live/live_shell.py through _container_mismatch.sh, which writes
/tmp/my.cnf from the read-only lab credentials first. The command line, the
per-run guard value and the verdict follow cluster_shell.ShellWriter: Python
mode (find_shell, ShellWriter.argv), MYFLAMES_SHELL_GUARD_OK in the child environment, and
"nothing was sent" only for a self-exited nonzero run whose stdout lacks both
the per-run value and the MYFLAMES_GUARD_OK: prefix and whose stderr holds one
line-1 guard traceback (cluster_shell._is_guard_mismatch).
"""
import os
import secrets
import subprocess
import sys
import uuid

sys.path.insert(0, "/src")
from myflames import cluster_shell, lifecycle  # noqa: E402


def sql(q):
    return subprocess.run(["mysql", "--defaults-file=/tmp/my.cnf", "-N", "-B", "-e", q],
                          capture_output=True, text=True, check=True).stdout.strip()


server_uuid, group = sql("SELECT @@global.server_uuid, @@global.group_replication_group_name").split("\t")
cases = {
    "right identities": {"server_uuid": server_uuid, "adminapi": {"kind": "cluster", "group_name": group}},
    "wrong group name": {"server_uuid": server_uuid, "adminapi": {"kind": "cluster", "group_name": str(uuid.uuid4())}},
    "wrong server uuid": {"server_uuid": str(uuid.uuid4()), "adminapi": {"kind": "cluster", "group_name": group}},
}
# The Shell the product would pick (client inventory, version probe) and the
# command line ShellWriter.run_write builds from it, Python mode enforced.
shell = cluster_shell.find_shell(refresh=True)
assert shell and shell.get("path"), "the product found no MySQL Shell in the runner"
argv = cluster_shell.ShellWriter.argv(type("_Writer", (), {"_shell": shell})(),
                                      [shell["path"], "--defaults-file=/tmp/my.cnf"])
lifecycle._require_shell_python_mode(argv)
print("shell %s argv %s" % (shell.get("version"), " ".join(argv[1:])))
for name, identity in cases.items():
    line1 = cluster_shell.target_session_guard(identity)
    assert len(line1) == 1, line1
    script = line1[0] + '\nprint("LINE2-RAN")\n'
    token = cluster_shell._GUARD_OK_PREFIX + secrets.token_hex(16)
    env = dict(os.environ, **{cluster_shell.GUARD_OK_ENV: token})
    p = subprocess.run(argv, input=script, capture_output=True, text=True, env=env)
    ran2 = "LINE2-RAN" in p.stdout
    guard_ok = token in p.stdout
    prefix_seen = cluster_shell._GUARD_OK_PREFIX in p.stdout
    line = cluster_shell.error_text(p.stderr, "") if p.returncode else None
    if p.returncode > 0 and not prefix_seen and cluster_shell._is_guard_mismatch(p.stderr):
        verdict = "identity_mismatch"
    elif p.returncode == 0 and guard_ok:
        verdict = "clean"
    else:
        verdict = "other"
    print("%-17s rc=%d line2_ran=%s verdict=%r guard_ok=%s error=%r" % (
        name, p.returncode, ran2, verdict, guard_ok, (line or "")[:160]))
