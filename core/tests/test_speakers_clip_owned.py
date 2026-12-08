"""A re-cut clip must be the speaker's own speech (ADV3-1 of the L12 final round 3, ruling
ADV3-R; ADV1-R points 1, 2 and 6; SPK-5, SPK-11): it is recorded, and its withdrawal
cleared, only when its five seconds lie wholly inside the speaker's own turns as the cut
read them. Through the real ``speakers.*`` handlers, the worker's step, the recording
read, lane L11's clip code and the clips folder; the kept audio is synthetic tones.

The gate's scenario: speaker 1 speaks from 0 to 45 s (voice 0), then in twenty two-second
turns from 60 to 138 s (voice 2); speaker 2 (voice 1) fills the speech between. L11's
first cut puts speaker 1's clip at 20 s. Moving the turn from 0 to 45 s to speaker 2
leaves speaker 1 40 s of talk, in the queue, with no stretch of its own longer than two
seconds: ``clips.window`` widens one to five seconds (58.5 to 63.5 s), three of them
speaker 2's."""
import unittest
from contextlib import contextmanager
from unittest import mock

from escuchito_core.speakers import clip_job, diarize, stale_clips

from tests._voices_fakes import VoiceJobTestCase
from tests.test_speakers_clip_edits import ClipTestCase

SHORT = [(60.0 + 4 * i, 62.0 + 4 * i) for i in range(20)]   # speaker 1's two-second turns
GAPS = [(62.0 + 4 * i, 64.0 + 4 * i) for i in range(20)]    # speaker 2's speech between them
FRAGMENTED = [(140.0, [(0, 45, 0), (45, 60, 1)] + [(s, e, 2) for s, e in SHORT] + [(s, e, 1) for s, e in GAPS])]


class OwnedTestCase(ClipTestCase):
    RECORDING = None   # ``(segments, [speaker 1's turns, speaker 2's turns, ...])``; None: ``ClipTestCase``'s

    def setUp(self):
        if self.RECORDING is None:
            return super().setUp()
        VoiceJobTestCase.setUp(self)
        self.sid, (self.one, self.two, *self.others) = self.with_clips(*self.RECORDING)
        self.old = self.speaker(self.one)
        self.before = self.files()

    @contextmanager
    def decodes(self):
        """The kept segments each cut decodes, as they are decoded."""
        real, calls = diarize.SessionAudio.decode, []

        def counted(segments, folder):
            calls.append([s.segment_id for s in segments])
            return real(segments, folder)
        with mock.patch.object(diarize.SessionAudio, "decode", counted):
            yield calls

    def withdrawn(self):
        return stale_clips.withdrawn(self.conn, [self.one])

    def restart(self):
        """A worker restart: what the step held in memory is gone."""
        self.enterContext(mock.patch.object(clip_job, "_put_off", {}))
        self.step(first_tick=True)


class FragmentedTurnsTests(OwnedTestCase):
    """ADV3-1's scenario: no five seconds of speaker 1's own turns are left."""

    RECORDING = (FRAGMENTED, [[(0.0, 45.0)] + SHORT, [(45.0, 60.0)] + GAPS])

    def test_the_speaker_stays_withdrawn_with_no_clip_served_and_no_file_left(self):
        self.assertEqual(self.old["clip_at_s"], 20.0)   # where L11's first cut put it
        self.move()
        self.assertEqual(self.speaker(self.one)["talk_s"], 40.0)   # still in the queue
        with self.decodes() as decoded:
            self.run_steps()
        self.assertEqual(self.voice(self.one), (None, None), "the queue serves a clip of another speaker's speech")
        self.assertEqual(self.read(self.one), (None, None), "the recording read serves it")
        self.assertEqual(self.withdrawn(), {self.one})
        self.assertEqual(self.files(), self.before)   # no file left: the stale one stays, named by its row
        self.assertEqual(self.clip_of(self.one), (self.old["clip_path"], 20.0))
        self.assertEqual(decoded, [])   # told from the turns and segments alone: nothing decoded

    def test_a_later_edit_that_gives_it_five_seconds_gets_a_fresh_clip_wholly_inside_them(self):
        self.move()
        self.run_steps()
        self.call("speakers.move_turn", {"session_id": self.sid, "speaker_id": self.two, "start_s": 45,
                                         "end_s": 50, "to_speaker_id": self.one})   # five seconds of speaker 2's
        self.run_steps()
        path, at_s = self.voice(self.one)
        self.assertEqual(at_s, 45.0, "the clip served is not one cut inside the turn the edit gave it")
        self.assertTrue(self.inside_own_turns(self.one, at_s), (at_s, self.turns(self.one)))
        self.assertNotEqual(path, self.old["clip_path"])
        self.assertEqual(self.read(self.one), (path, at_s))
        self.assertEqual(self.heard(path), 1)   # the speech the edit gave it
        self.assertEqual(self.withdrawn(), set())

    def test_passes_after_it_decode_nothing_while_its_turns_hold_no_five_seconds(self):
        self.move()
        self.run_steps()
        with self.decodes() as decoded:
            self.run_steps()
            self.restart()
            self.run_steps()
            self.call("speakers.dismiss", {"speaker_id": self.two})   # an edit, of another speaker
            self.run_steps()
            self.move(start_s=136)   # its turns change, and still hold no five seconds
            self.run_steps()
        self.assertEqual(decoded, [])


class FiveSecondsOfItsOwnTests(OwnedTestCase):
    """Guards (fix round 3's path): a speaker left five seconds or more of its own is cut
    again, wholly inside them. ``test_speakers_clip_edits.TheGatesScenario`` holds the
    one-segment case (75 s, inside 60 to 95 s)."""

    def test_in_the_second_segment_its_window_is_placed_on_the_session_clock(self):
        self.sid, (self.one, self.two) = self.with_clips(
            [(40.0, [(0, 40, 0)]), (60.0, [(0, 20, 1), (20, 55, 2), (55, 60, 1)])],
            [[(0.0, 40.0), (60.0, 95.0)], [(40.0, 60.0), (95.0, 100.0)]])   # the second starts at 40 s
        self.old = self.speaker(self.one)
        self.assertEqual(self.old["clip_at_s"], 17.5)
        self.move()
        with self.decodes() as decoded:
            self.run_steps()
        path, at_s = self.voice(self.one)
        self.assertEqual(at_s, 75.0)   # the middle of 60 to 95 s
        self.assertTrue(self.inside_own_turns(self.one, at_s), (at_s, self.turns(self.one)))
        self.assertEqual(self.heard(path), 2)
        self.assertEqual(len(decoded), 1)   # the second segment only

    def test_a_window_across_two_turns_of_its_own_that_touch_is_cut(self):
        self.call("speakers.move_turn", {"session_id": self.sid, "speaker_id": self.two, "start_s": 57,
                                         "end_s": 60, "to_speaker_id": self.one})
        self.call("speakers.move_turn", {"session_id": self.sid, "speaker_id": self.one, "start_s": 63,
                                         "end_s": 95, "to_speaker_id": self.two})
        self.move()   # its turn from 0 to 45 s: its clip at 20 s is withdrawn
        self.assertEqual(self.turns(self.one), [(57.0, 60.0), (60.0, 63.0)])
        self.run_steps()
        path, at_s = self.read(self.one)
        self.assertEqual(at_s, 57.5)   # the middle of 57 to 63 s, across 60 s: all its own speech
        self.assertNotEqual(path, self.old["clip_path"])
        self.assertEqual(self.withdrawn(), set())


class WindowNotOwnedTests(OwnedTestCase):
    """Speaker 2 speaks over the middle of speaker 1's turn from 60 to 90 s, so speaker 1's
    longest stretch alone is three seconds (60 to 63 s): its segment holds five seconds of
    its own, but the window ``clips.window`` takes (59 to 64 s) starts in speaker 2's turn.
    Speaker 3 speaks from 93 to 95 s."""

    RECORDING = ([(96.0, [(0, 45, 0), (45, 60, 1), (60, 63, 2), (63, 87, 1), (87, 90, 2), (90, 93, 1),
                          (93, 95, 3)])],
                 [[(0.0, 45.0), (60.0, 90.0)], [(45.0, 60.0), (63.0, 87.0), (90.0, 93.0)], [(93.0, 95.0)]])

    def test_the_window_is_decoded_once_and_nothing_is_recorded(self):
        self.move()
        with self.decodes() as decoded:
            self.run_steps()
        self.assertEqual(self.voice(self.one), (None, None), "the queue serves a window that is not its own")
        self.assertEqual(self.read(self.one), (None, None))
        self.assertEqual(self.withdrawn(), {self.one})
        self.assertEqual(self.files(), self.before)   # nothing written
        self.assertEqual(len(decoded), 1)

    def test_it_is_not_decoded_again_until_its_turns_change_and_then_it_is_cut(self):
        self.move()
        self.run_steps()
        with self.decodes() as decoded:
            self.run_steps()
            self.restart()
            self.run_steps()
            self.call("speakers.dismiss", {"speaker_id": self.two})   # an edit, of another speaker
            self.run_steps()
            turn = self.conn.execute("SELECT id FROM speaker_turns WHERE speaker_id = ? AND start_s = 90",
                                     (self.two,)).fetchone()[0]
            self.call("speakers.move_turn", {"turn_id": turn, "to_speaker_id": self.others[0]})   # others' turns
            self.run_steps()
            self.assertEqual(decoded, [], "cut again with its turns unchanged")
            self.assertEqual(self.voice(self.one), (None, None))
            turn = self.conn.execute("SELECT id FROM speaker_turns WHERE speaker_id = ? AND start_s = 63",
                                     (self.two,)).fetchone()[0]
            self.call("speakers.move_turn", {"turn_id": turn, "to_speaker_id": self.one})   # its turns change
            self.run_steps()
        self.assertEqual(len(decoded), 1)
        path, at_s = self.voice(self.one)
        self.assertEqual(at_s, 72.5)   # the middle of 60 to 90 s, all its own now
        self.assertTrue(self.inside_own_turns(self.one, at_s), (at_s, self.turns(self.one)))
        self.assertEqual(self.read(self.one), (path, at_s))
        with self.decodes() as decoded:
            self.undo()   # back to the turns that hold no five seconds of its own
            self.run_steps()
        self.assertEqual((decoded, self.voice(self.one)), ([], (None, None)))
        self.assertEqual(self.files(), self.named())


if __name__ == "__main__":
    unittest.main()
