"""The card's done-check: a test that fails if any comparison runs while the switch is off
(SPK-9: while ``suggest_names`` is off the app MUST NOT store a new voiceprint and MUST
NOT compare voices across recordings; SAT-12: no comparison function ran, no
``speaker_suggestions`` row exists and no voiceprint is stored).

Every comparison of two voices goes through ``suggest.similarity``; the spy below counts
its calls. The control at the end turns the switch on over the same store and shows the
spy does see the comparisons, so a silent spy means nothing compared."""
import unittest
from unittest import mock

from escuchito_core import reconciler
from escuchito_core.speakers import suggest

from tests._voices_fakes import VoiceJobTestCase


class SwitchOffTests(VoiceJobTestCase):
    def setUp(self):
        super().setUp()
        self.calls = []
        real = suggest.similarity

        def spy(a, b):
            self.calls.append(1)
            return real(a, b)
        self.enterContext(mock.patch.object(suggest, "similarity", spy))
        # Person A: named in one recording, with a voiceprint stored before the switch went off.
        _first, (self.source,) = self.labelled([[(0, 40)]], kept=True)
        self.a = self.call("speakers.name", {"speaker_id": self.source, "name": "Person A"})["person_id"]
        self.stored_print(self.a, self.source)
        # A second recording: the same voice, unnamed, and a named voice with no voiceprint.
        self.sid, (self.same, self.named) = self.labelled([[(0, 40)], ((1, [(40, 80)]))], kept=True)
        self.call("speakers.name", {"speaker_id": self.named, "name": "Person B"})
        self.switch(False)

    def test_with_the_switch_off_nothing_compares_and_nothing_is_written(self):
        for _ in range(3):
            self.assertEqual(self.step(), 0)
        self.assertEqual(reconciler.Reconciler(self.conn, self.paths).tick().get("voiceprints"), 0)
        self.call("speakers.queue")
        self.call("speakers.suggestion", {"session_id": self.sid})
        self.call("speakers.unname", {"speaker_id": self.named})
        self.call("speakers.undo", {"session_id": self.sid})
        self.assertEqual(self.step(), 0)
        self.assertEqual(self.calls, [], "a comparison ran while the switch was off")
        self.assertEqual((self.embedder.loads, self.embedder.vecs), (0, 0))
        self.assertEqual(self.suggestions(), [])
        self.assertEqual([p["source_speaker_id"] for p in self.prints()], [self.source])
        # The control: the same store with the switch on compares, offers and stores.
        self.switch(True)
        self.run_steps()
        self.assertTrue(self.calls, "the spy saw no comparison with the switch on")
        self.assertEqual(self.suggestions(), [(self.same, self.a, "offered")])
        self.assertEqual(sorted(p["source_speaker_id"] for p in self.prints()), [self.source, self.named])


if __name__ == "__main__":
    unittest.main()
