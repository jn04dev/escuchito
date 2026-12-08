"""A catalogue URL that cannot be parsed is a catalogue error like any other (lane L33, L06
row 7). The sweep generates URLs around a valid one; whatever the catalogue makes of each,
it accepts it or raises ``CatalogueError``, never another error. Hand-written cases pin
the rule's answers."""
import json
import random
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core.models import store

from tests.models_fixtures import stand_in

GOOD = "https://example.org/files/m.bin"
# Characters a URL parser treats specially, and some it should never see.
PIECES = ["[", "]", ":", "@", "%", "/", "?", "#", ".", " ", "\t", "\n", "\\", "::1", "[::1]",
          "[::1", "::1]", "%zz", ":99999", ":-1", "é", "\x00", "https://", "http://", "//", "m.bin"]


def entry(url, host="example.org"):
    return stand_in("m", b"model", file="m.bin", host=host, url=url, delivery_hosts=[host])


class UrlSweepTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / "catalog.json"
        patch = mock.patch.object(store, "CATALOGUE_FILE", self.file)
        patch.start()
        self.addCleanup(patch.stop)

    def outcome(self, url, host="example.org"):
        """"ok", or the class name of what the catalogue raised."""
        self.file.write_text(json.dumps({"models": [entry(url, host)], "obsolete": []}), encoding="utf-8")
        try:
            store.catalogue()
        except Exception as exc:  # noqa: BLE001 - the class is what is checked
            return type(exc).__name__
        return "ok"

    def test_the_rules_answers(self):
        cases = [(GOOD, "example.org", "ok"),
                 ("http://127.0.0.1:9/files/m.bin", "127.0.0.1", "ok"),
                 ("http://example.org/files/m.bin", "example.org", "CatalogueError"),
                 ("https://other.org/files/m.bin", "example.org", "CatalogueError"),
                 ("https://example.org/files/n.bin", "example.org", "CatalogueError"),
                 ("https://[::1/files/m.bin", "::1", "CatalogueError"),
                 ("https://example.org]/files/m.bin", "example.org", "CatalogueError"),
                 ("https://[example.org]/files/m.bin", "example.org", "CatalogueError")]
        for url, host, expected in cases:
            with self.subTest(url=url):
                self.assertEqual(self.outcome(url, host), expected)

    def test_any_url_is_accepted_or_refused_as_a_catalogue_error(self):
        rng = random.Random(20261123)
        seen = {}
        for _ in range(1500):
            url = list(GOOD)
            for _ in range(rng.randint(1, 3)):
                at = rng.randrange(len(url) + 1)
                url[at:at + rng.randint(0, 2)] = rng.choice(PIECES)
            url = "".join(url)
            seen.setdefault(self.outcome(url), url)
        self.assertEqual(set(seen) - {"ok", "CatalogueError"}, set(), seen)
        self.assertIn("CatalogueError", seen)


if __name__ == "__main__":
    unittest.main()
