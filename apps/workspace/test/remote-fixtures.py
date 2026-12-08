"""Write the remote-service-1.0 reports the Remote management browser suite
replays (remote-service.mjs).

Every file is computed by the real backend (myflames/remote_service.py) over
the Ubuntu 24.04 systemd 255 lab outputs recorded in test/test_remote_service.py
(MySQL 8.0.46 mysql.service and MariaDB 10.11.14 mariadb.service with aliases),
with replayed SQL, SSH and SFTP seams. Never written by hand. ``read_at``,
profile ID and SSH ID are fixed so the output is deterministic across runs.

Run from the repository root after the backend changes its output:
    HOME=$(mktemp -d) MYFLAMES_SECRET_BACKEND=vault python3 apps/workspace/test/remote-fixtures.py
"""
import datetime
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "test"))

from myflames import galera_host, remote_service, sftp, ssh_connections  # noqa: E402
from myflames.workspace_store import WorkspaceStore  # noqa: E402
from test_chart_data import validate as validate_schema  # noqa: E402
import test_remote_service as trs  # noqa: E402

OUT = Path(__file__).resolve().parent / "fixtures"
SCHEMA = json.loads((ROOT / "docs" / "schemas" / "remote-service-1.0.json").read_text(encoding="utf-8"))

PROFILE_ID = "p-db1"
SSH_ID = "11111111111111111111111111111111"
# 100 s after the lab units' ExecMainStartTimestamp=@1796587163 (matches SQL UNIX_TIMESTAMP() 1796587263).
READ_AT = datetime.datetime.fromtimestamp(1796587263, datetime.timezone.utc).isoformat()

MYSQL_IDENTITY = [["/var/lib/mysql/db1.pid", "db1.internal", "1796587263", "8.0.46"]]
MARIADB_IDENTITY = [["/run/mysqld/mysqld.pid", "db1.internal", "1796587263", "10.11.14-MariaDB"]]
UPTIME_100 = [["Uptime", "100"]]


def _reply(exit_code, output, outcome=None):
    return {
        "exit_code": exit_code,
        "output": output,
        "truncated": False,
        "outcome": outcome if outcome is not None else ("ok" if exit_code == 0 else "error"),
        "reason": None,
    }


def _new_store(temp_dir):
    store = WorkspaceStore(Path(temp_dir) / "private" / "workspace.sqlite3")
    store.save("profile", {"name": "db1-prod", "host": "db1.example", "port": 3306, "user": "reader"}, PROFILE_ID)
    with mock.patch.object(ssh_connections.secrets, "token_hex", return_value=SSH_ID):
        ssh = ssh_connections.save(
            store,
            {"connection": {"name": "db1-host", "host": "db1.example", "user": "operator", "auth": "agent"}},
        )["connection"]
    assert ssh["id"] == SSH_ID
    return store


def _read_case(conn, host_replies=(), files=None, link=True, unit=None, invalidate=False):
    with tempfile.TemporaryDirectory(prefix="myflames-remote-fixtures-") as temp_dir:
        store = _new_store(temp_dir)
        if link:
            store.remote_access_save(PROFILE_ID, {"ssh_connection_id": SSH_ID, "unit": unit}, expect_revision=None)
        if invalidate:
            store.save(
                "profile",
                {"name": "db1-prod", "host": "db1-moved.example", "port": 3306, "user": "reader"},
                PROFILE_ID,
            )
        replies = list(host_replies)
        reads = []

        def fake_run(argv, record, secret, timeout_s, **kwargs):
            assert kwargs.get("read_only") is True, argv
            galera_host._command(argv, read_only=True)
            assert replies, "Unexpected host command: %r" % (argv,)
            return replies.pop(0)

        with mock.patch.object(galera_host, "run", side_effect=fake_run), \
                mock.patch.object(sftp, "SftpSession", side_effect=lambda **kwargs: trs.FakeSftp(files or {}, reads)):
            report = remote_service.read_service(store, PROFILE_ID, conn)
        assert not replies, "Unconsumed host replies: %r" % (replies,)
        report["read_at"] = READ_AT
        validate_schema(report, SCHEMA)
        serialized = json.dumps(report, indent=1, ensure_ascii=False)
        for prefix in (temp_dir, os.path.realpath(temp_dir)):
            assert prefix not in serialized, "Temporary path leaked into fixture: %s" % prefix
        return report, serialized


def _write(slug, report, serialized):
    path = OUT / ("remote-service-%s.json" % slug)
    path.write_text(serialized + "\n", encoding="utf-8")
    print("%s  state=%s unit=%s proof=%s sudo=%s" % (
        path.name, report["state"], report["unit"], report["proof"]["status"], report["sudo"]["status"]))


def main():
    mysql_show_ok = _reply(0, trs.MYSQL_LAB_SHOW)
    mariadb_show_ok = _reply(0, trs.MARIADB_LAB_SHOW)
    sudo_mysql_ok = _reply(0, trs.SUDO_1915_OPS_MYSQL)
    sudo_mariadb_ok = _reply(0, trs.SUDO_1915_OPS_MARIADB)
    sudo_mariadb_195_step1 = _reply(0, "/usr/bin/systemctl restart mariadb.service\n")
    sudo_mariadb_195_step2 = _reply(0, trs.SUDO_PROBES_OLD["1.9.5p2"]["ops"][1].replace("mysql.service", "mariadb.service"))
    sudo_mysql_1915_denied = _reply(0, trs.SUDO_1915_PW_MYSQL)

    cases = [
        # 1. MySQL 8.0.46: proved via performance_schema THREAD_OS_ID (pid_file skipped), sudo ok.
        (
            "ready-proved",
            dict(
                conn=trs.FakeConn(identity=MYSQL_IDENTITY, uptime=UPTIME_100, main_pid=[["104"]]),
                host_replies=[mysql_show_ok, sudo_mysql_ok],
                files={"/etc/hostname": b"db1\n"},
            ),
            lambda r: r["state"] == "ready" and r["unit"] == "mysql.service"
            and r["proof"]["status"] == "proved" and "performance_schema" in r["proof"]["checks"][0]["detail"]
            and r["sudo"]["status"] == "ok",
        ),
        # 2. MariaDB 10.11.14 (aliases deduplicated to mariadb.service): proved via pid_file, sudo 1.9.5p2 two-step ok.
        (
            "ready-proved-mariadb",
            dict(
                conn=trs.FakeConn(identity=MARIADB_IDENTITY, uptime=UPTIME_100, main_pid=[]),
                host_replies=[mariadb_show_ok, sudo_mariadb_195_step1, sudo_mariadb_195_step2],
                files={"/run/mysqld/mysqld.pid": b"277\n", "/etc/hostname": b"db1\n"},
            ),
            lambda r: r["state"] == "ready" and r["unit"] == "mariadb.service" and len(r["units"]) == 1
            and r["proof"]["status"] == "proved" and "pid_file" in r["proof"]["checks"][0]["detail"]
            and r["sudo"]["status"] == "ok",
        ),
        # 3. Warning: PID unavailable (performance_schema off and pid file unreadable), start_time & hostname match.
        (
            "ready-warning",
            dict(
                conn=trs.FakeConn(identity=MARIADB_IDENTITY, uptime=UPTIME_100, main_pid=[]),
                host_replies=[mariadb_show_ok, sudo_mariadb_ok],
                files={
                    "/run/mysqld/mysqld.pid": sftp.SftpError(
                        "The SSH user cannot read /run/mysqld/mysqld.pid (permission denied). "
                        "Add it to the group that owns the data directory, often mysql, then read again.",
                        code=3,
                        reason="permission",
                    ),
                    "/etc/hostname": b"db1\n",
                },
            ),
            lambda r: r["state"] == "ready" and r["proof"]["status"] == "warning"
            and r["proof"]["checks"][0]["ok"] is None
            and r["proof"]["checks"][1]["ok"] is True
            and r["proof"]["checks"][2]["ok"] is True
            and "Enable performance_schema" in r["proof"]["detail"]
            and r["sudo"]["status"] == "ok",
        ),
        # 3b. Warning: PID and start_time match, but SSH /etc/hostname differs from SQL @@hostname.
        (
            "ready-warning-hostname",
            dict(
                conn=trs.FakeConn(identity=MYSQL_IDENTITY, uptime=UPTIME_100, main_pid=[["104"]]),
                host_replies=[mysql_show_ok, sudo_mysql_ok],
                files={"/etc/hostname": b"other-host\n"},
            ),
            lambda r: r["state"] == "ready" and r["unit"] == "mysql.service"
            and r["proof"]["status"] == "warning"
            and r["proof"]["checks"][0]["ok"] is True
            and r["proof"]["checks"][1]["ok"] is True
            and r["proof"]["checks"][2]["ok"] is False
            and r["proof"]["detail"] == "The process ID and service start time match, but SSH /etc/hostname differs from SQL @@hostname."
            and r["sudo"]["status"] == "ok",
        ),
        # 4. Failed: SQL PID differs from systemd MainPID.
        (
            "ready-failed",
            dict(
                conn=trs.FakeConn(identity=MYSQL_IDENTITY, uptime=UPTIME_100, main_pid=[["999"]]),
                host_replies=[mysql_show_ok, sudo_mysql_ok],
                files={"/etc/hostname": b"db1\n"},
            ),
            lambda r: r["state"] == "ready" and r["proof"]["status"] == "failed"
            and r["proof"]["checks"][0]["ok"] is False
            and "PID 999" in r["proof"]["checks"][0]["detail"]
            and r["sudo"]["status"] == "ok",
        ),
        # 5. Sudo denied (sudo 1.9.15p5 matched a password rule without !authenticate).
        (
            "sudo-denied",
            dict(
                conn=trs.FakeConn(identity=MYSQL_IDENTITY, uptime=UPTIME_100, main_pid=[["104"]]),
                host_replies=[mysql_show_ok, sudo_mysql_1915_denied],
                files={"/etc/hostname": b"db1\n"},
            ),
            lambda r: r["state"] == "ready" and r["proof"]["status"] == "proved"
            and r["sudo"]["status"] == "denied"
            and r["sudo"]["sudoers_line"] is not None,
        ),
        # 6. Sudo missing (not installed on host).
        (
            "sudo-missing",
            dict(
                conn=trs.FakeConn(identity=MARIADB_IDENTITY, uptime=UPTIME_100, main_pid=[]),
                host_replies=[mariadb_show_ok, _reply(127, "sh: 1: sudo: not found\n")],
                files={"/run/mysqld/mysqld.pid": b"277\n", "/etc/hostname": b"db1\n"},
            ),
            lambda r: r["state"] == "ready" and r["unit"] == "mariadb.service"
            and r["proof"]["status"] == "proved"
            and r["sudo"]["status"] == "missing"
            and "not installed" in r["sudo"]["detail"],
        ),
        # 7. No link saved for this profile.
        (
            "no-link",
            dict(conn=trs.FakeConn(), link=False),
            lambda r: r["state"] == "no_link" and r["ssh"] is None and r["revision"] is None,
        ),
        # 8. Saved link invalidated by a database endpoint edit.
        (
            "invalid-link",
            dict(conn=trs.FakeConn(), link=True, unit="mysql.service", invalidate=True),
            lambda r: r["state"] == "invalid_link" and r["revision"] == 1 and r["unit"] == "mysql.service",
        ),
        # 9. SSH error: untrusted host key.
        (
            "ssh-error-host-key-unknown",
            dict(
                conn=trs.FakeConn(identity=MYSQL_IDENTITY, uptime=UPTIME_100, main_pid=[["104"]]),
                host_replies=[_reply(
                    255,
                    "No ED25519 host key is known for db1.example and you have requested strict checking.\n"
                    "Host key verification failed.\n",
                )],
            ),
            lambda r: r["state"] == "ssh_error" and r["ssh"] is not None and r["ssh"]["host_key"] == "unknown",
        ),
        # 10. Non-systemd host.
        (
            "not-systemd",
            dict(
                conn=trs.FakeConn(identity=MYSQL_IDENTITY, uptime=UPTIME_100, main_pid=[["104"]]),
                host_replies=[_reply(127, "sh: 1: systemctl: not found\n")],
            ),
            lambda r: r["state"] == "not_systemd" and r["systemd"] is False,
        ),
    ]

    for slug, kwargs, check in cases:
        report, serialized = _read_case(**kwargs)
        assert check(report), "Fixture %s failed post-condition: %r" % (slug, report)
        _write(slug, report, serialized)


if __name__ == "__main__":
    main()
