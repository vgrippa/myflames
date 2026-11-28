"""connector._run_bounded: an output overflow is never a normal completion,
even when the reader records it after the loop's failure check and exits."""
import sys
import threading
import time
import unittest
from unittest import mock

from myflames import connector
from myflames.connector import ConnectorError


class OverflowTests(unittest.TestCase):
    def test_overflow_recorded_after_the_loop_check_still_raises(self):
        # Hold the main thread right after its in-loop failure check (the
        # clock read that follows it) until the child has written past the
        # limit and both readers have recorded the overflow and exited.
        real_monotonic = time.monotonic
        state = {"main_calls": 0, "held": False}

        def held_monotonic():
            if threading.current_thread() is threading.main_thread():
                state["main_calls"] += 1
                if state["main_calls"] >= 2 and not state["held"]:
                    state["held"] = True
                    time.sleep(1.0)
            return real_monotonic()

        argv = [sys.executable, "-c", "import sys; sys.stdout.write('x' * 70000); sys.stdout.flush()"]
        with mock.patch.object(connector.time, "monotonic", side_effect=held_monotonic):
            with self.assertRaises(ConnectorError) as raised:
                connector._run_bounded(argv, timeout=30, stdout_limit=1024, stderr_limit=1024)
        self.assertTrue(state["held"])
        self.assertIn("exceeds the 1024-byte limit", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
