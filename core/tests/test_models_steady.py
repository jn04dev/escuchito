"""A model file is served only when the bytes hashed are the bytes in place (MOD-5, SAT-7;
fix round 1 of L06, M3). The replacement is injected: the hash runs as normal, and the
file is replaced the moment it returns, the latest a replacement can land while the file
is being read.
"""
import os
import unittest
from unittest import mock

from escuchito_core.models import check_record, store

from tests.models_fixtures import ModelWorld, stand_in

MODEL = b"stand-in speech model " * 512
ALTERED = b"X" + MODEL[1:]


def replaced_while_hashed(path, *, every, times):
    """``check_record.sha256_of`` patched to replace ``path`` with a new file holding ``every``
    each time a hash returns, for the first ``times`` hashes."""
    real, calls = check_record.sha256_of, []

    def hashing(source):
        digest = real(source)
        calls.append(source)
        if len(calls) <= times:
            fresh = path.with_name(".replacement")
            fresh.write_bytes(every)
            os.replace(fresh, path)
        return digest

    return mock.patch.object(check_record, "sha256_of", side_effect=hashing)


class SteadyHashTests(unittest.TestCase):
    def test_a_file_replaced_while_it_is_hashed_is_judged_by_its_new_bytes(self):
        with ModelWorld(models=[stand_in("speech-1", MODEL)]) as world:
            path = world.install("speech-1", MODEL)
            with replaced_while_hashed(path, every=ALTERED, times=1):
                self.assertIsNone(store.resolve("speech-1", world.paths))
            self.assertEqual(path.read_bytes(), ALTERED)
            self.assertEqual(store.status("speech-1", world.paths)["problem"],
                             f"{path} failed its check: its sha256 differs from the catalogue's")

    def test_a_file_that_keeps_changing_while_it_is_hashed_is_not_served(self):
        # Even a file that holds the catalogue's bytes each time: it was never read whole
        # as one unchanged file, so its digest proves nothing.
        with ModelWorld(models=[stand_in("speech-1", MODEL)]) as world:
            path = world.install("speech-1", MODEL)
            with replaced_while_hashed(path, every=MODEL, times=100):
                self.assertIsNone(store.resolve("speech-1", world.paths))
                self.assertEqual(store.status("speech-1", world.paths)["problem"],
                                 f"{path} failed its check: it kept changing while it was being checked")
            self.assertEqual(store.resolve("speech-1", world.paths), path)  # once it is still


if __name__ == "__main__":
    unittest.main()
