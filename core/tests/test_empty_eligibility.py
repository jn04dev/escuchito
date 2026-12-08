"""Whether Empty pendant may start, as one pure function (ruling 5).

The status snapshot uses it to enable or disable each device's button, and each route
uses it before it starts; the agreement of the two on real state is tested with the
routes (``test_empty_paired``, ``test_empty_recognised``). Here: every reason code comes
from its fact, and the function can never authorise a delete.
"""
import inspect
import unittest
from dataclasses import replace
from unittest import mock

from escuchito_core.capture.device_sync import empty_eligibility as el
from escuchito_core.capture.device_sync import empty_run

READY = el.EmptyFacts(count=4)


class ReasonTest(unittest.TestCase):
    def test_each_fact_gives_its_reason(self):
        cases = {
            "supervisor_down": dict(supervisor_up=False),
            "claiming": dict(claiming=True),
            "run_active": dict(run_active=True),
            "busy": dict(busy=True),
            "not_connected": dict(connected=False),
            "refused_firmware": dict(refused="firmware_refused"),
            "refused_shape": dict(refused="list_shape_refused"),
            "identity_unread": dict(refused="identity_unread"),
            "firmware_unsupported": dict(firmware_ok=False),
            "importing": dict(importing=True),
            "preparing": dict(preparing=True),
            "count_unknown": dict(count=None),
            "count_zero": dict(count=0),
        }
        self.assertEqual(set(cases), set(el.REASONS))
        self.assertIsNone(el.empty_refusal(READY))
        for reason, change in cases.items():
            with self.subTest(reason):
                self.assertEqual(el.empty_refusal(replace(READY, **change)), reason)

    def test_a_ring_era_refusal_is_a_firmware_refusal(self):
        self.assertEqual(el.empty_refusal(replace(READY, refused="unsupported")), "refused_firmware")

    def test_the_paired_links_own_reason_passes_through(self):
        for reason in ("importing", "preparing", "refused_shape", "run_active"):
            self.assertEqual(el.empty_refusal(replace(READY, link_blocked=reason)), reason)

    def test_a_count_is_needed_only_where_the_confirmation_names_it(self):
        # A recognised device's row: its count is read by prepare, on the run's own link.
        self.assertIsNone(el.empty_refusal(el.EmptyFacts(needs_count=False)))
        self.assertEqual(el.empty_refusal(el.EmptyFacts(count=0)), "count_zero")

    def test_the_person_facing_reasons_come_first(self):
        everything = el.EmptyFacts(supervisor_up=False, claiming=True, run_active=True, busy=True,
                                   connected=False, importing=True, count=0)
        self.assertEqual(el.empty_refusal(everything), "supervisor_down")
        self.assertEqual(el.empty_refusal(replace(everything, supervisor_up=False, claiming=False)),
                         "supervisor_down")
        self.assertEqual(el.empty_refusal(replace(everything, supervisor_up=True)), "claiming")


class NeverAuthorisesTest(unittest.TestCase):
    def test_eligibility_never_builds_a_confirmation(self):
        with mock.patch.object(empty_run.EmptyConfirmation, "__init__",
                               side_effect=AssertionError("eligibility built a confirmation")):
            for change in ({}, dict(count=None), dict(count=0), dict(busy=True),
                           dict(needs_count=False)):
                result = el.empty_refusal(replace(READY, **change))
                self.assertTrue(result is None or result in el.REASONS)
        source = inspect.getsource(el)
        self.assertNotIn("EmptyConfirmation", source)
        self.assertNotIn("delete_index_zero", source)
        self.assertNotIn("empty_run", source)
