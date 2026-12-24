"""Recovery advice against real saved files and explicit outage scenarios.

Saved-state fixtures are unchanged files from the MariaDB 11.8 and PXC 8.4 labs.
Recovery logs include both unchanged real captures and labelled synthetic
transcripts of source-defined messages.
These tests do not contact a database, inspect the user's saved connections,
or execute the shell/SQL commands that the advisor returns for display.
"""

import copy
import json
import shlex
import unittest
from pathlib import Path

from myflames import galera_host, galera_recovery as recovery, remote_service


FIXTURES = Path(__file__).resolve().parent / "fixtures" / "galera_recovery"
HISTORY = "5f09dce9-e401-11f1-8370-8b870225b6fc"
OTHER_HISTORY = "a9ba9617-ea73-11f1-9750-620d7aed1bfb"
NIL = "00000000-0000-0000-0000-000000000000"
MEMBERS = (
    "69fe2da7-e904-11f1-8b3b-825f32877f57",
    "6d9428b7-e904-11f1-9cf7-03d1f6281f63",
    "74e9655a-e904-11f1-8dbf-4382b40438e6",
)


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def grastate(seqno=42, safe=0, uuid=HISTORY):
    return ("# GALERA saved state\nversion: 2.1\nuuid:    %s\n"
            "seqno:   %s\nsafe_to_bootstrap: %s\n" % (uuid, seqno, safe))


def saved_view(local=MEMBERS[0], members=MEMBERS, seq=3, uuid=MEMBERS[0]):
    lines = ["my_uuid: %s" % local, "#vwbeg", "view_id: 3 %s %d" % (uuid, seq),
             "bootstrap: 0"]
    lines.extend("member: %s 0" % member for member in members)
    lines.append("#vwend")
    return "\n".join(lines) + "\n"


def node(name, seqno=100, running=False, **changes):
    result = {"name": name, "running": running,
              "cluster_status": "non-Primary" if running else None,
              "state_uuid": HISTORY, "seqno": seqno, "safe_to_bootstrap": False,
              "source": "sql" if running else "grastate",
              "local_state": "Synced",
              "install": installation(),
              "access": {"sql": running, "ssh": True}}
    result.update(changes)
    return result


def installation(engine="mariadb", **changes):
    result = {"kind": "systemd", "unit": "mariadb.service" if engine == "mariadb" else "mysql@tenant.service",
              "os_user": "dbadmin", "datadir": "/srv/database", "state_dir": "/srv/provider",
              "config": {"wsrep_cluster_address": "gcomm://db-1,db-2,db-3", "wsrep_new_cluster": False,
                         "pc.ignore_sb": False, "pc.ignore_quorum": False,
                         "defaults_file": "/etc/database.cnf", "bootstrap_matches": True,
                         "bootstrap_unit": "mysql@bootstrap.service" if engine == "mysql" else None}}
    result.update(changes)
    if engine == "mysql" and isinstance(result.get("config"), dict):
        result["config"].setdefault("bootstrap_enabled", False)
        helper_identity = {key: result[key] for key in ("datadir", "state_dir", "os_user")}
        result["config"].setdefault("systemd_helpers", {
            "unit": result["unit"], "pre_start": copy.deepcopy(helper_identity),
            "recovery": copy.deepcopy(helper_identity)})
    return result


def capture(program="mariadbd", **changes):
    result = {"id": "recovery-1", "program": program, "complete": True, "exit_code": 0}
    result.update(changes)
    return result


def recovery_log(position, program="mariadbd"):
    # Synthetic excerpts with the exact engine message formats, not live runs.
    if program == "mariadbd":
        return ("2026-11-27 12:00:00 0 [Note] Starting MariaDB 11.8.9 source revision abc "
                "server_uid xyz as process 42\n"
                "2026-11-27 12:00:01 0 [Note] WSREP: Recovered position: %s\n" % position)
    return ("2026-11-27T12:00:00Z 0 [System] [MY-010116] [Server] /usr/sbin/mysqld "
            "(mysqld 8.4.11-11.1) starting as process 42\n"
            "2026-11-27T12:00:01Z 0 [Note] [MY-000000] [WSREP] Recovered position: %s\n" % position)


def outage_with_views():
    return [node("db-%d" % (index + 1), seqno=100 + index,
                 gvwstate=recovery.parse_gvwstate(saved_view(local=uuid)), install=installation())
            for index, uuid in enumerate(MEMBERS)]


def rows_by_name(report):
    return {row["name"]: row for row in report["nodes"]}


def command_strings(commands):
    return [command["command"] for command in commands if command["command"] is not None]


def bootstrap_commands(commands):
    return [item for item in commands if item["command"] and (
        "--wsrep-new-cluster" in item["command"] or item["command"] == "galera_new_cluster"
        or item["command"].startswith("systemctl start mysql@bootstrap.service")
        or "pc.bootstrap=YES" in item["command"])]


def needs_text(commands):
    return " ".join(item["needs"] for item in commands if item.get("needs"))


class SavedStateTests(unittest.TestCase):
    def test_terminated_fields_can_be_reordered_without_changing_provider_values(self):
        lines = grastate(seqno=125, safe=1).splitlines()
        self.assertEqual(recovery.parse_grastate("\n".join(reversed(lines)) + "\n"),
                         recovery.parse_grastate(grastate(seqno=125, safe=1)))

    def test_real_saved_lab_files_keep_unknown_seqno(self):
        for prefix, uuid in (("mf-galera-1", HISTORY), ("mf-pxc-1", OTHER_HISTORY),
                             ("real/mariadb-11.8-crash", HISTORY),
                             ("real/pxc-8.4-killed", OTHER_HISTORY)):
            with self.subTest(engine=prefix):
                actual = recovery.parse_grastate(fixture(prefix + "-grastate.dat"))
                self.assertEqual(actual, {"version": "2.1", "uuid": uuid, "seqno": -1,
                                          "safe_to_bootstrap": False, "problems": []})

    def test_clean_shutdown_and_zero_are_known_positions(self):
        for seqno in (0, 42, (1 << 63) - 1):
            with self.subTest(seqno=seqno):
                actual = recovery.parse_grastate(grastate(seqno=seqno, safe=1))
                self.assertEqual(actual["seqno"], seqno)
                self.assertIs(actual["safe_to_bootstrap"], True)
                self.assertEqual(actual["problems"], [])

    def test_crash_unknown_history_is_preserved_without_guessing(self):
        actual = recovery.parse_grastate(grastate(seqno=-1, uuid=NIL))
        self.assertEqual(actual["uuid"], NIL)
        self.assertEqual(actual["seqno"], -1)
        self.assertEqual(actual["problems"], [])
        report = recovery.rank([node("crashed", seqno=actual["seqno"], state_uuid=actual["uuid"])])
        self.assertEqual(report["decision"], "refuse")

    def test_padding_comments_crlf_and_uuid_case(self):
        text = ("# captured file\n" + grastate(uuid=HISTORY.upper()) + "      ").replace("\n", "\r\n")
        actual = recovery.parse_grastate(text)
        self.assertEqual(actual["uuid"], HISTORY)
        self.assertEqual(actual["problems"], [])

    def test_malformed_files_never_return_partial_values(self):
        good = grastate()
        bad = ["", "# GALERA saved state\n", good.replace("safe_to_bootstrap: 0\n", ""),
               good.replace("uuid:    " + HISTORY, "uuid:    incomplete"),
               good.replace("seqno:   42", "seqno:   -2"),
               good.replace("seqno:   42", "seqno:   42oops"),
               good.replace("seqno:   42", "seqno:   9223372036854775808"),
               good.replace("safe_to_bootstrap: 0", "safe_to_bootstrap: true"),
               good.replace("version: 2.1", "version: 9.9"),
               good + "safe_to_bootstrap: 1\n", good + "unexpected: 123\n",
               good + "\x00", None, b"version: 2.1", "x" * (1024 * 1024 + 1)]
        for text in bad:
            with self.subTest(text=repr(text)[:100]):
                actual = recovery.parse_grastate(text)
                self.assertTrue(actual["problems"])
                for key in ("version", "uuid", "seqno", "safe_to_bootstrap"):
                    self.assertIsNone(actual[key])


class SavedViewTests(unittest.TestCase):
    def test_provider_token_boundaries_cannot_be_fabricated(self):
        for key in ("my_uuid", "view_id", "bootstrap", "member"):
            text = saved_view().replace(key + ": ", key + ":")
            with self.subTest(key=key):
                self.assertTrue(recovery.parse_gvwstate(text)["problems"])
        for text in (saved_view().replace("\n", "\u2028"), saved_view().replace("\n", "\r"),
                     saved_view().replace("my_uuid: ", "my_uuid:\u00a0")):
            self.assertTrue(recovery.parse_gvwstate(text)["problems"])

    def test_unterminated_view_end_is_read_by_the_provider(self):
        self.assertEqual(recovery.parse_gvwstate(saved_view().rstrip("\n"))["problems"], [])

    def test_real_lab_primary_views(self):
        pxc_representative = "bbac58e9-ea73-11f1-88c3-f7d308ec1f22"
        expected = (("mf-galera-1", MEMBERS[0], MEMBERS[0], 3),
                    ("mf-pxc-1", pxc_representative, pxc_representative, 3),
                    ("real/mariadb-11.8-crash", MEMBERS[2], MEMBERS[0], 5),
                    ("real/pxc-8.4-killed", "d574c6c6-ea73-11f1-9fc7-825112d0cad1", pxc_representative, 5))
        for prefix, local, representative, seq in expected:
            with self.subTest(engine=prefix):
                actual = recovery.parse_gvwstate(fixture(prefix + "-gvwstate.dat"))
                self.assertEqual(actual["problems"], [])
                self.assertEqual(actual["my_uuid"], local)
                self.assertEqual(actual["view_id"], {"uuid": representative, "seq": seq})
                self.assertIs(actual["bootstrap"], False)
                self.assertEqual(len(actual["members"]), 3)
                self.assertEqual([item["segment"] for item in actual["members"]], [0, 0, 0])

    def test_segments_and_bootstrap_flag(self):
        text = saved_view().replace("bootstrap: 0", "bootstrap: 1")
        text = text.replace("member: %s 0" % MEMBERS[1], "member: %s 255" % MEMBERS[1])
        actual = recovery.parse_gvwstate(text)
        self.assertEqual(actual["problems"], [])
        self.assertIs(actual["bootstrap"], True)
        self.assertEqual(actual["members"][1]["segment"], 255)

    def test_incarnation_does_not_change_local_membership(self):
        changed = MEMBERS[0].replace("8b3b", "8b3c")
        actual = recovery.parse_gvwstate(saved_view(local=changed))
        self.assertEqual(actual["problems"], [])
        self.assertEqual(actual["my_uuid"], changed)
        self.assertEqual(actual["members"][0]["uuid"], MEMBERS[0])

    def test_saved_representative_must_be_an_exact_member_of_that_view(self):
        for representative in (OTHER_HISTORY, MEMBERS[0].replace("8b3b", "8b3c")):
            with self.subTest(representative=representative):
                actual = recovery.parse_gvwstate(saved_view(uuid=representative))
                self.assertTrue(actual["problems"])
                self.assertIsNone(actual["view_id"])
                self.assertIsNone(actual["my_uuid"])
                self.assertEqual(actual["members"], [])

    def test_truncated_or_invalid_views_never_return_partial_values(self):
        good = saved_view()
        malformed = ["", good.replace("#vwend\n", ""), good.replace("#vwbeg\n", ""),
                     good.replace("view_id: 3", "view_id: 2"),
                     good.replace("bootstrap: 0", "bootstrap: maybe"),
                     good.replace("member: %s 0" % MEMBERS[1], "member: %s -1" % MEMBERS[1]),
                     good.replace("member: %s 0" % MEMBERS[1], "member: %s 256" % MEMBERS[1]),
                     good.replace("my_uuid: " + MEMBERS[0], "my_uuid: " + NIL),
                     good.replace("my_uuid: " + MEMBERS[0], "my_uuid: " + OTHER_HISTORY),
                     good.replace("#vwend", "member: %s 0\n#vwend" % MEMBERS[0]),
                     good.replace("bootstrap: 0", "bootstrap: 0\nbootstrap: 1"),
                     good + "#vwbeg\n#vwend\n", None, good + "\x00"]
        for text in malformed:
            with self.subTest(text=repr(text)[:100]):
                actual = recovery.parse_gvwstate(text)
                self.assertTrue(actual["problems"])
                self.assertIsNone(actual["my_uuid"])
                self.assertIsNone(actual["view_id"])
                self.assertIsNone(actual["bootstrap"])
                self.assertEqual(actual["members"], [])


class RecoveredPositionTests(unittest.TestCase):
    def test_real_mariadb_capture_with_skipped_or_failed_ddl_recovery_is_unusable(self):
        original = fixture("real/mariadb-11.8-wsrep-recover.txt")
        # M/sql/ddl_log.cc:501-508 defines these read/header failure messages.
        # Keep the real capture unchanged on disk; only one message is inserted.
        messages = (
            "DDL_LOG: Wrong header in ./ddl_recovery.log.  Assuming it is an old "
            "recovery file from MariaDB 10.5 or earlier. Skipping DDL recovery",
            "DDL_LOG: Failed to read ddl log file './ddl_recovery.log' during recovery",
        )
        for message in messages:
            for severity in ("Warning", "Note", "ERROR"):
                warning = "2026-11-27 17:54:25 0 [%s] %s\n" % (severity, message)
                for text in (warning + original, original + warning):
                    with self.subTest(message=message, severity=severity, after=text.startswith(original)):
                        self.assertEqual(recovery.parse_recovered_position(text, capture()),
                                         {"uuid": None, "seqno": None, "gtid": None})

    def test_real_completed_recovery_transcripts_preserve_recovered_positions(self):
        for filename, program, history, seqno in (
                ("mariadb-11.8-wsrep-recover.txt", "mariadbd", HISTORY, 153),
                ("pxc-8.4-wsrep-recover.txt", "mysqld", OTHER_HISTORY, 35)):
            with self.subTest(program=program):
                text = fixture("real/" + filename)
                self.assertIn("Skipping buffer pool dump/restore during wsrep recovery.", text)
                self.assertEqual(recovery.parse_recovered_position(text, capture(program)),
                                 {"uuid": history, "seqno": seqno, "gtid": None})

    def test_real_capture_still_needs_one_position_success_and_complete_metadata(self):
        for filename, program, marker in (
                ("mariadb-11.8-wsrep-recover.txt", "mariadbd", "WSREP: Recovered position:"),
                ("pxc-8.4-wsrep-recover.txt", "mysqld", "[WSREP] Recovered position:")):
            text = fixture("real/" + filename)
            without_position = "\n".join(line for line in text.splitlines() if marker not in line)
            distinct_position = text + marker + " " + HISTORY + ":999\n"
            with self.subTest(program=program):
                for bad in (without_position, distinct_position,
                            text + "[ERROR] InnoDB: recovery failed\n"):
                    self.assertIsNone(recovery.parse_recovered_position(bad, capture(program))["seqno"])
                for metadata in (capture(program, exit_code=1), capture(program, complete=False)):
                    self.assertIsNone(recovery.parse_recovered_position(text, metadata)["seqno"])
        self.assertIsNone(recovery.parse_recovered_position("", capture("galera_recovery"))["seqno"])

    def test_benign_warning_words_do_not_reject_a_completed_attempt(self):
        for program in ("mariadbd", "mysqld"):
            original = recovery_log(HISTORY + ":5", program)
            warning = ("2026-11-27 12:00:00 0 [Warning] InnoDB: Failed optional optimization; "
                       "skipping it and continuing.\n" if program == "mariadbd" else
                       "2026-11-27T12:00:00Z 0 [Warning] [MY-011873] [InnoDB] "
                       "Failed optional optimization; skipping it and continuing.\n")
            for text in (warning + original, original + warning):
                with self.subTest(program=program, after=text.startswith(original)):
                    self.assertEqual(recovery.parse_recovered_position(text, capture(program))["seqno"], 5)

    def test_wsrep_optional_warning_is_not_a_position_recovery_failure(self):
        # WSREP_WARN in P/sql/wsrep_mysqld.cc emits this nonfatal message.
        for program, prefix in (("mariadbd", "[Warning] WSREP:"),
                                ("mysqld", "[Warning] [MY-000000] [WSREP]")):
            original = recovery_log(HISTORY + ":5", program)
            warning = prefix + " Failed to get wsrep options\n"
            for text in (warning + original, original + warning):
                with self.subTest(program=program, after=text.startswith(original)):
                    self.assertEqual(recovery.parse_recovered_position(text, capture(program))["seqno"], 5)

    def test_server_errors_and_explicit_skipped_recovery_are_never_benign_warnings(self):
        for program, wsrep in (("mariadbd", "WSREP:"), ("mysqld", "[WSREP]")):
            original = recovery_log(HISTORY + ":5", program)
            for failure in ("[ERROR] " + wsrep + " recovery failed\n",
                            "[Warning] " + wsrep + " Position recovery skipped.\n",
                            "[Warning] " + wsrep + " disabled, skipping position recovery\n"):
                for text in (failure + original, original + failure):
                    with self.subTest(program=program, failure=failure, after=text.startswith(original)):
                        self.assertIsNone(recovery.parse_recovered_position(text, capture(program))["seqno"])

    def test_pxc_binlog_recovery_positions_must_match_recovered_position(self):
        start, recovered = recovery_log(HISTORY + ":35", "mysqld").splitlines()
        before = "[Note] [MY-000000] [WSREP] Before binlog recovery (wsrep position: %s:35)" % HISTORY
        after = "[Note] [MY-000000] [WSREP] After binlog recovery (wsrep position: %s:35)" % HISTORY
        good = "\n".join((start, before, after, recovered)) + "\n"
        self.assertEqual(recovery.parse_recovered_position(good, capture("mysqld"))["seqno"], 35)
        for bad_before, bad_after in ((before.replace(":35", ":34"), after),
                                      (before, after.replace(":35", ":36")),
                                      (before.replace(HISTORY, OTHER_HISTORY), after),
                                      (before, after.replace(HISTORY, OTHER_HISTORY))):
            with self.subTest(before=bad_before, after=bad_after):
                text = "\n".join((start, bad_before, bad_after, recovered)) + "\n"
                self.assertIsNone(recovery.parse_recovered_position(text, capture("mysqld"))["seqno"])

    def test_pxc_checkpoint_pair_must_be_complete_ordered_and_well_formed(self):
        start, recovered = recovery_log(HISTORY + ":35", "mysqld").splitlines()
        before = "[Note] [MY-000000] [WSREP] Before binlog recovery (wsrep position: %s:35)" % HISTORY
        after = "[Note] [MY-000000] [WSREP] After binlog recovery (wsrep position: %s:35)" % HISTORY
        malformed = (before.replace(":35)", ":35junk)"), before.replace(HISTORY, NIL),
                     before.replace(":35)", ":-1)"), before[:-1], before.replace(":35)", ":35,1-2-3)"))
        records = [(after, before), (before, before, after), (before, after, after),
                   (before,), (after,)] + [(bad, after) for bad in malformed]
        for checkpoints in records:
            with self.subTest(checkpoints=checkpoints):
                text = "\n".join((start,) + checkpoints + (recovered,)) + "\n"
                self.assertIsNone(recovery.parse_recovered_position(text, capture("mysqld"))["seqno"])
        self.assertIsNone(recovery.parse_recovered_position(
            "\n".join((start, recovered, before, after)) + "\n", capture("mysqld"))["seqno"])

    def test_source_defined_pxc_cleanup_is_part_of_the_same_completed_attempt(self):
        for version in ("8.0", "8.4"):
            text = fixture("pxc-" + version + "-recovery-synthetic.txt")
            self.assertEqual(recovery.parse_recovered_position(text, capture("mysqld")),
                             {"uuid": HISTORY, "seqno": 125, "gtid": None})
            self.assertIsNone(recovery.parse_recovered_position(text, capture("mysqld", complete=False))["seqno"])
            for tail in ("unknown later output\n", "WSREP: Failed to recover position\n",
                         recovery_log(HISTORY + ":126", "mysqld").splitlines()[0] + "\n"):
                self.assertIsNone(recovery.parse_recovered_position(text + tail, capture("mysqld"))["seqno"])
            incomplete = text[:text.index("[System] [MY-010910]")]
            self.assertIsNone(recovery.parse_recovered_position(incomplete, capture("mysqld"))["seqno"])

    def test_pxc_terminal_records_have_one_unambiguous_order(self):
        shutdown = "[System] [MY-010910] [Server] /usr/sbin/mysqld: Shutdown complete (mysqld 8.4.11)  PXC.\n"
        end = "[System] [MY-015016] [Server] MySQL Server - end.\n"
        for tail in (shutdown + end + shutdown, end + shutdown, shutdown + shutdown, end + end):
            with self.subTest(tail=tail):
                self.assertIsNone(recovery.parse_recovered_position(
                    recovery_log(HISTORY + ":10", "mysqld") + tail, capture("mysqld"))["seqno"])

    def test_pxc_cannot_report_a_mariadb_gtid(self):
        self.assertIsNone(recovery.parse_recovered_position(
            recovery_log(HISTORY + ":10,1-2-3", "mysqld"), capture("mysqld"))["seqno"])

    def test_both_engine_formats_require_a_completed_identified_capture(self):
        for program, gtid in (("mariadbd", None), ("mariadbd", "7-42-99"), ("mysqld", None)):
            position = HISTORY + ":125" + ("," + gtid if gtid else "")
            with self.subTest(program=program, gtid=gtid):
                self.assertEqual(recovery.parse_recovered_position(recovery_log(position, program), capture(program)),
                                 {"uuid": HISTORY, "seqno": 125, "gtid": gtid})

    def test_missing_failed_or_incomplete_capture_is_unknown(self):
        text = recovery_log(HISTORY + ":125")
        for attempt in (None, {}, capture(id=""), capture(id="attempt\n2"), capture(complete=False),
                        capture(exit_code=1), capture(exit_code=False), capture(exit_code="0"),
                        capture(program="mysql-systemd"), capture(program="mysqld")):
            with self.subTest(attempt=attempt):
                self.assertIsNone(recovery.parse_recovered_position(text, attempt)["seqno"])

    def test_helper_success_requires_matching_stdout_stderr_and_exit_status(self):
        text = "WSREP: Recovered position %s:125,1-2-3\n--wsrep_start_position=%s:125,1-2-3\n" % (HISTORY, HISTORY)
        self.assertEqual(recovery.parse_recovered_position(text, capture("galera_recovery")),
                         {"uuid": HISTORY, "seqno": 125, "gtid": "1-2-3"})
        for bad in (text.splitlines()[0], text.splitlines()[1], text.replace(":125,", ":124,", 1),
                    text + "WSREP: Position recovery skipped.\n", text + "unbounded later output\n"):
            with self.subTest(bad=bad):
                self.assertIsNone(recovery.parse_recovered_position(bad, capture("galera_recovery"))["seqno"])
        self.assertIsNone(recovery.parse_recovered_position(text, capture("galera_recovery", exit_code=1))["seqno"])

    def test_more_than_one_attempt_cannot_be_ranked_as_one(self):
        first = recovery_log(HISTORY + ":1000")
        for tail in (recovery_log(OTHER_HISTORY + ":10"),
                     recovery_log(OTHER_HISTORY + ":10").splitlines()[0] + "\n",
                     "WSREP: Failed to recover position\n", "WSREP: Position recovery skipped.\n",
                     "WSREP: disabled, skipping position recovery\n",
                     "WSREP: Running position recovery with --log_error=file\n",
                     "unknown text after the last success\n"):
            with self.subTest(tail=tail):
                self.assertIsNone(recovery.parse_recovered_position(first + tail, capture())["seqno"])

    def test_pxc_shutdown_does_not_replace_a_verified_zero_exit(self):
        text = recovery_log(HISTORY + ":0", "mysqld") + (
            "2026-11-27T12:00:02Z 0 [System] [MY-010910] [Server] /usr/sbin/mysqld: Shutdown complete "
            "(mysqld 8.4.11-11.1)  Percona XtraDB Cluster.\n"
            "2026-11-27T12:00:02Z 0 [System] [MY-015016] [Server] MySQL Server - end.\n")
        self.assertEqual(recovery.parse_recovered_position(text, capture("mysqld"))["seqno"], 0)
        self.assertIsNone(recovery.parse_recovered_position(text, capture("mysqld", exit_code=1))["seqno"])
        self.assertIsNone(recovery.parse_recovered_position(text + "next incomplete attempt\n", capture("mysqld"))["seqno"])

    def test_unknown_malformed_duplicate_or_error_records_are_unknown(self):
        positions = [HISTORY + ":-1", NIL + ":0", "invalid:42", HISTORY + ":10junk",
                     HISTORY + ":9223372036854775808", HISTORY + ":10,1-2-3junk",
                     HISTORY + ":10,4294967296-1-1", HISTORY + ":10,1-2-18446744073709551616"]
        for position in positions:
            with self.subTest(position=position):
                self.assertIsNone(recovery.parse_recovered_position(recovery_log(position), capture())["seqno"])
        text = recovery_log(HISTORY + ":5")
        for bad in (text + "WSREP: Recovered position: %s:6\n" % HISTORY,
                    text.replace("WSREP: Recovered", "[ERROR] WSREP: Recovered"),
                    text.replace("WSREP: Recovered", "[Note] WSREP: Failed then WSREP: Recovered")):
            self.assertIsNone(recovery.parse_recovered_position(bad, capture())["seqno"])

    def test_missing_position_is_unknown_and_zero_is_known(self):
        self.assertIsNone(recovery.parse_recovered_position("No recovered position found.", capture())["seqno"])
        self.assertEqual(recovery.parse_recovered_position(recovery_log(HISTORY + ":0"), capture())["seqno"], 0)

    def test_input_limit_is_bytes_and_boundary_is_allowed(self):
        for text in ("x" * (1024 * 1024 + 1), "é" * (512 * 1024 + 1), None, b"log", "\x00", "\ud800"):
            with self.subTest(kind=type(text).__name__):
                with self.assertRaises(ValueError):
                    recovery.parse_recovered_position(text)
        self.assertIsNone(recovery.parse_recovered_position("x" * (1024 * 1024), capture())["seqno"])

    def test_many_markers_on_one_line_never_supply_evidence(self):
        text = recovery_log(HISTORY + ":5").splitlines()[0] + "\n" + (
            "WSREP: Recovered position: invalid " * 2000 + "[WSREP] Recovered position: %s:9" % HISTORY)
        self.assertIsNone(recovery.parse_recovered_position(text, capture())["seqno"])


class RankingTests(unittest.TestCase):
    def test_receive_queue_blocks_bootstrap_even_on_a_behind_node(self):
        for name in ("ahead", "behind"):
            for queued in (1, "7", (1 << 63) - 1):
                with self.subTest(name=name, queued=queued):
                    nodes = [node("ahead", 150, running=True), node("behind", 100, running=True)]
                    next(item for item in nodes if item["name"] == name)["recv_queue"] = queued
                    result = recovery.rank(nodes)
                    self.assertEqual(result["decision"], "refuse")
                    self.assertIsNone(result["recommended"])
                    self.assertIn("%s is still applying %s queued write sets; wait until it reaches 0, "
                                  "then review again." % (name, queued), result["reasons"])
                    self.assertEqual(rows_by_name(result)[name]["recovery_nodes"], nodes)

    def test_receive_queue_is_optional_and_zero_allows_ranking(self):
        for queued in (None, 0, "0"):
            with self.subTest(queued=queued):
                self.assertEqual(recovery.rank([node("db-1", running=True, recv_queue=queued)])["decision"],
                                 "bootstrap")

    def test_commands_rerank_receive_queue_from_the_snapshot(self):
        target = recovery.rank([node("db-1", running=True)])["nodes"][0]
        target["recovery_nodes"][0]["recv_queue"] = 3
        rows = recovery.commands(target, "mariadb", "galera", installation())
        self.assertNotIn("bootstrap_sql", [item["id"] for item in rows])
        self.assertIn("db-1 is still applying 3 queued write sets", needs_text(rows))

    def test_primary_node_refuses_even_if_other_node_is_ahead(self):
        actual = recovery.rank([node("primary", 10, running=True, cluster_status="Primary"),
                                node("ahead", 1000, safe_to_bootstrap=True)])
        self.assertEqual(actual["decision"], "refuse")
        self.assertIsNone(actual["recommended"])
        self.assertEqual(rows_by_name(actual)["primary"]["verdict"], "primary")
        self.assertIn("primary reports Primary", " ".join(actual["reasons"]))

    def test_partition_with_known_non_primary_nodes_selects_highest(self):
        actual = recovery.rank([node("db-1", 120, running=True), node("db-2", 130, running=True),
                                node("db-3", 125, running=True)])
        self.assertEqual(actual["decision"], "bootstrap")
        self.assertEqual(actual["recommended"], "db-2")
        rows = rows_by_name(actual)
        self.assertEqual(rows["db-2"]["verdict"], "most_advanced")
        self.assertEqual(rows["db-1"]["verdict"], "behind")
        self.assertIn("10", rows["db-1"]["why"])

    def test_clean_shutdown_chooses_last_most_advanced_node(self):
        actual = recovery.rank([node("db-1", 98), node("db-2", 99),
                                node("db-3", 100, safe_to_bootstrap=True)])
        self.assertEqual(actual["decision"], "bootstrap")
        self.assertEqual(actual["recommended"], "db-3")

    def test_higher_position_outranks_safe_flag(self):
        actual = recovery.rank([node("older-safe", 99, safe_to_bootstrap=True), node("newest", 100)])
        self.assertEqual(actual["recommended"], "newest")
        reason = " ".join(actual["reasons"])
        self.assertIn("safe_to_bootstrap: 1", reason)
        self.assertIn("only for the selected node", reason)

    def test_crashed_nodes_need_recovery_before_ranking(self):
        actual = recovery.rank([node("db-1", -1), node("db-2", -1), node("db-3", 200)])
        self.assertEqual(actual["decision"], "refuse")
        for name in ("db-1", "db-2"):
            row = rows_by_name(actual)[name]
            self.assertEqual(row["verdict"], "unknown")
            self.assertIn("recovery", " ".join(row["needs"]))
            self.assertIn(name, " ".join(actual["reasons"]))

    def test_recovered_crash_positions_allow_bootstrap_ranking(self):
        actual = recovery.rank([node("db-1", 200, source="recovered", grastate=recovery.parse_grastate(grastate(seqno=-1))),
                                node("db-2", 205, source="pasted", grastate=recovery.parse_grastate(grastate(seqno=-1)))])
        self.assertEqual(actual["decision"], "bootstrap")
        self.assertEqual(actual["recommended"], "db-2")

    def test_different_histories_name_groups_and_refuse_comparison(self):
        actual = recovery.rank([node("history-a", 100), node("history-b", 10000, state_uuid=OTHER_HISTORY)])
        self.assertEqual(actual["decision"], "refuse")
        self.assertIsNone(actual["recommended"])
        self.assertEqual({row["verdict"] for row in actual["nodes"]}, {"other_history"})
        for text in (HISTORY, OTHER_HISTORY, "history-a", "history-b"):
            self.assertIn(text, " ".join(actual["reasons"]))

    def test_unknown_history_does_not_become_zero_or_another_history(self):
        for uuid in (None, NIL, "not-a-uuid"):
            with self.subTest(uuid=uuid):
                actual = recovery.rank([node("known", 10), node("unknown", 100, state_uuid=uuid)])
                self.assertEqual(actual["decision"], "refuse")
                self.assertEqual(rows_by_name(actual)["unknown"]["verdict"], "unknown")

    def test_ties_prefer_safe_then_name_independently_of_input_order(self):
        actual = recovery.rank([node("z-safe", 100, safe_to_bootstrap=True), node("a", 100)])
        self.assertEqual(actual["recommended"], "z-safe")
        actual = recovery.rank([node("z", 100), node("a", 100)])
        self.assertEqual(actual["recommended"], "a")
        self.assertIn("equally advanced", " ".join(actual["reasons"]))
        self.assertEqual({row["verdict"] for row in actual["nodes"]}, {"most_advanced"})

    def test_unknown_stopped_node_without_ssh_has_specific_next_step(self):
        actual = recovery.rank([node("unreachable", None, access={"sql": False, "ssh": False})])
        self.assertEqual(actual["decision"], "refuse")
        needs = " ".join(actual["nodes"][0]["needs"])
        self.assertIn("Add SSH", needs)
        self.assertIn("grastate.dat", needs)
        self.assertIn("paste", needs)

    def test_unknown_running_node_needs_database_connection(self):
        actual = recovery.rank([node("running", None, running=True, access={"sql": False, "ssh": True})])
        self.assertEqual(actual["decision"], "refuse")
        needs = " ".join(actual["nodes"][0]["needs"])
        self.assertIn("database connection", needs)
        self.assertIn("wsrep_last_committed", needs)

    def test_uncertain_lifecycle_status_or_source_refuses(self):
        cases = [node("x", running=None), node("x", running=True, cluster_status=None),
                 node("x", running=True, source="grastate"), node("x", source=None),
                 node("x", running=False, source="sql")]
        for value in cases:
            with self.subTest(node=value):
                self.assertEqual(recovery.rank([value])["decision"], "refuse")

    def test_invalid_numbers_do_not_coerce_into_known_positions(self):
        for seqno in (None, -1, -2, True, False, 1.0, "1.0", "1oops", 1 << 63):
            with self.subTest(seqno=seqno):
                self.assertEqual(recovery.rank([node("unknown", seqno)])["decision"], "refuse")
        self.assertEqual(recovery.rank([node("zero", "0")])["decision"], "bootstrap")

    def test_empty_and_duplicate_inventory_refuse(self):
        self.assertEqual(recovery.rank([])["decision"], "refuse")
        self.assertEqual(recovery.rank([node("same"), node("same")])["decision"], "refuse")

    def test_evidence_is_not_mutated_and_snapshot_is_independent(self):
        nodes = [node("db-1", 100), node("db-2", 110)]
        original = copy.deepcopy(nodes)
        actual = recovery.rank(nodes)
        self.assertEqual(nodes, original)
        nodes[1]["seqno"] = 1
        self.assertEqual(actual["nodes"][0]["recovery_nodes"][1]["seqno"], 110)

    def test_restart_all_with_complete_last_saved_primary_view(self):
        actual = recovery.rank(outage_with_views())
        self.assertEqual(actual["decision"], "restart_all")
        self.assertEqual(actual["recommended"], "db-3")
        self.assertIn("Start every node normally", " ".join(actual["reasons"]))
        self.assertIn("fallback", " ".join(actual["reasons"]))
        self.assertNotIn("safe_to_bootstrap", " ".join(actual["reasons"]))

    def test_restart_all_matches_node_identity_across_incarnations(self):
        nodes = outage_with_views()
        nodes[0]["gvwstate"]["my_uuid"] = MEMBERS[0].replace("8b3b", "8b3c")
        self.assertEqual(recovery.rank(nodes)["decision"], "restart_all")

    def test_disabled_saved_view_recovery_can_bootstrap_with_acknowledgement(self):
        for key, value in (("pc_recovery", False), ("running", True)):
            nodes = outage_with_views()
            nodes[1][key] = value
            if key == "running":
                nodes[1].update(source="sql", cluster_status="non-Primary", local_state="Synced")
            self.assertEqual(recovery.rank(nodes)["decision"], "bootstrap")

    def test_missing_saved_view_requires_an_independent_node_identity(self):
        nodes = outage_with_views()
        nodes[1]["gvwstate"] = None
        self.assertEqual(recovery.rank(nodes)["decision"], "refuse")
        nodes[1]["gcomm_uuid"] = MEMBERS[1]
        self.assertEqual(recovery.rank(nodes)["decision"], "bootstrap")
        nodes[1]["gvwstate"] = recovery.parse_gvwstate("truncated")
        self.assertEqual(recovery.rank(nodes)["decision"], "refuse")

    def test_saved_view_proving_missing_inventory_nodes_refuses(self):
        actual = recovery.rank(outage_with_views()[:2])
        self.assertEqual(actual["decision"], "refuse")
        self.assertIsNone(actual["recommended"])
        self.assertIn("3 members", " ".join(actual["reasons"]))

    def test_saved_view_cannot_bypass_unknown_transaction_position(self):
        nodes = outage_with_views()
        nodes[1]["seqno"] = -1
        self.assertEqual(recovery.rank(nodes)["decision"], "refuse")

    def test_latest_saved_view_membership_must_match_exactly(self):
        nodes = outage_with_views()
        nodes[0]["gvwstate"]["view_id"]["seq"] = 4
        nodes[0]["gvwstate"]["members"] = nodes[0]["gvwstate"]["members"][:2]
        self.assertEqual(recovery.rank(nodes)["decision"], "bootstrap")

    def test_older_saved_view_also_requires_every_recorded_member(self):
        nodes = outage_with_views()
        nodes[0]["gvwstate"] = recovery.parse_gvwstate(
            saved_view(local=MEMBERS[0], members=MEMBERS + (OTHER_HISTORY,), seq=2))
        report = recovery.rank(nodes)
        self.assertEqual(report["decision"], "refuse")
        self.assertIn(OTHER_HISTORY, " ".join(report["reasons"]))

    def test_rolling_crash_of_representative_is_not_a_fork(self):
        nodes = outage_with_views()
        for index in (1, 2):
            nodes[index]["gvwstate"] = recovery.parse_gvwstate(saved_view(
                local=MEMBERS[index], members=MEMBERS[1:], seq=5, uuid=MEMBERS[1]))
        report = recovery.rank(nodes)
        self.assertEqual(report["decision"], "bootstrap", report["reasons"])
        self.assertNotIn("divergent", " ".join(report["reasons"]))
        self.assertEqual(report.get("requires_ack"), "no_separate_bootstrap")

    def test_nested_views_require_both_quorum_overrides_off_on_every_node(self):
        # The missing view and nested membership cannot exclude writes on two
        # partitions that stayed Primary through an override, without bootstrap.
        for setting in ("pc.ignore_sb", "pc.ignore_quorum"):
            for evidence, value in (("enabled", True), ("missing", None), ("unknown", None),
                                    ("raw string", "OFF"), ("integer", 0)):
                for index in range(3):
                    nodes = outage_with_views()
                    nodes[0].update(seqno=150, gvwstate=None, gcomm_uuid=MEMBERS[0])
                    nodes[1].update(seqno=180, safe_to_bootstrap=True,
                                    gvwstate=recovery.parse_gvwstate(saved_view(
                                        local=MEMBERS[1], members=(MEMBERS[1],),
                                        seq=5, uuid=MEMBERS[1])))
                    # db-3 retains the encompassing view with representative db-1.
                    nodes[2]["seqno"] = 140
                    if evidence == "missing":
                        nodes[index]["install"]["config"].pop(setting)
                    else:
                        nodes[index]["install"]["config"][setting] = value
                    with self.subTest(setting=setting, evidence=evidence, node=index):
                        report = recovery.rank(nodes)
                        self.assertEqual(report["decision"], "refuse", report["reasons"])
                        self.assertIsNone(report["recommended"])
                        row = rows_by_name(report)[nodes[index]["name"]]
                        self.assertIn(setting, " ".join(row["needs"]))
                        commands = recovery.commands(report["nodes"][1], "mariadb", "galera",
                                                     nodes[1]["install"])
                        self.assertEqual(bootstrap_commands(commands), [])
                        self.assertIn(setting, needs_text(commands))

    def test_missing_installation_or_config_cannot_prove_quorum_overrides_off(self):
        for install in (None, {}, {"config": None}, {"config": {}}, {"config": []}):
            with self.subTest(install=install):
                report = recovery.rank([node("unknown", install=install)])
                self.assertEqual(report["decision"], "refuse")
                self.assertIsNone(report["recommended"])
                for setting in ("pc.ignore_sb", "pc.ignore_quorum"):
                    self.assertIn(setting, " ".join(report["nodes"][0]["needs"]))
        target = node("missing")
        target.pop("install")
        self.assertEqual(recovery.rank([target])["decision"], "refuse")

    def test_quorum_override_blocks_running_bootstrap_and_automatic_restart(self):
        for running in (False, True):
            for setting in ("pc.ignore_sb", "pc.ignore_quorum"):
                nodes = outage_with_views()
                if running:
                    for item in nodes:
                        item.update(running=True, source="sql", cluster_status="non-Primary")
                nodes[0]["install"]["config"][setting] = True
                with self.subTest(running=running, setting=setting):
                    report = recovery.rank(nodes)
                    self.assertEqual(report["decision"], "refuse")
                    self.assertIn(setting, " ".join(report["nodes"][0]["needs"]))

    def test_nested_increasing_views_cannot_use_an_unrelated_representative(self):
        for representative in (OTHER_HISTORY, MEMBERS[1].replace("9cf7", "9cf8")):
            nodes = outage_with_views()
            for index in (1, 2):
                nodes[index]["gvwstate"] = recovery.parse_gvwstate(saved_view(
                    local=MEMBERS[index], members=MEMBERS[1:], seq=5, uuid=MEMBERS[1]))
                # Structured evidence must be validated as strictly as text.
                nodes[index]["gvwstate"]["view_id"]["uuid"] = representative
            with self.subTest(representative=representative):
                report = recovery.rank(nodes)
                self.assertEqual(report["decision"], "refuse")
                self.assertIsNone(report["recommended"])

    def test_real_saved_views_and_restarted_incarnation_form_one_lineage(self):
        nodes = outage_with_views()
        nodes[0]["gvwstate"] = recovery.parse_gvwstate(fixture("mf-galera-1-gvwstate.dat"))
        nodes[2]["gvwstate"] = recovery.parse_gvwstate(fixture("real/mariadb-11.8-crash-gvwstate.dat"))
        nodes[1]["gvwstate"] = recovery.parse_gvwstate(saved_view(local=MEMBERS[1], seq=7))
        restarted = MEMBERS[2].replace("8dbf", "8dc0")
        nodes[1]["gvwstate"]["members"][2]["uuid"] = restarted
        nodes[2]["gcomm_uuid"] = restarted
        report = recovery.rank(nodes)
        self.assertEqual(report["decision"], "restart_all", report["reasons"])

    def test_same_saved_view_id_cannot_disagree_about_bootstrap(self):
        nodes = outage_with_views()
        nodes[0]["gvwstate"]["bootstrap"] = True
        report = recovery.rank(nodes)
        self.assertEqual(report["decision"], "refuse")
        self.assertIn("bootstrap", " ".join(report["reasons"]).lower())

    def test_equal_sequence_saved_views_need_identical_contents_and_representative(self):
        for changed in ("representative", "incarnation", "segment"):
            nodes = outage_with_views()
            view = nodes[0]["gvwstate"]
            if changed == "representative":
                view["view_id"]["uuid"] = MEMBERS[1]
            elif changed == "incarnation":
                view["members"][2]["uuid"] = MEMBERS[2].replace("8dbf", "8dc0")
            else:
                view["members"][2]["segment"] = 1
            with self.subTest(changed=changed):
                self.assertEqual(recovery.rank(nodes)["decision"], "refuse")

    def test_bootstrapped_smaller_view_needs_history_reconciliation(self):
        nodes = outage_with_views()
        nodes[0]["gvwstate"] = recovery.parse_gvwstate(saved_view(members=MEMBERS[:2], seq=5))
        nodes[0]["gvwstate"]["bootstrap"] = True
        report = recovery.rank(nodes)
        self.assertEqual(report["decision"], "refuse")
        self.assertIn("bootstrap", " ".join(report["reasons"]).lower())

    def test_complete_shared_bootstrap_view_can_be_automatic_pc_recovery(self):
        nodes = outage_with_views()
        for item in nodes:
            item["gvwstate"]["bootstrap"] = True
        report = recovery.rank(nodes)
        self.assertEqual(report["decision"], "restart_all", report["reasons"])


class RecoverySafetyRegressions(unittest.TestCase):
    def test_structured_saved_view_uuids_cannot_inject_fields_or_comments(self):
        for field in ("my_uuid", "view_id", "member"):
            nodes = outage_with_views()
            view = nodes[0]["gvwstate"]
            if field == "my_uuid":
                view["my_uuid"] += "\n#"
            elif field == "view_id":
                view["view_id"]["uuid"] += " 999\n#"
            else:
                view["members"][0]["uuid"] += " 0\n#"
            with self.subTest(field=field):
                self.assertEqual(recovery.rank(nodes)["decision"], "refuse")

    def test_known_bootstrap_unit_cannot_be_labelled_a_normal_unit(self):
        nodes = outage_with_views()
        nodes[1]["install"]["unit"] = "mysql@bootstrap.service"
        self.assertEqual(recovery.rank(nodes)["decision"], "refuse")

    def test_unterminated_required_field_is_not_provider_evidence(self):
        for field in ("version", "uuid", "seqno", "safe_to_bootstrap"):
            lines = grastate().splitlines()
            last = next(line for line in lines if line.startswith(field + ":"))
            lines.remove(last)
            with self.subTest(field=field):
                parsed = recovery.parse_grastate("\n".join(lines + [last]))
                self.assertTrue(parsed["problems"])
                self.assertIsNone(parsed["seqno"])

    def test_provider_requires_separate_key_token_and_physical_newlines(self):
        for text in (grastate().replace("seqno:   42", "seqno:42"),
                     grastate().replace("\n", "\u2028"),
                     grastate().replace("\n", "\r")):
            with self.subTest(text=text):
                self.assertTrue(recovery.parse_grastate(text)["problems"])

    def test_bare_success_and_later_failed_or_unbounded_attempt_are_unknown(self):
        success = "WSREP: Recovered position: %s:100\n" % HISTORY
        for tail in ("", "WSREP: Failed to recover position\n",
                     "WSREP: Position recovery skipped.\n",
                     "WSREP: Running position recovery with --log_error=file\n",
                     "Starting MariaDB 11.8 as process 43\n", "unidentified later output\n"):
            with self.subTest(tail=tail):
                self.assertIsNone(recovery.parse_recovered_position(success + tail)["seqno"])

    def test_contradictory_nonselected_saved_position_blocks_all_advice(self):
        for saved in (None, grastate(seqno=200), grastate(seqno=-1, uuid=NIL),
                      grastate(seqno=-1, uuid=OTHER_HISTORY), grastate(seqno=-1, safe=1)):
            nodes = [node("ahead", 100), node("apparently-behind", 90, source="recovered",
                     grastate=recovery.parse_grastate(saved) if saved else None)]
            with self.subTest(saved=saved):
                report = recovery.rank(nodes)
                self.assertEqual(report["decision"], "refuse")
                self.assertIsNone(report["recommended"])
                self.assertIn("apparently-behind", " ".join(report["reasons"]))

    def test_equal_count_cannot_substitute_an_unrelated_member(self):
        nodes = outage_with_views()
        nodes[2].pop("gvwstate")
        nodes[2]["gcomm_uuid"] = OTHER_HISTORY
        report = recovery.rank(nodes)
        self.assertEqual(report["decision"], "refuse")
        self.assertIn(MEMBERS[2], " ".join(report["reasons"]))

    def test_ambiguous_and_duplicate_fixed_node_identities_refuse(self):
        for identity in (None, MEMBERS[0].replace("8b3b", "8b3c")):
            nodes = outage_with_views()
            nodes[2].pop("gvwstate")
            nodes[2]["gcomm_uuid"] = identity
            with self.subTest(identity=identity):
                self.assertEqual(recovery.rank(nodes)["decision"], "refuse")

    def test_same_state_uuid_with_divergent_saved_views_refuses(self):
        for different_uuid in (True, False):
            nodes = outage_with_views()
            if different_uuid:
                nodes[1]["gvwstate"]["view_id"]["uuid"] = MEMBERS[1]
            else:
                nodes[0]["gvwstate"] = recovery.parse_gvwstate(saved_view(members=MEMBERS[:2]))
                nodes[2]["gvwstate"] = recovery.parse_gvwstate(
                    saved_view(local=MEMBERS[2], members=MEMBERS[1:], seq=4, uuid=MEMBERS[1]))
            with self.subTest(different_uuid=different_uuid):
                self.assertEqual(recovery.rank(nodes)["decision"], "refuse")

    def test_bootstrap_requires_explicit_no_separate_bootstrap_ack(self):
        for running in (True, False):
            report = recovery.rank([node("only", running=running)])
            self.assertEqual(report["decision"], "bootstrap")
            self.assertEqual(report.get("requires_ack"), "no_separate_bootstrap")
            self.assertIn("Primary view", report.get("acknowledgement", ""))
            for setting in ("pc.ignore_sb", "pc.ignore_quorum"):
                self.assertIn(setting, report["acknowledgement"])
            self.assertIn("quorum overrides", report["acknowledgement"])

    def test_incomplete_invalid_and_inconsistent_nodes_block_bootstrap(self):
        for state in ("Joining", "Joiner", "Joining: receiving State Transfer", "DONOR",
                      "Inconsistent", 1, 5, 6, 99, -1, 1.0, True, [], "Unknown"):
            with self.subTest(state=state):
                report = recovery.rank([node("unsafe", running=True, local_state=state), node("ahead", 200)])
                self.assertEqual(report["decision"], "refuse")
                self.assertIn("unsafe", " ".join(report["reasons"]))

    def test_missing_initialized_and_non_state_comments_block_running_bootstrap(self):
        for state in (None, "", "Initialized", "initialized", "0", 0, "non-primary", "disconnected"):
            with self.subTest(state=state):
                target = node("unproved", running=True, local_state=state)
                report = recovery.rank([target, node("ahead", 200)])
                self.assertEqual(report["decision"], "refuse")
                self.assertIsNone(report["recommended"])
                self.assertIn("local state", " ".join(report["reasons"]).lower())
        target = node("missing", running=True)
        target.pop("local_state")
        self.assertEqual(recovery.rank([target])["decision"], "refuse")

    def test_known_non_primary_states_include_joined_donor_desynced_and_synced(self):
        for state in (2, "2", "Donor/Desynced", 3, "3", "Joined", 4, "4", "Synced"):
            with self.subTest(state=state):
                report = recovery.rank([node("known", running=True, local_state=state)])
                self.assertEqual(report["decision"], "bootstrap", report["reasons"])
                self.assertEqual(report["recommended"], "known")

    def test_explicit_identity_must_match_saved_identity_by_fixed_part(self):
        nodes = outage_with_views()
        nodes[0]["gcomm_uuid"] = MEMBERS[0].replace("8b3b", "8b3c")
        self.assertEqual(recovery.rank(nodes)["decision"], "restart_all")
        nodes[0]["gcomm_uuid"] = OTHER_HISTORY
        self.assertEqual(recovery.rank(nodes)["decision"], "refuse")

    def test_restart_all_requires_safe_startup_configuration_on_every_node(self):
        for config in (None, {"wsrep_cluster_address": "gcomm://", "wsrep_new_cluster": False},
                       {"wsrep_cluster_address": "gcomm://0.0.0.0", "wsrep_new_cluster": False},
                       {"wsrep_cluster_address": "gcomm://db-1", "wsrep_new_cluster": True}):
            nodes = outage_with_views()
            nodes[1]["install"] = {"kind": "systemd", "config": config}
            with self.subTest(config=config):
                report = recovery.rank(nodes)
                self.assertEqual(report["decision"], "refuse")
                self.assertIn("db-2", " ".join(report["reasons"]))

    def test_rank_deduplicates_quorum_prerequisite_and_queue_sentences(self):
        nodes = [
            node("gal1", running=True, source="sql", state_uuid=HISTORY, seqno=68042,
                 cluster_status="Primary", local_state=4,
                 install={"kind": "systemd", "config": {"pc.ignore_sb": False, "pc.ignore_quorum": False}}),
            {"name": "gal2", "running": None, "source": None, "state_uuid": None, "seqno": None,
             "install": {"kind": "unknown", "config": {}}},
            {"name": "gal3", "running": False, "source": "recovered", "state_uuid": HISTORY, "seqno": 68040,
             "recv_queue": 4, "install": {"kind": "unknown", "config": {}}},
        ]
        report = recovery.rank(nodes)
        self.assertEqual(report["decision"], "refuse")
        self.assertEqual(len(report["reasons"]), len(set(report["reasons"])))
        for reason in report["reasons"]:
            self.assertLessEqual(reason.count("pc.ignore_sb"), 1, reason)
            self.assertLessEqual(reason.count("pc.ignore_quorum"), 1, reason)
        for row in report["nodes"]:
            self.assertEqual(len(row["needs"]), len(set(row["needs"])), row["needs"])
            for need in row["needs"]:
                self.assertNotIn(need, row["why"], (row["name"], need, row["why"]))


class CommandTests(unittest.TestCase):
    def commands(self, target, engine="mariadb", product="galera", install=None, ssh_user=None, sudo=False,
                 provider_bootstrap=False):
        if install is None:
            current = next((item for item in target.get("recovery_nodes", []) if item["name"] == target["name"]), target)
            install = current.get("install") or installation(engine)
        elif "recovery_nodes" not in target:
            # Raw command cases explicitly choose the installation to inspect.
            # Ranked snapshots retain their original binding for mismatch tests.
            target = dict(target, install=install)
        return recovery.commands(target, engine, product, install, ssh_user=ssh_user, sudo=sudo,
                                 provider_bootstrap=provider_bootstrap)

    def selected(self, nodes, install=None):
        nodes = copy.deepcopy(nodes)
        for item in nodes:
            if install is not None:
                item["install"] = copy.deepcopy(install)
            else:
                item.setdefault("install", installation())
        report = recovery.rank(nodes)
        self.assertNotEqual(report["decision"], "refuse", report["reasons"])
        return rows_by_name(report)[report["recommended"]]

    def test_raw_node_gets_evidence_commands_but_cannot_authorize_bootstrap(self):
        commands = self.commands(node("db-1", safe_to_bootstrap=True))
        self.assertEqual(command_strings(commands)[:2],
                         ["cat -- /srv/provider/grastate.dat", "cat -- /srv/provider/gvwstate.dat"])
        self.assertTrue(any("mariadbd --defaults-file=/etc/database.cnf --wsrep-recover" in cmd for cmd in command_strings(commands)))
        self.assertFalse(any("galera_recovery --datadir" in cmd for cmd in command_strings(commands)))
        self.assertEqual(bootstrap_commands(commands), [])
        self.assertFalse(any("sudoedit" in cmd for cmd in command_strings(commands)))
        self.assertTrue(all(item["writes"] is False for item in commands[:2]))
        self.assertTrue(all(type(item["privileged"]) is bool for item in commands))

    def test_recovery_is_not_offered_for_running_unknown_or_primary_process(self):
        for target in (node("db-1", running=True), node("db-1", running=None),
                       node("db-1", running=False, cluster_status="Primary")):
            with self.subTest(target=target):
                commands = self.commands(target)
                self.assertEqual(len(command_strings(commands)), 2)
                self.assertFalse(any(item["writes"] for item in commands))

    def test_unknown_installation_fields_withhold_dependent_commands_with_needs(self):
        for field in ("datadir", "state_dir", "os_user", "config"):
            inst = installation(**{field: None})
            commands = self.commands(node("db-1"), install=inst)
            with self.subTest(field=field):
                self.assertFalse(any("--wsrep-recover" in cmd for cmd in command_strings(commands)))
                self.assertTrue(needs_text(commands))
                if field == "state_dir":
                    self.assertEqual(command_strings(commands), [])
                    self.assertIn("base_dir", needs_text(commands))
        commands = self.commands(node("db-1"), install=installation(kind="unknown"))
        self.assertFalse(any(item["writes"] for item in commands))

    def test_unknown_unit_never_becomes_default_service(self):
        inst = installation(unit=None)
        target = self.selected([node("db-1", safe_to_bootstrap=True)], inst)
        commands = self.commands(target)
        self.assertEqual(bootstrap_commands(commands), [])
        self.assertIn("exact normal service unit", needs_text(commands))

    def test_custom_service_account_and_provider_directory_are_used_in_recovery(self):
        for engine, product, binary in (("mariadb", "galera", "mariadbd"), ("mysql", "pxc", "mysqld")):
            commands = self.commands(node("db-1", -1), engine, product, installation(engine, os_user="db_owner"))
            command = next(cmd for cmd in command_strings(commands) if "--wsrep-recover" in cmd)
            self.assertTrue(command.startswith(binary + " --defaults-file=/etc/database.cnf"))
            self.assertIn("--user=db_owner --datadir=/srv/database --wsrep-data-home-dir=/srv/provider", command)
            self.assertNotIn("--user=mysql", command)
            if engine == "mysql":
                self.assertIn("--log-error-verbosity=3 --disable-log-error", command)

    def test_direct_recovery_uses_stderr_instead_of_a_datadir_error_log(self):
        for engine, product in (("mariadb", "galera"), ("mysql", "pxc")):
            with self.subTest(engine=engine):
                commands = self.commands(node("db-1"), engine, product, installation(engine))
                command = next(cmd for cmd in command_strings(commands) if "--wsrep-recover" in cmd)
                self.assertIn("--disable-log-error", command)
                self.assertNotIn("--log-error=", command)
                self.assertNotIn("--log-error=/dev/stderr", command)

    def test_pxc_direct_recovery_disables_inherited_daemon_mode(self):
        for engine, product in (("mariadb", "galera"), ("mysql", "pxc")):
            with self.subTest(engine=engine):
                commands = self.commands(node("db-1"), engine, product, installation(engine))
                command = next(cmd for cmd in command_strings(commands) if "--wsrep-recover" in cmd)
                if engine == "mysql":
                    # The recovery process must retain captured stderr and its
                    # own exit status even when defaults enable daemon mode.
                    self.assertIn("--daemonize=OFF", command)
                    self.assertLess(command.index("--defaults-file=/etc/database.cnf"),
                                    command.index("--daemonize=OFF"))
                else:
                    self.assertNotIn("--daemonize", command)

    def test_direct_commands_need_the_verified_effective_defaults_selection(self):
        inst = installation(kind="mysqld")
        inst["config"].pop("defaults_file")
        target = self.selected([node("db-1", safe_to_bootstrap=True)], inst)
        commands = self.commands(target)
        self.assertFalse(any(item["writes"] for item in commands))
        self.assertIn("defaults file", needs_text(commands))
        inst["config"]["defaults_file"] = None
        commands = self.commands(node("db-1"), install=inst)
        self.assertTrue(any(cmd.startswith("mariadbd --wsrep-recover") for cmd in command_strings(commands)))

    def test_safe_flag_edit_is_a_manual_prerequisite_and_start_waits_for_reread(self):
        target = self.selected([node("old", 100, safe_to_bootstrap=True), node("new", 101)])
        commands = self.commands(target)
        self.assertEqual(bootstrap_commands(commands), [])
        self.assertIn("/srv/provider/grastate.dat", needs_text(commands))
        self.assertIn("interactive editor", needs_text(commands))
        self.assertIn("rank all nodes again", needs_text(commands))
        self.assertFalse(any("sudoedit" in cmd for cmd in command_strings(commands)))
        target["recovery_nodes"][1]["safe_to_bootstrap"] = True
        self.assertEqual(command_strings(bootstrap_commands(self.commands(target))), ["galera_new_cluster"])

    def test_safe_flag_edit_is_not_suggested_for_other_nodes(self):
        report = recovery.rank([node("old", 100, install=installation()), node("new", 101, install=installation())])
        commands = self.commands(rows_by_name(report)["old"])
        self.assertEqual(bootstrap_commands(commands), [])
        self.assertNotIn("interactive editor", needs_text(commands))

    def test_unknown_safe_flag_refuses_before_start_advice(self):
        report = recovery.rank([node("db-1", safe_to_bootstrap=None)])
        self.assertEqual(report["decision"], "refuse")
        self.assertEqual(bootstrap_commands(self.commands(report["nodes"][0])), [])

    def test_mariadb_default_helper_is_not_applied_to_an_instance(self):
        for unit in ("mariadb@tenant.service", "custom-database.service"):
            inst = installation(unit=unit)
            target = self.selected([node("db-1", safe_to_bootstrap=True)], inst)
            commands = self.commands(target)
            self.assertEqual(bootstrap_commands(commands), [])
            self.assertIn("exact instance", needs_text(commands))

    def test_packaged_bootstrap_requires_verified_helper_target(self):
        for verified in (None, False, 1, "true"):
            inst = installation()
            inst["config"]["bootstrap_matches"] = verified
            target = self.selected([node("db-1", safe_to_bootstrap=True)], inst)
            commands = self.commands(target)
            self.assertEqual(bootstrap_commands(commands), [])
            self.assertIn("bootstrap_matches", needs_text(commands))

    def test_pxc_bootstrap_has_conditional_transition_to_verified_normal_unit(self):
        inst = installation("mysql", unit="mysql@tenant.service")
        target = self.selected([node("pxc-1", safe_to_bootstrap=True)], inst)
        commands = self.commands(target, "mysql", "pxc")
        self.assertEqual(command_strings(bootstrap_commands(commands)), ["systemctl start mysql@bootstrap.service"])
        transition = next(item for item in commands if item.get("requires") == "cluster_can_stop_bootstrap_node")
        # The former single "stop && start" row is two rows; the start waits for the stop.
        self.assertEqual(transition["command"], "systemctl stop mysql@bootstrap.service")
        follow = next(item for item in commands if item.get("after") == transition["id"])
        self.assertEqual(follow["command"], "systemctl start mysql@tenant.service")
        self.assertEqual(follow["requires"], "cluster_can_stop_bootstrap_node")
        self.assertIs(follow["writes"], True)
        self.assertFalse(any("&&" in cmd for cmd in command_strings(commands)))
        self.assertIn("quorum", transition["needs"])
        self.assertIn("Synced", transition["needs"])
        self.assertIn("systemctl is-enabled", transition["needs"])
        self.assertIn("disabled", transition["needs"])
        self.assertIn("systemctl disable -- mysql@bootstrap.service", transition["needs"])
        self.assertIs(transition["privileged"], True)
        self.assertNotIn("systemctl start mysql.service", command_strings(commands))

    def test_pxc_bootstrap_waits_for_verified_disabled_bootstrap_unit(self):
        for enabled in (None, True, "false", 0):
            inst = installation("mysql")
            inst["config"]["bootstrap_enabled"] = enabled
            target = self.selected([node("pxc-1", safe_to_bootstrap=True)], inst)
            commands = self.commands(target, "mysql", "pxc")
            with self.subTest(enabled=enabled):
                self.assertEqual(bootstrap_commands(commands), [])
                self.assertFalse(any(item.get("requires") == "cluster_can_stop_bootstrap_node"
                                     and item["command"] for item in commands))
                self.assertIn("systemctl is-enabled -- mysql@bootstrap.service", command_strings(commands))
                self.assertIn("systemctl disable -- mysql@bootstrap.service", str(commands))
                self.assertIn("reboot", needs_text(commands).lower())
        inst = installation("mysql")
        inst["config"].pop("bootstrap_enabled")
        target = self.selected([node("pxc-1", safe_to_bootstrap=True)], inst)
        self.assertEqual(bootstrap_commands(self.commands(target, "mysql", "pxc")), [])

    def test_pxc_systemd_starts_need_both_helper_bindings_for_selected_instance(self):
        for bootstrap in (False, True):
            bad_bindings = [None, True, {}, {"unit": "mysql@tenant.service"}]
            for field in ("datadir", "state_dir", "os_user"):
                for helper in ("pre_start", "recovery"):
                    for replacement in (None, "/var/lib/mysql" if field != "os_user" else "mysql"):
                        binding = installation("mysql")["config"]["systemd_helpers"]
                        binding[helper][field] = replacement
                        bad_bindings.append(binding)
            binding = installation("mysql")["config"]["systemd_helpers"]
            binding["unit"] = "mysql.service"
            bad_bindings.append(binding)
            for binding in bad_bindings:
                inst = installation("mysql")
                inst["config"]["systemd_helpers"] = binding
                nodes = ([node("pxc-1", safe_to_bootstrap=True)] if bootstrap else outage_with_views())
                for item in nodes:
                    item["install"] = copy.deepcopy(inst)
                report = recovery.rank(nodes)
                target = rows_by_name(report)[report["recommended"]] if report["recommended"] else report["nodes"][0]
                commands = self.commands(target, "mysql", "pxc")
                with self.subTest(bootstrap=bootstrap, binding=binding):
                    self.assertFalse(any("systemctl start" in cmd for cmd in command_strings(commands)))
                    self.assertIn("helper", needs_text(commands).lower())
                    self.assertTrue(any("--wsrep-recover" in cmd for cmd in command_strings(commands)))

    def test_pxc_missing_helper_record_never_assumes_extra_args_are_forwarded(self):
        inst = installation("mysql")
        inst["config"].pop("systemd_helpers")
        inst["config"]["extra_args"] = "--datadir=/srv/database --wsrep-data-home-dir=/srv/provider --user=dbadmin"
        nodes = outage_with_views()
        for item in nodes:
            item["install"] = copy.deepcopy(inst)
        report = recovery.rank(nodes)
        commands = self.commands(report["nodes"][0], "mysql", "pxc")
        self.assertFalse(any("systemctl start" in cmd for cmd in command_strings(commands)))
        self.assertIn("helper", needs_text(commands).lower())

    def test_pxc_default_unit_still_requires_helpers_when_identity_is_custom(self):
        inst = installation("mysql", unit="mysql.service")
        inst["config"].pop("systemd_helpers")
        target = self.selected([node("pxc-1", safe_to_bootstrap=True)], inst)
        commands = self.commands(target, "mysql", "pxc")
        self.assertEqual(bootstrap_commands(commands), [])
        self.assertIn("helper", needs_text(commands).lower())

    def test_pxc_direct_recovery_does_not_depend_on_systemd_helper_evidence(self):
        inst = installation("mysql", kind="mysqld")
        inst["config"].pop("systemd_helpers")
        target = self.selected([node("pxc-1", safe_to_bootstrap=True)], inst)
        commands = self.commands(target, "mysql", "pxc")
        self.assertTrue(any("--wsrep-recover" in cmd for cmd in command_strings(commands)))
        self.assertEqual(len(bootstrap_commands(commands)), 1)

    def test_pxc_unknown_or_same_bootstrap_and_normal_unit_withholds_bootstrap(self):
        for bootstrap_unit, normal_unit in ((None, "mysql.service"), ("other.service", "mysql.service"),
                                            ("mysql@bootstrap.service", "mysql@bootstrap.service")):
            inst = installation("mysql", unit=normal_unit)
            inst["config"]["bootstrap_unit"] = bootstrap_unit
            target = self.selected([node("db-1", safe_to_bootstrap=True)], inst)
            commands = self.commands(target, "mysql", "pxc")
            self.assertEqual(bootstrap_commands(commands), [])
            self.assertIn("distinct normal unit", needs_text(commands))

    def test_direct_bootstrap_keeps_recovered_position_and_explains_foreground(self):
        inst = installation(kind="mysqld", os_user="custom_user")
        target = self.selected([node("db-1", 150, source="recovered", gtid="7-42-99", safe_to_bootstrap=True,
                                     grastate=recovery.parse_grastate(grastate(seqno=-1, safe=1)))], inst)
        command = bootstrap_commands(self.commands(target))[0]
        self.assertEqual(command["command"],
                         "mariadbd --defaults-file=/etc/database.cnf --wsrep-new-cluster --user=custom_user "
                         "--datadir=/srv/database --wsrep-data-home-dir=/srv/provider --wsrep-start-position=%s:150,7-42-99" % HISTORY)
        self.assertIn("foreground daemon blocks", command["purpose"])
        self.assertIn("Do not keep --wsrep-new-cluster", command["purpose"])
        self.assertEqual(command["requires_ack"], "no_separate_bootstrap")

    def test_pxc_direct_start_does_not_receive_mariadb_gtid(self):
        inst = installation("mysql", kind="mysqld")
        target = self.selected([node("pxc-1", 150, source="recovered", gtid="7-42-99", safe_to_bootstrap=True,
                                     grastate=recovery.parse_grastate(grastate(seqno=-1, safe=1)))], inst)
        command = bootstrap_commands(self.commands(target, "mysql", "pxc"))[0]
        self.assertIn("--wsrep-start-position=%s:150" % HISTORY, command["command"])
        self.assertNotIn(",7-42-99", command["command"])

    def test_running_non_primary_node_gets_sql_with_acknowledgement(self):
        target = self.selected([node("db-1", 150, running=True), node("db-2", 100, running=True)])
        commands = self.commands(target)
        self.assertEqual(command_strings(bootstrap_commands(commands)), ["SET GLOBAL wsrep_provider_options = 'pc.bootstrap=YES';"])
        self.assertEqual(bootstrap_commands(commands)[0]["requires_ack"], "no_separate_bootstrap")
        self.assertTrue(bootstrap_commands(commands)[0]["privileged"])
        self.assertFalse(any("--wsrep-recover" in cmd for cmd in command_strings(commands)))

    def test_recovered_start_requires_compatible_original_saved_state_on_every_node(self):
        states = [None, recovery.parse_grastate(grastate(seqno=-1, uuid=NIL)),
                  recovery.parse_grastate(grastate(seqno=-1, uuid=OTHER_HISTORY)),
                  recovery.parse_grastate(grastate(seqno=200)), recovery.parse_grastate(grastate(seqno=-1, safe=1)),
                  recovery.parse_grastate("truncated")]
        for saved in states:
            with self.subTest(saved=saved):
                nodes = [node("db-1", 150, safe_to_bootstrap=True, install=installation()),
                         node("db-2", 140, source="recovered", grastate=saved, install=installation())]
                report = recovery.rank(nodes)
                self.assertEqual(report["decision"], "refuse")
                commands = self.commands(report["nodes"][0])
                self.assertEqual(bootstrap_commands(commands), [])
                self.assertNotIn("interactive editor", needs_text(commands))

    def test_disconnected_node_does_not_get_runtime_bootstrap(self):
        target = self.selected([node("db-1", running=True, cluster_status="Disconnected")])
        self.assertEqual(bootstrap_commands(self.commands(target)), [])

    def test_forged_verdict_or_safe_flag_cannot_authorize_bootstrap(self):
        raw = node("db-1", safe_to_bootstrap=True)
        raw.update(verdict="most_advanced", decision="bootstrap", recommended="db-1", requires_ack="anything")
        self.assertEqual(bootstrap_commands(self.commands(raw)), [])

    def test_commands_rerank_primary_ahead_and_contradictory_peer_evidence(self):
        changes = [dict(running=True, cluster_status="Primary", source="sql"), dict(seqno=160),
                   dict(source="recovered", grastate=recovery.parse_grastate(grastate(seqno=200))),
                   dict(running=True, source="sql", local_state="Joining", cluster_status="non-Primary")]
        for change in changes:
            target = self.selected([node("db-1", 150, safe_to_bootstrap=True), node("db-2", 100)])
            target["recovery_nodes"][1].update(change)
            self.assertEqual(bootstrap_commands(self.commands(target)), [])

    def test_conflicting_target_and_inventory_or_installation_are_rejected(self):
        raw = node("db-1", 100)
        raw["recovery_nodes"] = [node("db-1", 101)]
        with self.assertRaises(ValueError):
            self.commands(raw)
        target = self.selected([node("db-1", safe_to_bootstrap=True)])
        for field, value in (("unit", "mariadb@other.service"), ("state_dir", "/other/provider"),
                             ("datadir", "/other/database"), ("os_user", "another_user")):
            with self.subTest(field=field):
                with self.assertRaises(ValueError):
                    self.commands(target, install=installation(**{field: value}))

    def test_restart_all_only_offers_verified_instance_normal_starts(self):
        for engine, product, unit in (("mariadb", "galera", "mariadb@tenant.service"),
                                     ("mysql", "pxc", "mysql@tenant.service")):
            nodes = outage_with_views()
            for item in nodes:
                item["install"] = installation(engine, unit=unit)
            report = recovery.rank(nodes)
            self.assertEqual(report["decision"], "restart_all")
            for row in report["nodes"]:
                commands = self.commands(row, engine, product)
                self.assertIn("systemctl start --no-block " + unit, command_strings(commands))
                start = next(item for item in commands if item["id"] == "start")
                self.assertIn("--no-block", start["purpose"])
                self.assertEqual(bootstrap_commands(commands), [])
                self.assertNotIn("interactive editor", needs_text(commands))

    def test_normal_start_withheld_when_any_peer_startup_facts_are_unknown_or_bootstrap(self):
        configs = [None, {"wsrep_cluster_address": "gcomm://db-1"},
                   {"wsrep_cluster_address": "gcomm://", "wsrep_new_cluster": False},
                   {"wsrep_cluster_address": "gcomm://0.0.0.0:4567", "wsrep_new_cluster": False},
                   {"wsrep_cluster_address": "gcomm://[::]", "wsrep_new_cluster": False},
                   {"wsrep_cluster_address": "gcomm://db-1", "wsrep_new_cluster": True}]
        for config in configs:
            nodes = outage_with_views()
            nodes[2]["install"]["config"] = config
            commands = self.commands(recovery.rank(nodes)["nodes"][0])
            with self.subTest(config=config):
                self.assertFalse(any(cmd.startswith("systemctl start") for cmd in command_strings(commands)))
                self.assertIn("db-3", needs_text(commands))

    def test_bootstrap_start_also_waits_for_all_peers_normal_start_configuration(self):
        for kind in ("systemd", "mysqld"):
            target = self.selected([node("db-1", 150, safe_to_bootstrap=True), node("db-2", 100)], installation(kind=kind))
            target["recovery_nodes"][1]["install"]["config"] = None
            commands = self.commands(target)
            self.assertEqual(bootstrap_commands(commands), [])
            self.assertIn("db-2", needs_text(commands))

    def test_restart_all_direct_start_has_no_bootstrap_flag_and_explains_foreground(self):
        nodes = outage_with_views()
        for item in nodes:
            item["install"]["kind"] = "mysqld"
        report = recovery.rank(nodes)
        commands = self.commands(report["nodes"][0])
        starts = [item for item in commands if item["command"] and item["command"].startswith("mariadbd ")
                  and "--wsrep-recover" not in item["command"]]
        self.assertEqual(len(starts), 1)
        self.assertNotIn("--wsrep-new-cluster", starts[0]["command"])
        self.assertIn("foreground daemon blocks", starts[0]["purpose"])

    def test_paths_reject_shell_injection_and_traversal(self):
        paths = ["/var/lib/mysql; rm", "$(id)", "/var/lib/$(id)", "/tmp/`id`", "/tmp/x|id",
                 "/tmp/x&y", "/tmp/x>y", "/tmp/x\ny", "/tmp/x\ty", "/tmp/x y", '/tmp/"x"',
                 "/tmp/x'y", "/var/lib/../mysql", "/var/lib/mysql..old", "/tmp/雪", "relative", "", "/tmp/\\x"]
        for field in ("datadir", "state_dir", "defaults_file"):
            for value in paths:
                inst = installation()
                if field == "defaults_file":
                    inst["config"][field] = value
                else:
                    inst[field] = value
                with self.subTest(field=field, path=value):
                    with self.assertRaises(ValueError):
                        self.commands(node("db-1"), install=inst)

    def test_allowed_paths_are_used_literally_and_state_is_never_datadir(self):
        for path, expected in (("/srv/mysql_8.4/data-1/", "/srv/mysql_8.4/data-1/grastate.dat"), ("/", "/grastate.dat")):
            commands = self.commands(node("db-1"), install=installation(state_dir=path))
            self.assertIn("cat -- " + expected, command_strings(commands))
            self.assertNotIn("cat -- /srv/database/grastate.dat", command_strings(commands))

    def test_units_and_accounts_reject_injection_invalid_names_and_templates(self):
        for unit in ("mariadb.service;id", "$(id).service", "mariadb@.service", "*.service", "mariadb.service\n",
                     "mariadb.service other.service", "a/b.service", "a@b@c.service", "mariadb", "雪.service",
                     "-mariadb.service", "--now.service", "=mariadb.service", ".service", "a" * 256 + ".service"):
            for field in ("unit", "bootstrap_unit"):
                inst = installation()
                (inst["config"] if field == "bootstrap_unit" else inst)[field] = unit
                with self.subTest(field=field, unit=unit):
                    with self.assertRaises(ValueError):
                        self.commands(node("db-1"), install=inst)
        for user in ("mysql;id", "$(id)", "mysql\n", "a b", "root:root", "-root", "9user", "user$", "雪", "", "x" * 33):
            with self.subTest(user=user):
                with self.assertRaises(ValueError):
                    self.commands(node("db-1"), install=installation(os_user=user))

    def test_systemd_escaped_instance_is_quoted_and_not_a_template(self):
        nodes = outage_with_views()
        for item in nodes:
            item["install"]["unit"] = r"mariadb@tenant\x2d1.service"
        commands = self.commands(recovery.rank(nodes)["nodes"][0])
        self.assertIn("systemctl start --no-block 'mariadb@tenant\\x2d1.service'", command_strings(commands))

    def test_node_name_is_metadata_never_shell_text(self):
        name = "db-1; $(id)"
        commands = self.commands(node(name))
        self.assertTrue(all(item["runs_on"] == name for item in commands))
        self.assertFalse(any(name in cmd for cmd in command_strings(commands)))

    def test_unknown_engine_product_or_legacy_install_argument_refuses(self):
        for engine, product in (("mysql", "mysql"), ("mariadb", "pxc")):
            with self.assertRaises(ValueError):
                self.commands(node("db-1"), engine, product)
        for install in ("systemd", {"kind": "docker"}, {}):
            with self.assertRaises(ValueError):
                self.commands(node("db-1"), install=install)

    def test_commands_do_not_mutate_the_inventory(self):
        target = self.selected([node("db-1", safe_to_bootstrap=True)])
        original = copy.deepcopy(target)
        self.commands(target)
        self.assertEqual(target, original)


class CommandRowTests(unittest.TestCase):
    """argv, ids, split rows and the run-mode rules on every command row."""

    commands = CommandTests.commands
    selected = CommandTests.selected

    def scenarios(self):
        result = {"raw": self.commands(node("db-1", safe_to_bootstrap=True), ssh_user="dbadmin")}
        result["sql"] = self.commands(self.selected([node("db-1", 150, running=True), node("db-2", 100, running=True)]))
        pxc = installation("mysql", unit="mysql@tenant.service")
        result["pxc"] = self.commands(self.selected([node("pxc-1", safe_to_bootstrap=True)], pxc), "mysql", "pxc")
        result["helper"] = self.commands(self.selected([node("db-1", safe_to_bootstrap=True)]))
        direct = installation(kind="mysqld")
        result["direct"] = self.commands(self.selected([node("db-1", safe_to_bootstrap=True)], direct),
                                         ssh_user="dbadmin")
        result["edit"] = self.commands(self.selected([node("db-1", safe_to_bootstrap=False)]))
        nodes = outage_with_views()
        result["restart"] = self.commands(recovery.rank(nodes)["nodes"][0])
        nodes = outage_with_views()
        for item in nodes:
            item["install"]["kind"] = "mysqld"
        result["restart_direct"] = self.commands(recovery.rank(nodes)["nodes"][0])
        nodes = outage_with_views()
        for item in nodes:
            item["install"]["unit"] = r"mariadb@tenant\x2d1.service"
        result["escaped"] = self.commands(recovery.rank(nodes)["nodes"][0])
        return result

    @staticmethod
    def row(commands, row_id):
        return next(item for item in commands if item["id"] == row_id)

    def test_every_command_row_has_argv_and_display_is_the_shlex_join(self):
        for label, commands in self.scenarios().items():
            ids = [item["id"] for item in commands]
            with self.subTest(label=label):
                self.assertEqual(len(ids), len(set(ids)))
                for item in commands:
                    self.assertIn(item["runnable"], (True, False))
                    self.assertIsInstance(item["runnable_reason"], str)
                    self.assertTrue(item["runnable_reason"].endswith("."))
                    if item["command"] is None:
                        self.assertIsNone(item["argv"])
                        self.assertFalse(item["runnable"])
                        self.assertTrue(item["id"].startswith("need-"))
                    elif item["sql"]:
                        self.assertIsNone(item["argv"])
                    else:
                        self.assertTrue(item["argv"] and all(isinstance(part, str) for part in item["argv"]))
                        self.assertEqual(item["command"], " ".join(shlex.quote(part) for part in item["argv"]))
                        self.assertNotIn("&&", item["argv"])

    def test_row_ids_are_stable_and_needs_are_numbered_in_order(self):
        first, second = self.scenarios(), self.scenarios()
        for label in first:
            with self.subTest(label=label):
                self.assertEqual([item["id"] for item in first[label]], [item["id"] for item in second[label]])
                needs = [item["id"] for item in first[label] if item["command"] is None]
                self.assertEqual(needs, ["need-%d" % (index + 1) for index in range(len(needs))])

    def test_pxc_transition_is_two_rows_linked_by_after(self):
        commands = self.scenarios()["pxc"]
        stop = self.row(commands, "stop_bootstrap_unit")
        start = self.row(commands, "start_normal_unit")
        self.assertEqual(stop["argv"], ["systemctl", "stop", "mysql@bootstrap.service"])
        self.assertEqual(start["argv"], ["systemctl", "start", "mysql@tenant.service"])
        self.assertEqual(start["after"], "stop_bootstrap_unit")
        self.assertNotIn("after", stop)
        self.assertLess(commands.index(stop), commands.index(start))
        for item in (stop, start):
            self.assertEqual(item["requires"], "cluster_can_stop_bootstrap_node")
            self.assertTrue(item["runnable"], item["runnable_reason"])
        self.assertIn("quorum", stop["needs"])
        self.assertEqual(self.row(commands, "bootstrap")["argv"], ["systemctl", "start", "mysql@bootstrap.service"])
        self.assertTrue(self.row(commands, "bootstrap")["runnable"])

    def test_runnable_rows(self):
        found = self.scenarios()
        recover = self.row(found["raw"], "recover")
        self.assertEqual(recover["argv"][:3], ["mariadbd", "--defaults-file=/etc/database.cnf", "--wsrep-recover"])
        self.assertTrue(recover["runnable"], recover["runnable_reason"])
        self.assertEqual(self.row(found["helper"], "bootstrap")["argv"], ["galera_new_cluster"])
        self.assertTrue(self.row(found["helper"], "bootstrap")["runnable"])
        start = self.row(found["restart"], "start")
        self.assertEqual(start["argv"], ["systemctl", "start", "--no-block", "mariadb.service"])
        self.assertTrue(start["runnable"])
        self.assertIsNone(recovery.argv_problem(["sudo", "-n", "--"] + start["argv"]))

    def test_escaped_unit_is_quoted_for_display_and_never_runnable(self):
        start = self.row(self.scenarios()["escaped"], "start")
        self.assertEqual(start["argv"][-1], r"mariadb@tenant\x2d1.service")
        self.assertEqual(start["command"], "systemctl start --no-block 'mariadb@tenant\\x2d1.service'")
        self.assertFalse(start["runnable"])
        self.assertIn("quoting", start["runnable_reason"])

    def test_sudo_systemctl_commands_match_remote_service_sudoers_line(self):
        # Contract fix (b) + K9 addendum: omit "--" after the systemctl verb
        # and options so sudo -n -- systemctl start --no-block <unit> (for
        # restart_all) and sudo -n -- systemctl <verb> <unit> (for all other
        # commands) match the verbatim sudoers rules suggested by
        # remote_service and accepted by galera_host's write allowlist.
        for engine, product, unit in (("mariadb", "galera", "mariadb.service"),
                                      ("mysql", "pxc", "mysql@tenant.service")):
            nodes = outage_with_views()
            for item in nodes:
                item["install"] = installation(engine, unit=unit)
            row = recovery.rank(nodes)["nodes"][0]
            rows = recovery.commands(row, engine, product, nodes[0]["install"], sudo=True)
            start = self.row(rows, "start")
            self.assertEqual(start["argv"], ["sudo", "-n", "--", "systemctl", "start", "--no-block", unit])
            self.assertEqual(start["command"], "sudo -n -- systemctl start --no-block " + unit)
            self.assertIn("systemctl start --no-block " + unit, start["purpose"])
            self.assertEqual(galera_host._command(start["argv"], remote_action=True), start["command"])
            check_argv = remote_service.sudo_check_argv(unit, action="restart_all")
            self.assertEqual(check_argv, ["sudo", "-n", "-l", "-l", "--", "systemctl", "start", "--no-block", unit])
            self.assertEqual(galera_host._command(check_argv, read_only=True), " ".join(check_argv))
            for ctl in ("/usr/bin/systemctl", "/bin/systemctl"):
                sudoers = remote_service._sudoers_line("ops", unit, systemctl_path=ctl)
                allowed_cmds = [part.strip() for part in sudoers.split("NOPASSWD:", 1)[1].split(",")]
                self.assertIn("%s %s" % (ctl, " ".join(start["argv"][4:])), allowed_cmds)

        pxc_install = installation("mysql", unit="mysql@tenant.service")
        target = self.selected([node("pxc-1", safe_to_bootstrap=True)], pxc_install)
        pxc_rows = recovery.commands(target, "mysql", "pxc", pxc_install, sudo=True)
        expected_rows = (
            ("bootstrap", "start", "mysql@bootstrap.service"),
            ("stop_bootstrap_unit", "stop", "mysql@bootstrap.service"),
            ("start_normal_unit", "start", "mysql@tenant.service"),
        )
        for row_id, verb, unit in expected_rows:
            item = self.row(pxc_rows, row_id)
            with self.subTest(row_id=row_id):
                self.assertEqual(item["argv"], ["sudo", "-n", "--", "systemctl", verb, unit])
                self.assertEqual(item["command"], "sudo -n -- systemctl %s %s" % (verb, unit))
                self.assertEqual(galera_host._command(item["argv"], remote_action=True), item["command"])
                sudoers = remote_service._sudoers_line("ops", unit)
                allowed_cmds = [part.strip() for part in sudoers.split("NOPASSWD:", 1)[1].split(",")]
                self.assertIn("/usr/bin/systemctl %s %s" % (verb, unit), allowed_cmds)
                if unit == galera_host.BOOTSTRAP_UNIT:
                    self.assertNotIn("/usr/bin/systemctl restart " + unit, allowed_cmds)
                    self.assertNotIn("/usr/bin/systemctl start --no-block " + unit, allowed_cmds)

    def test_foreground_daemon_starts_are_never_runnable(self):
        found = self.scenarios()
        for label, row_id in (("direct", "bootstrap"), ("restart_direct", "start")):
            item = self.row(found[label], row_id)
            with self.subTest(label=label):
                self.assertIsNone(recovery.argv_problem(item["argv"]))
                self.assertFalse(item["runnable"])
                self.assertIn("foreground", item["runnable_reason"])
        recover = self.row(found["direct"], "recover")
        self.assertTrue(recover["runnable"], recover["runnable_reason"])

    def test_sql_rows_are_never_runnable(self):
        item = self.row(self.scenarios()["sql"], "bootstrap_sql")
        self.assertIs(item["sql"], True)
        self.assertIsNone(item["argv"])
        self.assertEqual(item["command"], "SET GLOBAL wsrep_provider_options = 'pc.bootstrap=YES';")
        self.assertFalse(item["runnable"])
        self.assertIn("database connection", item["runnable_reason"])
        self.assertEqual(item["requires_ack"], "no_separate_bootstrap")

    def test_bootstrap_sql_uses_only_mariadb_provider_variable_presence(self):
        for engine, product in (("mariadb", "galera"), ("mysql", "pxc")):
            for exposed in (False, True):
                with self.subTest(engine=engine, exposed=exposed):
                    target = self.selected([node("db-1", 150, running=True),
                                            node("db-2", 100, running=True)], installation(engine))
                    rows = self.commands(target, engine, product, provider_bootstrap=exposed)
                    item = self.row(rows, "bootstrap_sql")
                    expected = ("SET GLOBAL wsrep_provider_pc_bootstrap = ON;"
                                if engine == "mariadb" and exposed else
                                "SET GLOBAL wsrep_provider_options = 'pc.bootstrap=YES';")
                    self.assertEqual(item["command"], expected)
                    self.assertTrue(item["sql"])
                    self.assertIsNone(item["argv"])
                    self.assertFalse(item["runnable"])
                    self.assertEqual(item["requires_ack"], "no_separate_bootstrap")
                    if not exposed:
                        default = recovery.commands(target, engine, product, installation(engine))
                        self.assertEqual(self.row(default, "bootstrap_sql")["command"], expected)

    def test_needs_manual_edits_and_read_only_checks_are_never_runnable(self):
        found = self.scenarios()
        edit = next(item for item in found["edit"] if "interactive editor" in (item["needs"] or ""))
        self.assertIsNone(edit["command"])
        self.assertFalse(edit["runnable"])
        for row_id in ("read_grastate", "read_gvwstate"):
            item = self.row(found["raw"], row_id)
            self.assertEqual(item["argv"][:2], ["cat", "--"])
            self.assertFalse(item["runnable"])
            self.assertIn("cat is not one of the programs", item["runnable_reason"])
        check = self.row(found["pxc"], "check_bootstrap_unit")
        self.assertEqual(check["argv"], ["systemctl", "is-enabled", "--", "mysql@bootstrap.service"])
        self.assertFalse(check["runnable"])
        self.assertIn("Read-only", check["runnable_reason"])

    def test_hostile_values_never_reach_a_runnable_row(self):
        name = "db-1; $(id)"
        for item in self.commands(node(name)):
            self.assertFalse(any(name in part for part in item["argv"] or []))

    def test_argv_problem_and_the_sudo_prefix(self):
        self.assertIsNone(recovery.argv_problem(["systemctl", "start", "--", "mariadb.service"]))
        self.assertIsNone(recovery.argv_problem(["sudo", "-n", "--", "systemctl", "start", "--", "mariadb.service"]))
        self.assertIsNone(recovery.argv_problem(("sudo", "-n", "--", "galera_new_cluster")))
        self.assertIsNone(recovery.argv_problem(["mysqld", "--user=a", "--wsrep-start-position=%s:1" % HISTORY]))
        self.assertIsNone(recovery.argv_problem(["mariadbd", "x" * 4096]))
        refused = [
            None, "systemctl", [], [""], ["sudo"], ["sudo", "-n"], ["sudo", "-n", "--"],
            ["sudo", "systemctl", "start"], ["sudo", "--", "systemctl"], ["sudo", "-S", "--", "systemctl"],
            ["sudo", "-n", "-u", "root", "--", "systemctl"], ["sudo", "-n", "--", "sudo", "-n", "--", "systemctl"],
            ["sudo", "-n", "--", "bash", "-c", "id"], ["bash", "-c", "id"], ["cat", "--", "/etc/passwd"],
            ["/usr/sbin/mysqld", "--wsrep-recover"], ["systemctl", "start", "--", "a b.service"],
            ["systemctl", "start", "--", "x$(id).service"], ["systemctl", "start", "--", "x;id"],
            ["systemctl", "start", "--", "x\n"], ["systemctl", "start", "--", "x'y"], ["systemctl", "x" * 4097],
            ["mariadbd", "--wsrep-recover", 7], ["systemctl", "start", "--", "\u96ea.service"],
        ]
        for argv in refused:
            with self.subTest(argv=argv):
                problem = recovery.argv_problem(argv)
                self.assertIsInstance(problem, str)
                self.assertTrue(problem.endswith("."))

    def test_leading_equals_is_never_shell_neutral(self):
        for value in ("=", "=mysqld", "=root/bin/program"):
            with self.subTest(value=value):
                self.assertIsNone(recovery.RUNNABLE.fullmatch(value))
                self.assertIn("starts with =", recovery.argv_problem(["mysqld", value]))
                self.assertIn("starts with =", recovery.argv_problem(["sudo", "-n", "--", "mysqld", value]))
        self.assertIsNone(recovery.argv_problem(["mysqld", "--datadir=/var/lib/mysql"]))

    def test_recovery_requires_the_server_account_or_explicit_sudo(self):
        for engine, product in (("mariadb", "galera"), ("mysql", "pxc")):
            install = installation(engine)
            for ssh_user in (None, "operator", "root", "DBADMIN"):
                with self.subTest(engine=engine, ssh_user=ssh_user):
                    rows = recovery.commands(node("db-1", install=install), engine, product, install,
                                             ssh_user=ssh_user)
                    recover = self.row(rows, "recover")
                    self.assertFalse(recover["runnable"])
                    self.assertIn("mysqld uses --user=dbadmin only when started as root; without sudo",
                                  recover["runnable_reason"])
                    self.assertIn("write the data directory as that user", recover["runnable_reason"])
                    if ssh_user:
                        self.assertIn("run as %s" % ssh_user, recover["runnable_reason"])
            rows = recovery.commands(node("db-1", install=install), engine, product, install,
                                     ssh_user="dbadmin")
            self.assertTrue(self.row(rows, "recover")["runnable"])

    def test_recovery_sudo_opt_in_builds_the_exact_prefix_and_display(self):
        for ssh_user in (None, "operator", "dbadmin"):
            with self.subTest(ssh_user=ssh_user):
                rows = recovery.commands(node("db-1"), "mariadb", "galera", installation(),
                                         ssh_user=ssh_user, sudo=True)
                recover = self.row(rows, "recover")
                self.assertTrue(recover["runnable"], recover["runnable_reason"])
                self.assertEqual(recover["argv"][:4], ["sudo", "-n", "--", "mariadbd"])
                self.assertIsNone(recovery.argv_problem(recover["argv"]))
                self.assertEqual(recover["command"], " ".join(shlex.quote(part) for part in recover["argv"]))
                self.assertEqual(self.row(rows, "read_grastate")["argv"][0], "cat")

    def test_missing_ssh_user_withholds_recovery_and_sudo_requires_a_boolean(self):
        recover = self.row(self.commands(node("db-1")), "recover")
        self.assertFalse(recover["runnable"])
        self.assertIn("remote login", recover["runnable_reason"])
        for sudo in ("yes", 1, [], None):
            with self.subTest(sudo=sudo):
                with self.assertRaises(ValueError):
                    recovery.commands(node("db-1"), "mariadb", "galera", installation(), sudo=sudo)

    def test_sudo_does_not_bypass_other_run_mode_restrictions(self):
        install = installation(kind="mysqld")
        target = self.selected([node("db-1", safe_to_bootstrap=True)], install)
        rows = recovery.commands(target, "mariadb", "galera", install, sudo=True)
        self.assertFalse(self.row(rows, "bootstrap")["runnable"])
        self.assertIn("foreground", self.row(rows, "bootstrap")["runnable_reason"])
        install = installation(datadir="/srv/data with spaces")
        with self.assertRaises(ValueError):
            recovery.commands(node("db-1", install=install), "mariadb", "galera", install, sudo=True)

    def test_every_runnable_row_explains_the_remote_path(self):
        for label, rows in self.scenarios().items():
            for row in rows:
                if row["runnable"]:
                    with self.subTest(label=label, row=row["id"]):
                        text = " ".join(str(row.get(key) or "") for key in ("runnable_reason", "note"))
                        self.assertIn("remote login's PATH", text)
                        self.assertIn("/usr/sbin", text)
        rows = recovery.commands(node("db-1"), "mariadb", "galera", installation(), sudo=True)
        self.assertIn("remote login's PATH", self.row(rows, "recover")["runnable_reason"])

    def test_command_rows_use_only_fields_allowed_by_the_published_schema(self):
        schema_path = Path(__file__).resolve().parents[1] / "docs" / "schemas" / "galera-recovery-1.0.json"
        fields = set(json.loads(schema_path.read_text(encoding="utf-8"))["$defs"]["command"]["properties"])
        for label, rows in self.scenarios().items():
            for row in rows:
                with self.subTest(label=label, row=row["id"]):
                    self.assertLessEqual(set(row), fields)

    def test_mariadb_helper_explains_that_it_restarts_a_running_server(self):
        row = self.row(self.scenarios()["helper"], "bootstrap")
        self.assertIn("galera_new_cluster restarts mariadb.service: if this server is running, "
                      "it is stopped and started as a new Primary component.", row["purpose"])


PRINTED_OPTIONS = (
    # Synthetic, in gu::Config::print's "key = value; " form (not a live capture).
    "base_dir = /var/lib/mysql/; base_host = 10.0.0.1; base_port = 4567; debug = no; "
    "evs.view_forget_timeout = PT24H; gcache.size = 128M; gmcast.listen_addr = tcp://0.0.0.0:4567; "
    "pc.announce_timeout = PT3S; pc.ignore_quorum = false; pc.ignore_sb = false; pc.recovery = true; "
    "socket.ssl = NO; "
)


class ProviderFactsTests(unittest.TestCase):
    def test_printed_provider_configuration(self):
        self.assertEqual(recovery.provider_facts(PRINTED_OPTIONS),
                         {"base_dir": "/var/lib/mysql", "pc.recovery": True,
                          "pc.ignore_sb": False, "pc.ignore_quorum": False})

    def test_every_galera_boolean_form_and_nothing_else(self):
        true_forms = ("1", "Y", "y", "on", "ON", "yes", "Yes", "yep", "true", "TRUE", "sure", "yeah")
        false_forms = ("0", "N", "n", "no", "No", "off", "OFF", "none", "nope", "false", "False")
        unknown = ("", "t", "f", "2", "-1", "yess", "enabled", "tru e", "\uff34\uff32\uff35\uff25",
                   "\u0131", "true.", "01", "Ｙ", "y\u0301")
        for value, expected in ([(v, True) for v in true_forms] + [(v, False) for v in false_forms]
                                + [(v, None) for v in unknown]):
            with self.subTest(value=value):
                facts = recovery.provider_facts("pc.ignore_sb = %s; pc.recovery =\t%s\t; " % (value, value))
                self.assertIs(facts["pc.ignore_sb"], expected)
                self.assertIs(facts["pc.recovery"], expected)

    def test_unknown_when_absent_duplicated_cut_off_or_escaped(self):
        cases = {
            "": None,
            "debug = no; ": None,
            "pc.ignore_sb = no; pc.ignore_sb = no; ": None,
            "socket.ssl_key = /x; pc.ignore_sb = no; " + PRINTED_OPTIONS: None,
            "pc.ignore_sb = no": None,
            "pc.ignore_sb = no; pc.ignore_sb = ye": None,
            "pc.ignore_sb = n\\o; ": None,
            "pc.ignore_sb = no = yes; ": None,
            "pc.ignore_sb; ": None,
            "PC.IGNORE_SB = no; ": None,
            "pc.recovery = no; pc.ignore_sb = no; ": None,
            "pc.ignore_sb = no; stray; ": None,
            "pc.ignore_sb = no; ": False,
            "  pc.ignore_sb\t=\tno ;  ": False,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertIs(recovery.provider_facts(text)["pc.ignore_sb"], expected)

    def test_base_dir_must_be_a_checked_absolute_path(self):
        for value in ("relative", "/var/lib/../mysql", "/tmp/a b", "/tmp/$(id)", "/tmp/x;id", "/tmp/\u96ea", ""):
            with self.subTest(value=value):
                self.assertIsNone(recovery.provider_facts("base_dir = %s; " % value)["base_dir"])
        # In the full printed text, a value holding "; key = value" breaks the key order.
        for value in ("/tmp/x;id", "/a; zz = b", "/a; base_host = b", "/a;pc.ignore_sb = no"):
            with self.subTest(value=value):
                facts = recovery.provider_facts(PRINTED_OPTIONS.replace("/var/lib/mysql/", value))
                self.assertEqual(set(facts.values()), {None})
        self.assertEqual(recovery.provider_facts("base_dir = /srv/provider; ")["base_dir"], "/srv/provider")

    def test_hostile_and_long_text_is_bounded(self):
        unknown = dict.fromkeys(("base_dir", "pc.recovery", "pc.ignore_sb", "pc.ignore_quorum"))
        for text in (None, 7, b"pc.ignore_sb = no; ", "pc.ignore_sb = no;\x00 ",
                     PRINTED_OPTIONS + "x" * 70000, ";" * (2 * 1024 * 1024)):
            with self.subTest(text=repr(text)[:40]):
                self.assertEqual(recovery.provider_facts(text), unknown)
        padded = PRINTED_OPTIONS + "zz.x = %s; " % ("y" * 60000)
        self.assertIs(recovery.provider_facts(padded)["pc.ignore_quorum"], False)
        many = "".join("a%05d = b; " % index for index in range(5000)) + "pc.recovery = no; "
        self.assertIs(recovery.provider_facts(many)["pc.recovery"], False)
        facts = recovery.provider_facts(PRINTED_OPTIONS)
        self.assertEqual(sorted(facts), sorted(unknown))
        self.assertNotIn("128M", str(facts))


ATTEMPT = "Q2xhdWRlLXRlc3QtMDAx_-"


class EnvelopeTests(unittest.TestCase):
    def test_display_command_ends_with_the_marker(self):
        argv = ["mariadbd", "--wsrep-recover", "--disable-log-error"]
        self.assertEqual(recovery.paste_envelope(ATTEMPT, argv),
                         'mariadbd --wsrep-recover --disable-log-error; echo "myflames-attempt %s exit=$?"' % ATTEMPT)
        self.assertEqual(recovery.paste_envelope(ATTEMPT, ["systemctl", "start", "--", r"a\x2d1.service"]),
                         "systemctl start -- 'a\\x2d1.service'; echo \"myflames-attempt %s exit=$?\"" % ATTEMPT)

    def test_envelope_refuses_bad_ids_and_argv(self):
        for attempt in ("", "a b", "$(id)", 'x"y', "x`y", "x;y", "x" * 129, None, 7):
            with self.subTest(attempt=attempt):
                with self.assertRaises(ValueError):
                    recovery.paste_envelope(attempt, ["mariadbd"])
                with self.assertRaises(ValueError):
                    recovery.parse_envelope("myflames-attempt x exit=0", attempt)
        for argv in (None, [], "mariadbd", [""], ["mariadbd", "a\nb"], ["mariadbd", "a\rb"], ["x\x00"], [1]):
            with self.subTest(argv=argv):
                with self.assertRaises(ValueError):
                    recovery.paste_envelope(ATTEMPT, argv)

    def test_marker_present_is_stripped_and_feeds_parse_recovered_position(self):
        body = recovery_log("%s:150" % HISTORY).rstrip("\n")
        text = body + "\nmyflames-attempt %s exit=0\n\n" % ATTEMPT
        parsed, code = recovery.parse_envelope(text, ATTEMPT)
        self.assertEqual((parsed, code), (body, 0))
        attempt = {"id": ATTEMPT, "program": "mariadbd", "complete": True, "exit_code": code}
        self.assertEqual(recovery.parse_recovered_position(parsed, attempt),
                         {"uuid": HISTORY, "seqno": 150, "gtid": None})

    def test_nonzero_exit_passes_through_and_stays_unusable(self):
        body = recovery_log("%s:150" % HISTORY).rstrip("\n")
        parsed, code = recovery.parse_envelope(body + "\nmyflames-attempt %s exit=1" % ATTEMPT, ATTEMPT)
        self.assertEqual(code, 1)
        self.assertEqual(recovery.parse_envelope("myflames-attempt %s exit=255" % ATTEMPT, ATTEMPT), ("", 255))
        attempt = {"id": ATTEMPT, "program": "mariadbd", "complete": True, "exit_code": code}
        self.assertEqual(recovery.parse_recovered_position(parsed, attempt),
                         {"uuid": None, "seqno": None, "gtid": None})

    def test_crlf_and_the_pasted_command_line_are_tolerated(self):
        command = recovery.paste_envelope(ATTEMPT, ["mariadbd", "--wsrep-recover"])
        text = "$ %s\r\nline one\r\nmyflames-attempt %s exit=0 \r\n\r\n" % (command, ATTEMPT)
        self.assertEqual(recovery.parse_envelope(text, ATTEMPT), ("$ %s\nline one" % command, 0))

    def test_refusals(self):
        line = "myflames-attempt %s exit=0" % ATTEMPT
        cases = {
            "missing": "WSREP: Recovered position: %s:150\n" % HISTORY,
            "empty": "",
            "doubled": "%s\n%s\n" % (line, line),
            "forged in a line": "[Note] %s\n%s\n" % (line, line),
            "another id first": "myflames-attempt other exit=0\n%s\n" % line,
            "wrong id": "body\nmyflames-attempt other-attempt exit=0\n",
            "not last": "%s\nlater output\n" % line,
            "leading text": "x %s\n" % line,
            "bad status": "myflames-attempt %s exit=256\n" % ATTEMPT,
            "word status": "myflames-attempt %s exit=$?\n" % ATTEMPT,
            "negative status": "myflames-attempt %s exit=-1\n" % ATTEMPT,
            "oversize": "x" * recovery.MAX_TEXT_BYTES + "\n" + line,
            "multibyte oversize": "\u96ea" * (recovery.MAX_TEXT_BYTES // 3 + 1) + "\n" + line,
            "nul": "a\x00\n" + line,
        }
        for label, text in cases.items():
            with self.subTest(label=label):
                with self.assertRaises(ValueError) as caught:
                    recovery.parse_envelope(text, ATTEMPT)
                self.assertTrue(str(caught.exception).endswith("."))
        with self.assertRaises(ValueError):
            recovery.parse_envelope(None, ATTEMPT)


LOCAL = {"state_uuid": HISTORY, "last_committed": "1234", "gcomm_uuid": MEMBERS[0]}
PEER_OUTCOMES = ("outside_view", "unproved_membership", "duplicate_of", "unproved",
                 "mismatch", "no_password", "not_galera", "failed")


def peer(name, seqno=1234, outcome="read", status="non-Primary", history=HISTORY, uuid=MEMBERS[1],
         profile=None, message=None, incomplete=()):
    return {"profile_id": profile or "profile-" + name, "profile_name": "saved " + name,
            "member_name": name if outcome in ("read", "skipped_active") else None,
            "node_uuid": uuid if outcome in ("read", "skipped_active") else None,
            "outcome": outcome, "message": message or "%s: read from one backend." % name,
            "cluster_status": status, "last_committed": seqno,
            "metrics": {"local_state_uuid": history}, "incomplete": list(incomplete)}


def member(name, uuid, profile=None):
    return {"name": name, "uuid": uuid, "profile_id": profile}


class BootstrapGuardTests(unittest.TestCase):
    def guard(self, peers, members=(), local=None):
        return recovery.bootstrap_guard(dict(LOCAL) if local is None else local, list(peers), list(members))

    def test_unrelated_incomplete_metrics_do_not_hide_a_higher_committed_position(self):
        for incomplete in (["wsrep_ready"], ["wsrep_flow_control_paused"], ["wsrep_last_committed"]):
            with self.subTest(incomplete=incomplete):
                result = self.guard([peer("galera-2", 1240, incomplete=incomplete)])
                self.assertEqual(result["refuse"],
                                 ["galera-2 is ahead: seqno 1240, this node 1234. Bootstrap galera-2 instead."])
                self.assertEqual(result["warn"], [])
                self.assertIs(result["positions"][0]["complete"], False)

    def test_missing_position_fields_remain_uncompared_with_other_metrics_complete(self):
        for row in (peer("galera-2", None), peer("galera-2", 1240, history=None)):
            with self.subTest(row=row):
                result = self.guard([row])
                self.assertEqual(result["refuse"], [])
                self.assertEqual(result["compared"], 1)
                self.assertIs(result["positions"][0]["complete"], False)

    def test_undefined_committed_position_has_a_specific_warning(self):
        for seqno in (-1, "-1"):
            with self.subTest(seqno=seqno):
                result = self.guard([peer("galera-2", seqno)])
                self.assertEqual(result["warn"], ["galera-2 reports no committed position "
                                                  "(wsrep_last_committed -1) and was not compared."])
                self.assertEqual(result["refuse"], [])

    def test_review_positions_bind_history_and_completeness_independently(self):
        row = peer("galera-2", 1200)
        original = copy.deepcopy(self.guard([row])["positions"])
        self.assertEqual(original[0]["state_uuid"], HISTORY)
        self.assertIs(original[0]["complete"], True)
        for history in (OTHER_HISTORY, None):
            with self.subTest(history=history):
                changed = copy.deepcopy(row)
                changed["metrics"]["local_state_uuid"] = history
                self.assertNotEqual(original, self.guard([changed])["positions"])
        row["incomplete"] = ["wsrep_ready"]
        changed = self.guard([row])["positions"]
        self.assertEqual(changed[0]["state_uuid"], HISTORY)
        self.assertIs(changed[0]["complete"], False)
        self.assertNotEqual(original, changed)

    def test_a_saved_route_to_another_node_leaves_the_expected_member_unread(self):
        result = self.guard([peer("galera-3", 1200, profile="p2", uuid=MEMBERS[2])],
                            [member("galera-2", MEMBERS[1], "p2")])
        self.assertEqual(result["refuse"], [])
        self.assertEqual(len(result["warn"]), 1)
        for text in ("galera-2 was not compared", "galera-3", MEMBERS[1], MEMBERS[2]):
            self.assertIn(text, result["warn"][0])
        self.assertEqual((result["compared"], result["known"]), (2, 3))

    def test_matching_profile_without_matching_node_identity_cannot_cover_a_member(self):
        for peer_uuid, member_uuid in ((None, MEMBERS[1]), (MEMBERS[2], None)):
            with self.subTest(peer_uuid=peer_uuid, member_uuid=member_uuid):
                result = self.guard([peer("reported node", 1200, profile="p2", uuid=peer_uuid)],
                                    [member("galera-2", member_uuid, "p2")])
                self.assertTrue(any("galera-2 was not compared" in text for text in result["warn"]))
                self.assertGreaterEqual(result["known"], 2)

    def test_node_identity_matches_across_profiles_and_restart_incarnations(self):
        restarted_uuid = MEMBERS[1][:19] + "ffff-" + MEMBERS[1][24:]
        result = self.guard([peer("galera-2", 1200, uuid=restarted_uuid, profile="another-route")],
                            [member("galera-2", MEMBERS[1], "p2")])
        self.assertEqual((result["refuse"], result["warn"]), ([], []))
        self.assertEqual((result["compared"], result["known"]), (2, 2))

    def test_unread_observation_cannot_cover_the_uuid_of_a_component_member(self):
        for outcome in PEER_OUTCOMES:
            row = peer("galera-2", 1200, outcome=outcome, profile="unrelated-route")
            row["node_uuid"] = MEMBERS[1]
            with self.subTest(outcome=outcome):
                result = self.guard([row], [member("galera-2", MEMBERS[1], "p2")])
                self.assertEqual(result["positions"], [])
                self.assertEqual(result["compared"], 1)
                self.assertIn("galera-2 was not compared: its saved connection was not read.", result["warn"])

    def test_primary_refuses_for_every_outcome_without_comparing_unread_rows(self):
        for outcome in PEER_OUTCOMES:
            with self.subTest(outcome=outcome):
                result = self.guard([peer("galera-2", 99999, outcome=outcome, status="Primary",
                                          history=OTHER_HISTORY)])
                self.assertEqual(result["refuse"],
                                 ["saved galera-2 reports Primary. Bootstrapping this node would split the cluster."])
                self.assertEqual(result["positions"], [])
                self.assertEqual(result["compared"], 1)

    def test_active_primary_says_bootstrap_is_no_longer_needed(self):
        row = peer("galera-1", status="Primary", outcome="skipped_active", uuid=MEMBERS[0])
        self.assertEqual(self.guard([row])["refuse"],
                         ["This node is in a Primary component again; Bootstrap is not needed."])

    def test_receive_queue_blocks_local_and_compared_nodes(self):
        for queued in (1, "9", (1 << 63) - 1):
            with self.subTest(queued=queued):
                result = self.guard([], local=dict(LOCAL, recv_queue=queued))
                self.assertEqual(result["refuse"], ["This node is still applying %s queued write sets; "
                                                    "wait until it reaches 0, then review again." % queued])
                row = peer("galera-2", 1200, incomplete=["wsrep_ready"])
                row["metrics"]["local_recv_queue"] = queued
                result = self.guard([row])
                self.assertEqual(result["refuse"], ["galera-2 is still applying %s queued write sets; "
                                                    "wait until it reaches 0, then review again." % queued])

    def test_zero_or_missing_queue_allows_and_unread_queues_never_compare(self):
        for queued in (None, 0, "0"):
            row = peer("galera-2", 1200)
            row["metrics"]["local_recv_queue"] = queued
            with self.subTest(queued=queued):
                self.assertEqual(self.guard([row], local=dict(LOCAL, recv_queue=queued))["refuse"], [])
        for outcome in PEER_OUTCOMES:
            row = peer("galera-2", 99999, outcome=outcome, history=OTHER_HISTORY)
            row["metrics"]["local_recv_queue"] = 9
            with self.subTest(outcome=outcome):
                self.assertEqual(self.guard([row])["refuse"], [])

    def test_ahead_member_inside_the_component_has_a_specific_reason(self):
        result = self.guard([peer("galera-2", 1240)], [member("galera-2", MEMBERS[1], "profile-galera-2")])
        self.assertEqual(len(result["refuse"]), 1)
        self.assertIn("galera-2 in this component is ahead", result["refuse"][0])
        self.assertIn("Galera would keep its state", result["refuse"][0])

    def test_counts_include_this_node_and_deduplicate_proved_routes_by_uuid(self):
        peers = [peer("galera-1", uuid=MEMBERS[0], outcome="skipped_active"),
                 peer("galera-2", 1200), peer("second route", 1200)]
        members = [member("galera-1", MEMBERS[0]), member("galera-2", MEMBERS[1]),
                   member("galera-3", MEMBERS[2])]
        result = self.guard(peers, members)
        self.assertEqual((result["compared"], result["known"]), (2, 3))
        result = self.guard([peer("galera-2", outcome="failed", profile="p2")],
                            [member("galera-2", MEMBERS[1], "p2")])
        self.assertEqual((result["compared"], result["known"]), (1, 2))
        result = self.guard([peer("unknown route", outcome="failed")])
        self.assertEqual((result["compared"], result["known"]), (1, 2))

    def test_peer_ahead_refuses_and_names_it(self):
        result = self.guard([peer("galera-2", 1240)])
        self.assertEqual(result["refuse"], ["galera-2 is ahead: seqno 1240, this node 1234. Bootstrap galera-2 instead."])
        self.assertEqual(result["positions"], [{"profile_id": "profile-galera-2", "gcomm_uuid": MEMBERS[1],
                                                "last_committed": "1240", "cluster_status": "non-Primary",
                                                "state_uuid": HISTORY, "complete": True}])

    def test_behind_and_equal_peers_allow(self):
        for seqno in (1200, 1234, "1234", "0"):
            with self.subTest(seqno=seqno):
                result = self.guard([peer("galera-2", seqno)], [member("galera-2", MEMBERS[1], "profile-galera-2")])
                self.assertEqual((result["refuse"], result["warn"]), ([], []))
                self.assertEqual(result["positions"][0]["last_committed"], str(int(seqno)))

    def test_primary_peer_refuses(self):
        result = self.guard([peer("galera-2", 10, status="Primary")])
        self.assertEqual(result["refuse"], ["galera-2 reports Primary. Bootstrapping this node would split the cluster."])

    def test_other_history_refuses(self):
        result = self.guard([peer("galera-2", 10, history=OTHER_HISTORY)])
        self.assertEqual(len(result["refuse"]), 1)
        self.assertIn("galera-2 has another history", result["refuse"][0])
        self.assertIn(OTHER_HISTORY, result["refuse"][0])

    def test_unread_outcomes_warn_with_their_reason_and_never_compare(self):
        for outcome in PEER_OUTCOMES:
            with self.subTest(outcome=outcome):
                row = peer("galera-2", 99999, outcome=outcome, history=OTHER_HISTORY,
                           message="This saved connection could not be read.")
                result = self.guard([row])
                self.assertEqual(result["refuse"], [])
                self.assertEqual(result["positions"], [])
                self.assertEqual(result["warn"], ["saved galera-2 was not compared. This saved connection could not be read."])

    def test_component_member_without_saved_connection_warns(self):
        result = self.guard([peer("galera-2", 10)], [member("galera-1", MEMBERS[0], "profile-galera-1"),
                                                     member("galera-2", MEMBERS[1], "profile-galera-2"),
                                                     member("galera-3", MEMBERS[2])])
        self.assertEqual(result["refuse"], [])
        self.assertEqual(result["warn"], ["galera-3 was not compared: no saved connection in this topology."])

    def test_member_with_a_profile_but_no_row_and_unread_member_warn_once(self):
        result = self.guard([peer("galera-3", outcome="failed", profile="p3", message="Timed out")],
                            [member("galera-2", MEMBERS[1], "p2"), member("galera-3", MEMBERS[2], "p3")])
        self.assertEqual(result["warn"], ["saved galera-3 was not compared. Timed out.",
                                          "galera-2 was not compared: its saved connection was not read."])

    def test_sequence_numbers_beyond_two_to_the_53_compare_exactly(self):
        local = dict(LOCAL, last_committed=str(2 ** 53))
        self.assertEqual(float(2 ** 53), float(2 ** 53 + 1))
        ahead = self.guard([peer("galera-2", 2 ** 53 + 1)], local=local)
        self.assertEqual(ahead["refuse"], ["galera-2 is ahead: seqno 9007199254740993, this node 9007199254740992. "
                                           "Bootstrap galera-2 instead."])
        self.assertEqual(ahead["positions"][0]["last_committed"], "9007199254740993")
        self.assertEqual(self.guard([peer("galera-2", str(2 ** 53 + 1))], local=local)["refuse"],
                         ahead["refuse"])
        self.assertEqual(self.guard([peer("galera-2", str(2 ** 53))], local=local)["refuse"], [])
        top = dict(LOCAL, last_committed=str(2 ** 63 - 2))
        self.assertEqual(len(self.guard([peer("galera-2", 2 ** 63 - 1)], local=top)["refuse"]), 1)

    def test_empty_peers_and_members(self):
        self.assertEqual(self.guard([]), {"refuse": [], "warn": [], "positions": [], "compared": 1, "known": 1})

    def test_this_node_is_not_compared_with_itself(self):
        mine = peer("galera-1", 1234, outcome="skipped_active", uuid=MEMBERS[0])
        result = self.guard([mine], [member("galera-1", MEMBERS[0], "profile-galera-1")])
        self.assertEqual((result["refuse"], result["warn"]), ([], []))
        self.assertEqual(result["positions"][0]["gcomm_uuid"], MEMBERS[0])
        moved = self.guard([peer("galera-1", 1234, outcome="skipped_active", uuid=MEMBERS[2])])
        self.assertEqual(len(moved["refuse"]), 1)
        self.assertIn("another node", moved["refuse"][0])

    def test_incomplete_or_unknown_peer_positions_warn(self):
        for row in (peer("galera-2", None), peer("galera-2", True), peer("galera-2", 1.5e3),
                    peer("galera-2", 10, history=None), peer("galera-2", 10, history=NIL)):
            with self.subTest(row=row):
                result = self.guard([row])
                self.assertEqual(result["refuse"], [])
                self.assertEqual(result["warn"], ["galera-2 was not compared: its position was not read completely."])

    def test_unknown_local_position_refuses(self):
        for local in (dict(LOCAL, last_committed="-1"), dict(LOCAL, last_committed=None),
                      dict(LOCAL, last_committed=1234.0), dict(LOCAL, last_committed=True),
                      dict(LOCAL, state_uuid=NIL), {}):
            with self.subTest(local=local):
                self.assertIn("This node's position is unknown", self.guard([], local=local)["refuse"][0])

    def test_rejects_malformed_inputs(self):
        for args in ((None, [], []), (LOCAL, None, []), (LOCAL, [], None), (LOCAL, ["row"], []), (LOCAL, [], ["m"])):
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    recovery.bootstrap_guard(*args)

    def test_hostile_names_are_cleaned(self):
        result = self.guard([peer("galera-2\x1b[31m\u202e", 1240)])
        self.assertNotIn("\x1b", result["refuse"][0])
        self.assertNotIn("\u202e", result["refuse"][0])


class ProjectInvariantTests(unittest.TestCase):
    def test_plain_user_facing_text(self):
        text = Path(recovery.__file__).read_text(encoding="utf-8")
        self.assertNotIn("\u2014", text)
        self.assertNotIn("G" + "Cache", text)
        self.assertNotIn("local/", text)


if __name__ == "__main__":
    unittest.main()
