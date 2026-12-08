"""build/smoke_app.py: REM-1's removals are proved gone, not just failing (REM-1, plan L03).

A removed method must answer method-not-found (-32601). A removed review action or
settings key must get the core's own refusal (unknown review action, unknown setting) on a
request that is otherwise valid. Any other error, such as a method that is still there and
fails inside, or that refuses its parameters, does not count as removed.

The core here plays the 1.0.0 contract as ``rpc/server.py``, ``app_service.py`` and
``settings.py`` answer it, with ``still`` naming what is still served and ``breaks`` what
is still there but fails. The removals are REM-1's list and the L03 card's (``summary.*``,
``transcripts.list``, ``transcripts.preview``, ``retain_audio``), named here from the spec.
"""
import importlib.util
import unittest
from pathlib import Path

from escuchito_core.rpc.protocol import RpcError

REPO = Path(__file__).resolve().parents[2]
RECORDING = 7


def _load():
    spec = importlib.util.spec_from_file_location("smoke_app", REPO / "build" / "smoke_app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


smoke_app = _load()
METHODS = ("jev.connect", "jev.disconnect", "jev.test", "summary.download", "summary.status",
           "transcripts.decisions", "transcripts.export_decisions", "transcripts.list", "transcripts.preview")
ACTIONS = ("decision", "categories", "categories_auto", "retry_jev", "reviewed", "send", "edit")
KEYS = ("taxonomy", "jev_enabled", "jev_key_source", "jev_key_account", "naming_prompt", "retain_audio")


class Core:
    def __init__(self, still=(), breaks=()):
        self.still, self.breaks = set(still), set(breaks)

    def call(self, method, params=None, **_kwargs):
        if method in self.breaks:
            raise RpcError(-32603, "KeyError: 'state'")
        if method in self.still:
            return {"ok": True}
        if method == "transcripts.review":
            return self.review(params)
        if method == "settings.set":
            return self.settings_set(params)
        raise RpcError(-32601, f"no such method: {method!r}")

    def review(self, params):
        action = params.get("action")
        if type(params.get("id")) is not int or params["id"] != RECORDING:
            raise RpcError(-32603, "AppError: review requires integer id")
        if action in self.breaks:
            raise RpcError(-32603, "AppError: Conversation moved to Trash or cleanup interrupted; retry Empty Deleted")
        if action in self.still or action in ("delete", "restore", "retry"):
            return {"id": RECORDING}
        raise RpcError(-32603, "AppError: unknown review action")

    def settings_set(self, params):
        values = params.get("values")
        if not isinstance(values, dict) or len(values) != 1:
            raise RpcError(-32603, "AppError: settings.set requires values object")
        (key, value), = values.items()
        if key in self.breaks:
            raise RpcError(-32603, f"ValueError: {key} must be a boolean")
        if key in self.still:
            return {key: value}
        raise RpcError(-32603, f"ValueError: unknown setting(s): {key}")


class RefusedTest(unittest.TestCase):
    def test_a_method_the_core_does_not_have_is_refused(self):
        self.assertTrue(smoke_app.refused(Core().call, "jev.test", {"id": RECORDING}))

    def test_a_present_method_that_fails_inside_is_not_refused(self):
        self.assertFalse(smoke_app.refused(Core(breaks={"jev.test"}).call, "jev.test", {"id": RECORDING}))

    def test_a_present_review_action_that_refuses_its_request_is_not_refused(self):
        core = Core(breaks={"send"})
        self.assertFalse(smoke_app.refused(core.call, "transcripts.review", {"id": RECORDING, "action": "send"},
                                           message="unknown review action"))


class EveryRemovalTest(unittest.TestCase):
    def test_a_core_as_rem1_leaves_it_passes_on_otherwise_valid_requests(self):
        self.assertEqual(smoke_app.removal_failures(Core().call, RECORDING), [])

    def test_each_removal_still_served_or_failing_inside_is_reported(self):
        for name in METHODS + ACTIONS + KEYS:
            for core in (Core(still={name}), Core(breaks={name})):
                with self.subTest(name=name, still=bool(core.still)):
                    failures = smoke_app.removal_failures(core.call, RECORDING)
                    self.assertEqual(len(failures), 1, failures)
                    self.assertIn(name, failures[0])


if __name__ == "__main__":
    unittest.main()
