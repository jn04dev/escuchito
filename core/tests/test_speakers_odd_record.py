"""A recording whose review record is not a JSON object is passed over (SPK-1, NFR-6).

``store.deleted`` reads the record to pass over a recording in Deleted or the Trash; one
it cannot read counts as deleted, so the step never writes for it. A record that parses
but is not an object (a list, a number, a string, null) counted as nothing, and the
``.get`` on it stopped every queued recording behind it (``DEFERRED - speakers-engine``
row 6). The sweep (plan 5.2) checks the rule on generated records against the rule as
it stood for an object, which it keeps.
"""

KEYS = ("deleted", "trash_plan", "trashed_at", "title", "summary")
SEEDS = (0, 1, 2, 3, 4)
CASES = 150


def value(rng, depth=0):
    """A JSON value: scalars, and lists and objects up to three deep."""
    kinds = ["null", "bool", "int", "float", "str"] + (["list", "object"] if depth < 3 else [])
    kind = rng.choice(kinds)
    if kind == "null":
        return None
    if kind == "bool":
        return rng.random() < 0.5
    if kind == "int":
        return rng.choice([0, 1, -1, rng.randint(-10 ** 6, 10 ** 6)])
    if kind == "float":
        return rng.choice([0.0, 1.5, rng.uniform(-1e6, 1e6)])
    if kind == "str":
        return rng.choice(["", "x", "2026-11-20T10:00:00+00:00", "null", "{}"])
    if kind == "list":
        return [value(rng, depth + 1) for _ in range(rng.randint(0, 3))]
    return record(rng, depth + 1)


def record(rng, depth=0):
    return {k: value(rng, depth) for k in rng.sample(KEYS, rng.randint(0, len(KEYS)))}


def stored(rng) -> str:
    """What a review record's meta row may hold: an object (most often), another JSON
    value, or text that does not parse."""
    roll = rng.random()
    if roll < 0.6:
        return json.dumps(record(rng))
    if roll < 0.9:
        return json.dumps(value(rng))
    return rng.choice(["{", "[1,", "", "not json", '{"deleted": tru}', "{'deleted': 1}"])


def expected(text: str) -> bool:
    """The rule: an object is deleted as its three fields say; anything else counts as
    deleted, the step never writing for a record it cannot read."""
    try:
        data = json.loads(text)
    except ValueError:
        return True
    if not isinstance(data, dict):
        return True
    return bool(data.get("deleted")) or data.get("trash_plan") is not None or bool(data.get("trashed_at"))

import json
import random
import unittest

from escuchito_core import review
from escuchito_core.speakers import store

from tests._speakers_fakes import SpeakerJobTestCase


class OddRecordTests(SpeakerJobTestCase):
    def test_a_record_that_is_not_an_object_counts_as_deleted(self):
        for value in ("[1]", "5", '"deleted"', "null"):
            with self.subTest(value=value):
                odd = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
                self.conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                                  (review.PREFIX + str(odd), value))
                self.assertTrue(store.deleted(self.conn, odd))

    def test_the_rule_holds_on_generated_records(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])], kept_state="expired")
        for seed in SEEDS + (random.SystemRandom().randrange(2 ** 32),):
            rng = random.Random(seed)
            for case in range(CASES):
                text = stored(rng)
                self.conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                                  (review.PREFIX + str(sid), text))
                try:
                    got = store.deleted(self.conn, sid)
                except Exception as exc:  # noqa: BLE001 - reported with its seed
                    self.fail(f"seed {seed} case {case}: {text!r} raised {exc!r}")
                self.assertEqual(got, expected(text), f"seed {seed} case {case}: {text!r}")

    def test_the_queue_goes_on_past_such_a_recording(self):
        odd = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.conn.execute("INSERT INTO meta(key, value) VALUES (?, ?)", (review.PREFIX + str(odd), "[1]"))
        later = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.step()
        self.assertEqual(self.store.status(later), ("ready", 0))
        self.assertEqual(self.store.status(odd), ("pending", 0))   # never claimed


if __name__ == "__main__":
    unittest.main()
