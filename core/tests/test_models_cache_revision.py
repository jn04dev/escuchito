"""The shared cache is read at the catalogue's own revision only (lane L33, L06 row 6):
another tool's download of another revision is not the app's model, so it neither turns
Health Check into an error nor stands in for the model."""
import json
import random
import string
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from escuchito_core.models import store

from tests.models_fixtures import ModelWorld

MODEL, OTHER = b"the catalogue's revision", b"another revision of it"
SETTINGS = SimpleNamespace(model="speech-1")


class RevisionTest(unittest.TestCase):
    def world(self):
        world = self.enterContext(ModelWorld())
        world.offer("speech-1", MODEL, shared_cache=True, revision="a1good")
        return world

    def test_only_another_revision_in_the_cache_is_not_installed_and_not_an_error(self):
        world = self.world()
        world.put_in_cache("speech-1", OTHER, revision="0other")
        self.assertEqual(store.status("speech-1", world.paths),
                         {"id": "speech-1", "installed": False, "where": None, "path": None, "problem": None})
        self.assertEqual(store.health_check(world.paths, SETTINGS)["status"], "warning")

    def test_the_catalogues_revision_is_found_beside_another(self):
        world = self.world()
        world.put_in_cache("speech-1", OTHER, revision="0other")
        good = world.put_in_cache("speech-1", MODEL, revision="a1good")
        self.assertEqual(store.resolve("speech-1", world.paths), good)
        self.assertEqual(store.health_check(world.paths, SETTINGS)["status"], "ok")

    def test_a_damaged_file_at_the_catalogues_revision_is_still_an_error(self):
        world = self.world()
        world.put_in_cache("speech-1", MODEL[::-1], revision="a1good")
        self.assertEqual(store.health_check(world.paths, SETTINGS)["status"], "error")


class RevisionNameSweepTest(unittest.TestCase):
    """The revision names a folder, so it must be a plain name: the sweep's oracle is
    written from the rule (letters, digits, then also . _ + -), not from the code."""

    ALLOWED_FIRST = set(string.ascii_letters + string.digits)
    ALLOWED = ALLOWED_FIRST | set("._+-")

    def outcome(self, revision):
        entry = {"id": "m", "kind": "speech", "name": "m", "host": "example.org",
                 "delivery_hosts": ["example.org"], "repository": "a/b", "revision": revision,
                 "file": "m.bin", "url": "https://example.org/a/b/m.bin", "size": 5, "sha256": "0" * 64,
                 "licence": "MIT", "notice": "n", "archive": False, "shared_cache": True}
        self.file.write_text(json.dumps({"models": [entry], "obsolete": []}), encoding="utf-8")
        try:
            store.catalogue()
        except store.CatalogueError:
            return False
        return True

    def test_a_revision_is_accepted_exactly_when_it_is_a_plain_name(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.file = Path(tmp) / "catalog.json"
        self.enterContext(mock.patch.object(store, "CATALOGUE_FILE", self.file))
        rng = random.Random(20261123)
        alphabet = string.ascii_letters + string.digits + "._+-/\\ :~\n" + "é"
        cases = ["a1539be1b849ea7463b88343e5277b373d0c4ea9", "main", "v1.0", "..", ".", "", "../x", "a/b",
                 "-x", "x y", 7, None]
        cases += ["".join(rng.choice(alphabet) for _ in range(rng.randint(0, 6))) for _ in range(800)]
        for revision in cases:
            plain = (isinstance(revision, str) and revision != "" and revision[0] in self.ALLOWED_FIRST
                     and set(revision) <= self.ALLOWED)
            self.assertEqual(self.outcome(revision), plain, repr(revision))


if __name__ == "__main__":
    unittest.main()
