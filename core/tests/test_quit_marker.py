"""A quit writes PD-4's marker before the session's end, while the worker still runs.

``_shutdown_children`` (a quit: the ``shutdown`` call, or the shell closing the core's
stdin) ends an open session first, which can take up to 15 seconds, then the claim thread,
then stops the supervisor and the worker. The shell kills the core 20 seconds after it
closed its stdin, so the worker can outlive a core killed before it reached the worker's
own stop. The marker is therefore written first, before the session's end: a worker
orphaned there still has its in-flight work reclaimed uncounted (ENG-7, ENG-12). The
worker's own stop writes the marker too, so only a check made before it shows the first
write; this one is made when the session's end starts and when the supervisor is stopped.
"""
import unittest
from unittest.mock import patch

from escuchito_core.asr import attempts
from tests import test_app_service


class SessionEndReached(Exception):
    pass


class QuitMarkerTests(unittest.TestCase):
    make_app = test_app_service.AppServiceTests.make_app

    def marker(self, app):
        return (app.paths.locks_dir / attempts.STOP_MARKER).exists()

    def test_a_quit_writes_the_marker_before_the_session_s_end_and_the_children_s_stops(self):
        app = self.make_app(consent=True)
        app._start_children()
        worker = app.children["worker"]
        seen, stop_child = [], app._stop_child

        def session_end():
            seen.append(("session end", self.marker(app), worker.terminated))
            raise SessionEndReached()

        def recording_stop(role, *args, **kwargs):
            seen.append((f"stop {role}", self.marker(app), worker.terminated))
            return stop_child(role, *args, **kwargs)
        with patch.object(app, "_conn", side_effect=session_end), \
                patch.object(app, "_stop_child", side_effect=recording_stop), \
                self.assertRaises(SessionEndReached):
            app._shutdown_children()
        self.assertEqual(seen, [("session end", True, False), ("stop supervisor", True, False),
                                ("stop worker", True, False)])
        self.assertTrue(worker.terminated)


if __name__ == "__main__":
    unittest.main()
