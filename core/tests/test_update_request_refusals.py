"""``command`` ``shutdown_for_update`` is refused where no stop of the app's worker follows.

The worker acts on the request by exiting 0, which the restart guard (ENG-12) counts and
restarts unless the app announced the stop first (``stop_by_request`` writes PD-4's marker
and expects that worker's exit). Two apps cannot announce it: a client app holds no worker
(its guard watches nothing, so the desktop app's guard restarts the worker the request
stops), and an app whose worker is not running has no worker to expect (the next worker
answers the queued request, and its exit is counted). Both refuse the request, as a client
app refuses ``settings.set``, and nothing is queued or marked.
"""
import unittest

from tests.test_worker_restart import GuardCase


class UpdateRequestRefusalTests(GuardCase):
    def request(self):
        self.requests.append("shutdown_for_update")
        return {"command_id": len(self.requests)}

    def setUp(self):
        super().setUp()
        self.requests = []

    def assertRefused(self, pattern):
        with self.assertRaisesRegex(RuntimeError, pattern):
            self.guard.stop_by_request(self.request)
        self.assertEqual((self.requests, self.marker()), ([], False))

    def test_a_client_app_refuses_the_update_request(self):
        self.client = True
        self.assertRefused("desktop app")

    def test_an_app_whose_worker_has_exited_refuses_the_update_request(self):
        self.children[-1].returncode = -9
        self.assertRefused("no worker is running")
        self.exit(code=-9, after=0.0)   # the crash itself is still restarted and counted
        self.assertEqual((len(self.children), self.guard.restarts), (2, 1))

    def test_an_app_with_no_worker_refuses_the_update_request(self):
        self.children.clear()
        self.assertRefused("no worker is running")

    def test_a_running_worker_is_still_asked_and_its_exit_is_expected(self):
        self.assertEqual(self.guard.stop_by_request(self.request), {"command_id": 1})
        self.assertTrue(self.marker())
        self.exit(code=0)
        self.assertEqual((len(self.children), self.guard.restarts), (1, 0))


if __name__ == "__main__":
    unittest.main()
