import os
import threading
import unittest
from unittest.mock import patch
from escuchito_core.runtime import watch_parent


class ParentWatchdogTests(unittest.TestCase):
    def test_reparented_child_stops(self):
        stopped = threading.Event()
        with patch.dict(os.environ, {'ESCUCHITO_PARENT_PID': '1234'}), patch('os.getppid', return_value=1):
            thread = watch_parent(stopped, interval_s=0.001)
            self.assertTrue(stopped.wait(1))
            thread.join(1)
            self.assertFalse(thread.is_alive())

    def test_live_parent_keeps_running(self):
        stopped = threading.Event()
        with patch.dict(os.environ, {'ESCUCHITO_PARENT_PID': '1234'}), patch('os.getppid', return_value=1234):
            thread = watch_parent(stopped, interval_s=0.001)
            self.assertFalse(stopped.wait(0.02))
            stopped.set()
            thread.join(1)

    def test_standalone_role_has_no_watchdog(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(watch_parent(threading.Event()))
