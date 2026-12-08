"""Nothing under a linked ``<home>/models`` is read, as nothing there is written (lane L33,
L06 row 13): not the check record, and not a partial download's size."""
import json
import os
import unittest

from escuchito_core.models import check_record, store

from tests.models_fixtures import ModelWorld, sha256
from tests.test_models_store import link_models

MODEL = b"the speech model, a stand-in"


class LinkedReadsTest(unittest.TestCase):
    def test_a_record_reached_through_a_linked_models_folder_is_not_believed(self):
        """A record planted where the link leads vouches for a damaged file in the shared
        cache; it is not read, so the file is hashed and refused."""
        with ModelWorld() as world:
            world.offer("speech-1", MODEL, shared_cache=True)
            damaged = world.put_in_cache("speech-1", MODEL[::-1])
            link_models(world)
            planted = world.root / "outside" / "speech-1"
            planted.mkdir()
            (planted / check_record.RECORD).write_text(json.dumps({str(damaged): {
                "fingerprint": check_record._fingerprint(os.stat(damaged)), "sha256": sha256(MODEL)}}))
            self.assertIsNone(store.resolve("speech-1", world.paths))

    def test_a_partial_download_reached_through_a_linked_models_folder_is_not_counted(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            link_models(world)
            (world.root / "outside" / "speech-1").mkdir()
            (world.root / "outside" / "speech-1" / "speech-1.bin.partial").write_bytes(b"x" * 12)
            self.assertEqual(store.downloaded("speech-1", world.paths), 0)


if __name__ == "__main__":
    unittest.main()
