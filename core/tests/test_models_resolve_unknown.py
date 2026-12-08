"""``resolve`` answers None for a model id the catalogue does not list (lane L33, L06 row
15): a settings file naming a model the catalogue lacks reads as not installed, so the
worker's backend reports itself unavailable instead of raising on every tick."""
import logging
import unittest

from escuchito_core.models import store

from tests.models_fixtures import ModelWorld, stand_in


class UnknownIdTest(unittest.TestCase):
    def test_an_id_the_catalogue_does_not_list_is_not_installed_and_is_logged(self):
        self.addCleanup(store._UNLISTED.discard, "no-such-model")
        with ModelWorld(models=[stand_in("speech-1", b"model")]) as world:
            for _ in range(3):  # the worker asks every tick
                self.assertIsNone(store.resolve("no-such-model", world.paths))
            self.assertEqual(len([r for r in world.logged if r.levelno == logging.WARNING
                                  and "no-such-model" in r.getMessage() and "catalogue" in r.getMessage()]), 1)


if __name__ == "__main__":
    unittest.main()
