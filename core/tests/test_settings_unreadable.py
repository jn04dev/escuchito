"""A hand-edited settings file is refused with ``ValueError``, never another exception.

``load_settings``'s callers (the reconciler, the worker's start, the app) catch
``ValueError`` and ``OSError`` only, so any other exception out of a bad file stops the
reconciler pass on every tick or the role itself. Two such files: a number too large for a
float in ``disk_free_floor_gb`` (``OverflowError`` from ``math.isfinite``), and a document
nested deeper than the JSON parser can recurse (``RecursionError``). The tests sweep
generated values of both kinds, and of their neighbours, through the file and through
``validate`` (which ``settings.set`` uses). Synthetic values only.
"""
import itertools
import json
import tempfile
import unittest
from pathlib import Path

from escuchito_core.settings import Settings, load_settings, settings_path, validate


def _numbers():
    """Every sign and magnitude class a hand edit can write for a number: integers from
    zero to far past a float's range, floats at and past the edges, and non-numbers."""
    for exponent, sign in itertools.product((0, 1, 3, 4, 15, 307, 308, 309, 400, 4000), (1, -1)):
        yield sign * 10 ** exponent
        yield sign * (10 ** exponent - 1)
        yield sign * 10.0 ** min(exponent, 308)
    yield from (0.5, 10000, 10000.0, 10000.5, 1e308, -1e308, 5e-324, float("inf"),
                float("-inf"), float("nan"), True, False, None, "5", [], {})


class LoadRefusalTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="escuchito-settings-")
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)

    def load(self, text):
        settings_path(self.home).write_text(text, encoding="utf-8")
        return load_settings(self.home)

    def test_every_generated_disk_floor_loads_or_is_refused_with_value_error(self):
        for value in _numbers():
            in_range = type(value) in (int, float) and 0 <= value <= 10000
            with self.subTest(value=repr(value)[:40]):
                try:
                    loaded = self.load(json.dumps({"disk_free_floor_gb": value}))
                except ValueError:
                    self.assertFalse(in_range, "a value in range was refused")
                else:
                    self.assertTrue(in_range, "a value out of range loaded")
                    self.assertEqual(loaded.disk_free_floor_gb, value)

    def test_every_generated_disk_floor_is_refused_by_validate_with_value_error_unless_in_range(self):
        for value in _numbers():
            in_range = type(value) in (int, float) and 0 <= value <= 10000
            with self.subTest(value=repr(value)[:40]):
                if in_range:
                    self.assertEqual(validate({"disk_free_floor_gb": value})["disk_free_floor_gb"], value)
                else:
                    with self.assertRaises(ValueError):
                        validate({"disk_free_floor_gb": value})

    def test_a_document_nested_at_any_depth_loads_or_is_refused_with_value_error(self):
        for depth in (1, 10, 100, 500, 999, 1000, 1001, 2000, 5000, 20000):
            for opener, closer in (("[", "]"), ('{"a":', "}")):
                for key in ("disk_free_floor_gb", "watch_folders", "language"):
                    text = '{"%s": %s0%s}' % (key, opener * depth, closer * depth)
                    with self.subTest(depth=depth, opener=opener, key=key):
                        with self.assertRaises(ValueError):
                            self.load(text)
                with self.subTest(depth=depth, opener=opener, key=None):
                    with self.assertRaises(ValueError):   # the whole document nested
                        self.load(opener * depth + "0" + closer * depth)

    def test_a_good_file_still_loads(self):
        self.assertEqual(self.load(json.dumps({"disk_free_floor_gb": 7.5})), Settings(disk_free_floor_gb=7.5))


if __name__ == "__main__":
    unittest.main()
