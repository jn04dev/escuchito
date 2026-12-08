"""``build/bench_search.py``, NFR-4's evidence: L10 rows 8 and 23 (lane L28, ``DEFERRED - library.md``).

The benchmark runs here on a small store (its sizes patched down), so a test can see what
it builds and in what order it times the library, not how fast this machine is.
"""
import contextlib
import importlib.util
import io
import json
import random
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core.config import Paths
from escuchito_core.db import open_db

SCRIPT = Path(__file__).resolve().parents[2] / "build" / "bench_search.py"


def load():
    spec = importlib.util.spec_from_file_location("bench_search_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BenchCase(unittest.TestCase):
    def setUp(self):
        self.bench = load()
        for name, value in (("RECORDINGS", 12), ("WORDS", 3000), ("BIG_LINES", 40)):
            self.enterContext(mock.patch.object(self.bench, name, value))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)


class ReviewRecordTests(BenchCase):
    def test_every_recording_has_a_summarised_review_record_of_typical_size(self):
        """Row 8: the app parses each recording's review record on every read (B4)."""
        paths = Paths(home=self.root / "home", transcripts_dir=self.root / "out")
        paths.ensure_dirs()
        self.bench.build(paths, random.Random(7))
        conn = open_db(paths.store)
        self.addCleanup(conn.close)
        ids = [row[0] for row in conn.execute("SELECT id FROM sessions ORDER BY id")]
        records = dict(conn.execute("SELECT key, value FROM meta WHERE key LIKE 'review.%'").fetchall())
        self.assertEqual(sorted(records), sorted(f"review.{ident}" for ident in ids))
        for key, value in records.items():
            with self.subTest(key=key):
                record = json.loads(value)
                self.assertEqual(record["analysis_status"], "done")
                self.assertTrue(record["title"] and record["summary"])
                self.assertGreaterEqual(len(value), 1000)


class FirstScreenTests(BenchCase):
    def test_the_first_screen_is_timed_before_any_search(self):
        """Row 23: NFR-4's first screen is "within 1 second of opening", not after 200 searches."""
        calls = []
        real = self.bench.service.handlers

        def spying(ctx):
            return {name: (lambda params, name=name, fn=fn: calls.append(name) or fn(params))
                    for name, fn in real(ctx).items()}
        with mock.patch.object(self.bench.service, "handlers", spying), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.bench.main(["--dir", str(self.root)])
        self.assertEqual(calls[:2], ["library.days", "library.calendar"], out.getvalue())
        self.assertIn("library.search", calls)


if __name__ == "__main__":
    unittest.main()
