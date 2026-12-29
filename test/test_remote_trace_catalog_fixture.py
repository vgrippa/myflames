# Copyright 2026 Vinicius Grippa / myflames contributors
# SPDX-License-Identifier: Apache-2.0
"""The browser suites and the how-to recordings mock the list of recordings
from a committed fixture. It is the backend's own list, so names, questions and
limits on screen cannot drift from the app."""
import json
import os
import unittest

from myflames import remote_trace
from test_remote_collect import CollectHarness

FIXTURE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       'apps', 'workspace', 'test', 'fixtures', 'trace-collection-catalog.json')


class CatalogFixtureTest(CollectHarness):
    def test_browser_fixture_is_the_list_the_app_shows(self):
        # Regenerate with: MYFLAMES_WRITE_FIXTURE=1 and this test.
        shown = remote_trace.list_collections({'connection': self._conn_dict()}, self.workspace)['catalog']
        shown = json.loads(json.dumps(shown))
        if os.environ.get('MYFLAMES_WRITE_FIXTURE') == '1':
            with open(FIXTURE, 'w', encoding='utf-8') as handle:
                json.dump(shown, handle, indent=2, ensure_ascii=False)
                handle.write('\n')
        with open(FIXTURE, encoding='utf-8') as handle:
            self.assertEqual(shown, json.load(handle))


if __name__ == '__main__':
    unittest.main()
