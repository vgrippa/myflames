"""Every route whose name says it acts on a server is classified (3.7.0, SA1 hardening H-f).

The "every write" HTTP tests iterate _WRITE_PATHS. A new route that sends a
statement but is missing from that list would skip the review-token, saved
password and outcome-unknown rules without any test noticing. This test reads
every /api/ route literal in the package and requires each action-named route
to be a write path, a SQL outcome path, or a route listed below with the reason
it sends no reviewed statement.
"""
import glob
import os
import re
import unittest

from myflames import ui

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "myflames")
ACTION_NAME = re.compile(r"/(apply|kill|skip|action|run|start|commit|rollback|use|stop|cancel|close|execute|"
                         r"restore|clone|grant|revoke|reset|set)(/|$)|/bulk$")

#: Action-named routes that send no reviewed statement, and why.
NO_REVIEWED_STATEMENT = {
    "/api/client/shell/cancel": "cancels a MySQL Shell download; no server is contacted",
    "/api/files/cancel": "cancels a file transfer; no SQL",
    "/api/live/action/progress": "reads the progress of a running action",
    "/api/live/kill/bulk/prepare": "builds a reviewed batch (reads only) and issues its review token",
    "/api/live/kill/prepare": "builds a reviewed Kill (reads only) and issues its review token",
    "/api/live/replication/skip-loop/stop": "stops myflames' own skip loop thread; sends no statement itself",
    "/api/live/replication/skip/review": "builds a reviewed skip (reads only)",
    "/api/live/start": "starts a background read job for a live view",
    "/api/live/topology/variable/stop": "stops myflames' own rolling change between members",
    "/api/remote/action/plan": "reads the host (read-only SSH and SQL) and issues the reviewed action's review token",
    "/api/review/revoke": "revokes a review token in this process",
    "/api/slow-log/stop": "stops a slow log read",
}


def route_literals():
    routes = set()
    for path in glob.glob(os.path.join(ROOT, "**", "*.py"), recursive=True):
        with open(path, encoding="utf-8") as handle:
            routes.update(re.findall(r"[\"'](/api/[a-z0-9/_-]+[a-z0-9])[\"']", handle.read()))
    return routes


class TestWriteRouteCoverage(unittest.TestCase):
    def test_every_action_route_is_classified(self):
        known = set(ui._WRITE_PATHS) | set(ui._SQL_OUTCOME_PATHS) | set(NO_REVIEWED_STATEMENT)
        unclassified = sorted(r for r in route_literals() if ACTION_NAME.search(r) and r not in known)
        self.assertEqual(unclassified, [], "classify these routes: add them to _WRITE_PATHS, "
                                           "_SQL_OUTCOME_PATHS or NO_REVIEWED_STATEMENT with a reason")

    def test_the_no_statement_list_names_only_live_routes(self):
        stale = sorted(set(NO_REVIEWED_STATEMENT) - route_literals())
        self.assertEqual(stale, [], "remove routes that no longer exist")

    def test_no_write_path_is_also_listed_as_sending_nothing(self):
        self.assertEqual(sorted(set(ui._WRITE_PATHS) & set(NO_REVIEWED_STATEMENT)), [])


if __name__ == "__main__":
    unittest.main()
