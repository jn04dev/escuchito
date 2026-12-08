"""A segment whose kept audio decodes longer than its length on the session clock (one
finalised after a crash: its transcript was placed with a shorter ``duration_s``).

The part of its audio past that length is not on the session clock: a clip is never
taken from it (SPK-5; ``DEFERRED - speakers-engine`` row 1), and a speaker heard there
first is not numbered by it (SPK-2; row 19).
"""
import unittest

from tests._speakers_fakes import EDGE, SpeakerJobTestCase


class TailTestCase(SpeakerJobTestCase):
    def recording(self, segments, session_lengths):
        sid = self.store.recording(segments)
        for seq, seconds in session_lengths.items():
            self.conn.execute("UPDATE segments SET duration_s = ? WHERE session_id = ? AND seq = ?",
                              (seconds, sid, seq))
        return sid


class ClipTests(TailTestCase):
    def test_a_speakers_longest_stretch_past_the_session_length_gives_no_clip_window(self):
        # Voice 1's longest solo stretch (47-58 s) lies past the segment's 45 s.
        sid = self.recording([(60.0, [(0, 20, 0), (21, 25, 1), (47, 58, 1)])], {1: 45.0})
        self.step()
        self.assertEqual(self.store.status(sid), ("ready", 0))
        speakers = self.store.speakers(sid)
        self.assertEqual([s["label"] for s in speakers], [1, 2])
        self.assertAlmostEqual(speakers[1]["clip_at_s"], 20.5, delta=EDGE)   # 23 s, the middle of 21-25
        self.assertTurns(self.store.turns(sid, speakers[1]["id"]), [(21, 25)])

    def test_a_window_near_the_session_length_ends_there(self):
        sid = self.recording([(60.0, [(0, 20, 0), (40, 52, 1)])], {1: 45.0})
        self.step()
        self.assertEqual(self.store.status(sid), ("ready", 0))
        clip = self.store.speakers(sid)[1]
        self.assertAlmostEqual(clip["clip_at_s"], 40.0, delta=EDGE)   # 40-45, not 43.5-48.5


class NumberingTests(TailTestCase):
    def test_speakers_are_numbered_by_their_first_turn_on_the_session_clock(self):
        # Voice 2 is heard first in segment 1's tail (50-55 s of 60, past its 45 s), then at
        # 55-65 on the session clock; voice 1 at 47-53 on it. Voice 1 comes first.
        sid = self.recording([(60.0, [(0, 20, 0), (50, 55, 2)]), (40.0, [(2, 8, 1), (10, 20, 2)])],
                             {1: 45.0})
        self.step()
        self.assertEqual(self.store.status(sid), ("ready", 0))
        speakers = self.store.speakers(sid)
        self.assertEqual([s["label"] for s in speakers], [1, 2, 3])
        self.assertTurns(self.store.turns(sid, speakers[0]["id"]), [(0, 20)])
        self.assertTurns(self.store.turns(sid, speakers[1]["id"]), [(47, 53)])
        self.assertTurns(self.store.turns(sid, speakers[2]["id"]), [(55, 65)])


if __name__ == "__main__":
    unittest.main()
