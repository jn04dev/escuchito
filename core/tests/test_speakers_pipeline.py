"""Lane L11's speaker step and this lane's voiceprint step together, through the worker's
real ``Reconciler`` (LIB-9): two published recordings are labelled, a voice is named in
the first, and the same voice in the second is offered that name (SAT-12 at the core).

L11's step runs with its pitch stand-in models (``tests._speakers_fakes.ToneModels``) and
this lane's with the tone embedder; ``afconvert``, the store, the settings file the
reconciler reads and every step's code run for real."""
import unittest
from unittest import mock

from escuchito_core import reconciler
from escuchito_core.speakers import job

from tests._speakers_fakes import ToneModels
from tests._voices_fakes import VoiceJobTestCase


class PipelineTests(VoiceJobTestCase):
    def setUp(self):
        super().setUp()
        self.models = ToneModels()
        self.enterContext(mock.patch.object(job, "MODELS", self.models))
        self.worker = reconciler.Reconciler(self.conn, self.paths)
        self.worker.tick()   # the first pass after a worker start: start-up clean-up only

    def settle(self, limit=20):
        for _ in range(limit):
            done = self.worker.tick()
            if not any(done.values()):
                return
        raise AssertionError("the reconciler still had work")

    def labels(self, sid):
        return {r[0]: r[1] for r in self.conn.execute(
            "SELECT label, id FROM speakers WHERE session_id = ? ORDER BY label", (sid,))}

    def test_a_named_voice_is_offered_in_the_next_recording_and_never_named_by_itself(self):
        self.switch(True)
        first = self.store.recording([(80.0, [(0, 40, 0), (40, 80, 1)])])
        self.settle()
        self.assertEqual(self.store.status(first), ("ready", 0))
        one = self.labels(first)[1]   # the first voice to speak: tone 0
        a = self.call("speakers.name", {"speaker_id": one, "name": "Person A"})["person_id"]
        self.settle()
        self.assertEqual([(p["person_id"], p["source_speaker_id"]) for p in self.prints()], [(a, one)])
        second = self.store.recording([(80.0, [(0, 40, 1), (40, 80, 0)])])
        self.settle()
        same = self.labels(second)[2]   # tone 0 speaks second here
        self.assertEqual(self.suggestions(), [(same, a, "offered")])
        self.assertIsNone(self.speaker(same)["person_id"])
        self.assertFalse(self.models.loaded or self.embedder.loaded)   # both released, no work left
        voices = {v["speaker_id"]: v["suggestion"] for v in self.call("speakers.queue")["voices"]}
        self.assertEqual(voices[same]["name"], "Person A")
        self.call("speakers.suggestion", {"speaker_id": same, "person_id": a, "answer": "yes"})
        self.settle()
        self.assertEqual(sorted(p["source_speaker_id"] for p in self.prints()), sorted([one, same]))

    def test_the_voiceprint_model_is_not_held_when_labelling_or_transcription_loads_a_model(self):
        """Ruling Q2's condition and NFR-2: the worker's drain runs between two passes and
        may load the speech model for a segment that arrived after the last one; L11's step
        loads its models earlier in a pass than this lane's step runs."""
        self.switch(True)
        first = self.store.recording([(40.0, [(0, 40, 0)])])
        second = self.store.recording([(40.0, [(0, 40, 1)])])
        self.settle()
        for sid, name in ((first, "Person A"), (second, "Person B")):
            self.call("speakers.name", {"speaker_id": self.labels(sid)[1], "name": name})
        held, real = [], self.models.load

        def load(paths, threshold):   # a spy on L11's load: is the voiceprint model held at that moment?
            held.append(("speakers", self.embedder.loaded))
            return real(paths, threshold)
        self.models.load = load
        self.assertEqual(self.worker.tick()["voiceprints"], 1)   # one voiceprint; the other waits
        held.append(("drain", self.embedder.loaded))   # where the drain would load the speech model
        self.store.recording([(40.0, [(0, 40, 2)])])   # published since: L11's step labels it first
        self.assertGreater(self.worker.tick()["speakers"], 0)
        held.append(("drain", self.embedder.loaded))
        self.assertEqual(held, [("drain", False), ("speakers", False), ("drain", False)])
        self.assertEqual(len(self.prints()), 2)
        self.assertEqual(self.embedder.loads, self.embedder.releases)


if __name__ == "__main__":
    unittest.main()
