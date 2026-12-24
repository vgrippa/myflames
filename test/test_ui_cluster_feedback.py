"""Cluster API feedback reflects the evidence and limits of its own read or plan."""
import os
import tempfile
import types
import unittest
from unittest import mock

from myflames import cluster, galera_window, ui
from myflames.workspace_store import WorkspaceStore
import test_cluster_pxc_actions as pxc


class ClusterFeedbackTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        environment = mock.patch.dict(os.environ, HOME=self.temp.name,
                                      USERPROFILE=self.temp.name,
                                      MYFLAMES_SECRET_BACKEND="vault")
        environment.start()
        self.addCleanup(environment.stop)
        self.workspace = types.SimpleNamespace(
            store=WorkspaceStore(os.path.join(self.temp.name, "workspace.sqlite3")))
        self.connection = {"host": "127.0.0.1", "port": 34101,
                           "user": "mf_admin", "password": "test-password"}

    def test_maintenance_progress_uses_the_reviewed_send_limit(self):
        for period in (0, 600):
            with self.subTest(period=period):
                conn = pxc.PxcConnection(period=str(period), after_mode="MAINTENANCE")
                with mock.patch("myflames.connector.MySQLConnection", return_value=conn):
                    report = cluster.read_status(conn)
                    review = ui.api_response("/api/live/cluster/plan", {
                        "connection": self.connection, "action": "maint_on",
                        "member_key": pxc.local(report)["key"],
                    }, self.workspace)
                    plan = dict(review)
                    token = plan.pop("review_token")
                    progress_id = "maintenance-progress-%03d" % period
                    result = ui.api_response("/api/live/cluster/action", {
                        "connection": self.connection, "plan": plan,
                        "review_token": token, "confirmed": True,
                        "typed": plan.get("typed_guard"), "progress_id": progress_id,
                    }, self.workspace)
                self.assertEqual(result["status"], "done", result)
                self.assertEqual(conn.timeouts, [period + 30])
                progress = ui.api_response("/api/live/action/progress", {
                    "progress_id": progress_id,
                }, self.workspace)
                self.assertEqual(progress["timeout_s"], plan["timeout_s"])
                self.assertEqual(progress["timeout_s"], period + 30)
                self.assertIsNone(progress.get("idle_timeout_s"))

    def read_window(self, replacement):
        class AvailableWindow(dict):
            _available = True

        sample = AvailableWindow(schema=galera_window.SCHEMA_VERSION, findings=[], notes=[])
        with mock.patch("myflames.connector.MySQLConnection"), \
                mock.patch.object(galera_window, "sample_window", return_value=sample), \
                mock.patch.object(galera_window, "superseded_findings", replacement, create=True):
            result = ui.api_response("/api/live/cluster/window", {
                "connection": self.connection,
            }, self.workspace)
        return sample, result

    def test_window_supersedes_only_the_judgments_the_sampler_computed(self):
        for replacements in ([], ["flow_control"], ["cert_failures"],
                             ["flow_control", "cert_failures"]):
            with self.subTest(replacements=replacements):
                superseded = mock.Mock(return_value=replacements)
                sample, result = self.read_window(superseded)
                self.assertTrue(result["available"])
                self.assertEqual(result["supersedes"], replacements)
                superseded.assert_called_once_with(sample)

    def test_window_without_supersession_helper_preserves_cumulative_findings(self):
        # An absent helper and an explicit None both take the compatibility path.
        _, result = self.read_window(None)
        self.assertEqual(result["supersedes"], [])
        with mock.patch.dict(galera_window.__dict__):
            galera_window.__dict__.pop("superseded_findings", None)
            class AvailableWindow(dict):
                _available = True
            with mock.patch("myflames.connector.MySQLConnection"), \
                    mock.patch.object(galera_window, "sample_window", return_value=AvailableWindow()):
                result = ui.api_response("/api/live/cluster/window", {
                    "connection": self.connection,
                }, self.workspace)
        self.assertEqual(result["supersedes"], [])


if __name__ == "__main__":
    unittest.main()
