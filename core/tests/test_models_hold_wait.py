"""A download waits a moment for a model's lock (lane L33, L06 row 5): the tidy pass of
``models.list`` holds each model's lock briefly, and a Download pressed while the list is
refreshed must not fail as "already being downloaded"."""
import threading
import time
import unittest
from unittest import mock

from escuchito_core.models import installer

from tests.models_fixtures import ModelWorld

MODEL = b"the speech model, a stand-in"


def held_for(world, seconds):
    """Hold the model's lock from another thread for ``seconds``, as the tidy pass does."""
    taken = threading.Event()

    def hold():
        with installer._locked("speech-1", world.paths) as held:
            assert held
            taken.set()
            time.sleep(seconds)

    thread = threading.Thread(target=hold)
    thread.start()
    taken.wait(5)
    return thread


class HoldWaitTest(unittest.TestCase):
    def test_a_lock_held_briefly_by_the_tidy_pass_is_waited_for(self):
        with ModelWorld() as world:
            item = world.offer("speech-1", MODEL)
            world.paths.models_dir.mkdir(parents=True)
            thread = held_for(world, 0.3)
            with installer.hold(item, world.paths) as here:
                self.assertTrue(here.is_dir())
            thread.join()

    def test_a_lock_held_by_another_download_is_still_refused(self):
        with ModelWorld() as world, mock.patch.object(installer, "HOLD_WAIT_S", 0.2):
            item = world.offer("speech-1", MODEL)
            world.paths.models_dir.mkdir(parents=True)
            thread = held_for(world, 1.0)
            with self.assertRaises(installer.ModelBusy):
                with installer.hold(item, world.paths):
                    pass
            thread.join()


if __name__ == "__main__":
    unittest.main()
