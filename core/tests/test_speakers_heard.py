"""Each voice is heard once: its voiceprint is kept, named or not, and compared from there
(``heard``, schema version 7; asked for by the owner on 2026-12-23)."""
import json
import threading
import unittest
from unittest import mock

import numpy as np

from escuchito_core import trash
from escuchito_core.speakers import auto_match, constants, embed, heard, job, profile, voice_job, voiceprints

from tests._speakers_fakes import ToneModels, context
from tests._voices_fakes import ToneEmbedder, VoiceJobTestCase, one_hot

MODEL = ToneEmbedder.model_id


class HeardCase(VoiceJobTestCase):
    def setUp(self):
        super().setUp()
        self.switch(True)

    def name(self, speaker_id, name):
        return self.call("speakers.name", {"speaker_id": speaker_id, "name": name})["person_id"]

    def kept(self) -> list:
        """The speakers with a voiceprint that counts."""
        every = [r[0] for r in self.conn.execute("SELECT id FROM speakers")]
        return sorted(heard.load(self.conn, every, MODEL))

    def saved(self) -> int:
        return self.call("people.list")["saved_voices"]

    def lose_audio(self):
        """The keep time of every recording has ended."""
        self.conn.execute("UPDATE segments SET kept_audio_state = 'expired', kept_audio_path = NULL")


class OnceTests(HeardCase):
    def setUp(self):
        super().setUp()
        _s, (self.named,) = self.labelled([[(0, 40)]], kept=True)
        self.sid, (self.same, self.other) = self.labelled([(0, [(0, 40)]), (1, [(40, 80)])], kept=True)
        self.a = self.name(self.named, "Ana")
        self.run_steps()

    def test_every_voice_heard_is_kept_and_the_named_one_is_the_persons_too(self):
        self.assertEqual(self.kept(), [self.named, self.same, self.other])
        self.assertEqual([p["source_speaker_id"] for p in self.prints()], [self.named])
        self.assertEqual(self.suggestions(), [(self.same, self.a, "offered")])

    def test_a_new_person_is_compared_with_every_voice_without_hearing_any_again(self):
        vecs = self.embedder.vecs
        b = self.name(self.other, "Bea")
        _s, (third,) = self.labelled([(1, [(0, 40)])], kept=True)
        self.run_steps()
        self.assertEqual(self.embedder.vecs - vecs, 4)   # the new recording's voice alone
        self.assertIn((third, b, "offered"), self.suggestions())

    def test_voices_are_still_compared_after_their_audio_is_gone(self):
        self.lose_audio()
        loads = self.embedder.loads
        b = self.name(self.other, "Bea")
        self.run_steps()
        self.assertEqual([p["person_id"] for p in self.prints()], [self.a, b])
        self.assertEqual(self.embedder.loads, loads)

    def test_a_voice_whose_turns_changed_is_heard_again(self):
        vecs = self.embedder.vecs
        self.call("speakers.move_turn", {"session_id": self.sid, "speaker_id": self.other, "start_s": 75,
                                         "end_s": 80, "to_speaker_id": self.same})
        self.assertEqual(self.kept(), [self.named])
        self.run_steps()
        self.assertEqual(self.kept(), [self.named, self.same, self.other])
        self.assertGreater(self.embedder.vecs, vecs)

    def test_a_row_made_from_other_turns_never_counts(self):
        # An older version of the app moves turns without knowing of the kept voiceprint.
        self.conn.execute("UPDATE speaker_turns SET end_s = end_s - 1 WHERE speaker_id = ?", (self.same,))
        self.assertEqual(self.kept(), [self.named, self.other])

    def test_other_turns_with_the_same_count_and_sums_are_other_turns(self):
        def turns(*spans):
            self.conn.execute("DELETE FROM speaker_turns WHERE speaker_id = ?", (self.same,))
            self.conn.executemany("INSERT INTO speaker_turns(session_id, speaker_id, start_s, end_s, source) "
                                  "VALUES (?, ?, ?, ?, 'engine')", [(self.sid, self.same, s, e) for s, e in spans])
        turns((0, 10), (20, 40))
        heard.keep(self.conn, self.same, embed.Voiceprint(one_hot(0), 30.0, MODEL), now="now")
        self.assertIn(self.same, self.kept())
        turns((5, 15), (15, 35))   # two turns, starts 20 s and ends 50 s in all, as before
        self.assertNotIn(self.same, self.kept())
        turns((20, 40), (0, 10))   # the first ones again, stored in another order
        self.assertIn(self.same, self.kept())

    def test_each_saved_voice_is_counted_once_whether_a_person_has_it_or_not(self):
        self.assertEqual(self.saved(), 3)   # one of a person, kept beside theirs, and two without a name
        self.name(self.other, "Bea")        # named, and no voiceprint taken for Bea yet
        self.assertEqual(self.saved(), 3)
        self.run_steps()
        self.assertEqual((self.saved(), len(self.prints())), (3, 2))

    def test_with_the_switch_off_nothing_is_compared_or_kept(self):
        self.name(self.other, "Bea")
        self.switch(False)
        before = (self.prints(), self.suggestions(), self.kept())
        self.assertEqual(self.run_steps(), 0)
        self.assertEqual((self.prints(), self.suggestions(), self.kept()), before)


class GoesTests(HeardCase):
    def setUp(self):
        super().setUp()
        _s, (self.named,) = self.labelled([[(0, 40)]], kept=True)
        self.sid, (self.one, self.two) = self.labelled([(1, [(0, 40)]), (2, [(40, 80)])], kept=True)
        self.a = self.name(self.named, "Ana")
        self.run_steps()

    def test_dismissing_a_voice_removes_it_and_undo_brings_it_back(self):
        self.call("speakers.dismiss", {"speaker_id": self.one})
        self.assertEqual(self.kept(), [self.named, self.two])
        self.lose_audio()
        self.call("speakers.undo", {"session_id": self.sid})
        self.assertEqual(self.kept(), [self.named, self.one, self.two])

    def test_delete_all_saved_voices_removes_every_one(self):
        self.call("people.delete_voiceprints", {"confirm": True})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM speaker_prints").fetchone()[0], 0)

    def test_deleting_a_person_removes_theirs(self):
        self.call("people.delete", {"person_id": self.a})
        self.assertEqual(self.kept(), [self.one, self.two])

    def test_a_recording_in_the_trash_keeps_none(self):
        self.conn.execute("INSERT INTO meta(key, value) VALUES (?, ?)",
                          (f"review.{self.sid}", json.dumps({"deleted": True, "deleted_at": "2026-01-01T00:00:00+00:00"})))
        done = trash.empty_deleted(self.conn, self.paths, mover=lambda path: (path.unlink(), path)[1])
        self.assertEqual((done["trashed"], done["errors"]), (1, []))
        self.assertEqual(self.kept(), [self.named])


class MergeTests(HeardCase):
    """A speaker others are merged into holds one voiceprint for them all."""

    def setUp(self):
        super().setUp()
        self.sid, (self.big, self.small) = self.labelled([(0, [(0, 90)]), (0, [(91, 130)])], kept=True)

    def rows(self) -> list:
        return [tuple(r) for r in self.conn.execute(
            "SELECT source_speaker_id, talk_s FROM voiceprints ORDER BY id")]

    def merge(self, one, into):
        self.call("speakers.merge", {"speaker_id": one, "into_speaker_id": into})

    def test_the_voiceprint_goes_with_the_speech_and_is_taken_again_from_all_of_it(self):
        a = self.name(self.big, "Ana")
        self.run_steps()
        self.merge(self.big, self.small)
        self.assertEqual(self.rows(), [(self.small, 90.0)])   # not lost, nor weighed as a speaker with no talk
        self.run_steps()
        self.assertEqual(self.rows(), [(self.small, 129.0)])
        self.assertEqual(self.prints()[0]["person_id"], a)

    def test_with_the_audio_gone_the_one_with_more_speech_is_kept(self):
        a = self.name(self.big, "Ana")
        self.call("speakers.name", {"speaker_id": self.small, "person_id": a})
        self.run_steps()
        self.assertEqual(len(self.rows()), 2)
        self.lose_audio()
        self.merge(self.big, self.small)
        self.run_steps()
        self.assertEqual(self.rows(), [(self.small, 90.0)])

    def test_undo_brings_back_both_even_after_a_new_one_was_taken(self):
        a = self.name(self.big, "Ana")
        self.call("speakers.name", {"speaker_id": self.small, "person_id": a})
        self.run_steps()
        before = self.prints()
        self.merge(self.big, self.small)
        self.run_steps()
        self.assertNotEqual(self.prints(), before)
        self.call("speakers.undo", {"session_id": self.sid})
        self.assertEqual(self.prints(), before)
        self.assertEqual(self.run_steps(), 0)

    def test_turns_moved_out_after_a_merge_take_the_voiceprint_with_them(self):
        self.name(self.big, "Ana")
        self.run_steps()
        self.merge(self.big, self.small)
        _s, (_x, third) = self.sid, (None, self.conn.execute(
            "INSERT INTO speakers(session_id, label, talk_s, created_at) VALUES (?, 3, 0, 'now')", (self.sid,)).lastrowid)
        self.lose_audio()
        self.call("speakers.move_turn", {"session_id": self.sid, "speaker_id": self.small, "start_s": 0, "end_s": 90,
                                         "to_speaker_id": third})
        self.assertEqual(self.rows(), [])

    def auto(self, speaker_id, person):
        self.conn.execute("UPDATE speakers SET person_id = ? WHERE id = ?", (person, speaker_id))
        self.conn.execute("INSERT INTO speaker_suggestions VALUES (?, ?, 0.95, 'accepted', 'now')", (speaker_id, person))
        voiceprints.set_marks(self.conn, [speaker_id], {speaker_id: json.dumps(
            {"person": person, "model": MODEL, "outcome": "auto", "match": {}})})

    def test_a_name_taken_from_an_auto_matched_voice_is_still_to_be_confirmed(self):
        _s, (known,) = self.labelled([[(0, 40)]])
        a = self.name(known, "Ana")
        self.auto(self.big, a)
        self.merge(self.big, self.small)
        self.assertEqual(auto_match.auto_person(self.conn, self.small), a)
        self.run_steps()
        self.assertEqual(self.rows(), [])   # an automatic name feeds no profile
        self.call("speakers.auto", {"speaker_id": self.small, "answer": "undo"})
        self.assertEqual(self.speaker(self.small)["person_id"], None)
        self.assertIn((self.small, a, "rejected"), self.suggestions())

    def test_merging_a_voice_the_user_named_into_it_confirms_it(self):
        a = self.name(self.big, "Ana")
        self.auto(self.small, a)
        self.merge(self.big, self.small)
        self.assertIsNone(auto_match.auto_person(self.conn, self.small))


class LabellingTests(HeardCase):
    """The labelling job keeps each voice while it has the audio open."""

    def setUp(self):
        super().setUp()
        self.models = ToneModels()
        self.enterContext(mock.patch.object(job, "MODELS", self.models))
        self.enterContext(mock.patch.object(ToneModels, "model_id", MODEL))

    def label(self):
        sid = self.store.recording([(60.0, [(0, 40, 0), (41, 55, 1)]), (50.0, [(0, 45, 1)])])
        job.reconcile_step(context(self.conn, self.paths))
        self.assertEqual(self.store.status(sid), ("ready", 0))
        return [k["id"] for k in self.store.speakers(sid)]

    def test_the_voiceprint_step_has_nothing_left_to_hear(self):
        ids = self.label()
        mine = heard.load(self.conn, ids, MODEL)
        self.assertEqual(sorted(mine), ids)
        heard.drop(self.conn, ids)
        for k in ids:
            self.name(k, f"Person {k}")
        self.run_steps()
        theirs = heard.load(self.conn, ids, MODEL)
        for k in ids:
            np.testing.assert_array_equal(mine[k].vector, theirs[k].vector)
            self.assertAlmostEqual(mine[k].seconds, theirs[k].seconds, places=2)

    def test_voices_kept_before_anyone_is_named_are_counted_and_deleted(self):
        ids = self.label()
        self.assertEqual((self.people(), self.prints(), self.saved()), ([], [], len(ids)))
        self.assertEqual(self.call("people.delete_voiceprints", {"confirm": True}), {"voiceprints": len(ids)})
        for table in ("voiceprints", "speaker_prints"):
            self.assertEqual(self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table)
        self.assertEqual(self.saved(), 0)

    def stopping_at(self, voice):
        """Label a recording of two voices; the worker is told to stop while it hears ``voice``."""
        sid = self.store.recording([(60.0, [(0, 40, 0), (41, 55, 1)]), (50.0, [(0, 45, 1)])])
        stop, heard_so_far, plan = threading.Event(), [], voiceprints.plan

        def planned(turns, segments, label):
            heard_so_far.append(label)
            if len(heard_so_far) == voice:
                stop.set()
            return plan(turns, segments, label)
        with mock.patch.object(job.voiceprints, "plan", side_effect=planned):
            job.reconcile_step(context(self.conn, self.paths, stop=stop))
        return sid

    def test_a_stop_with_voices_still_to_hear_stores_nothing_and_puts_the_job_back(self):
        sid = self.stopping_at(1)
        self.assertEqual(self.store.status(sid), ("pending", 0))
        self.assertEqual(self.store.speakers(sid), [])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM speaker_prints").fetchone()[0], 0)
        self.assertFalse(self.paths.clips_dir.exists() and any(self.paths.clips_dir.iterdir()))
        self.assertFalse(self.models.loaded)
        job.reconcile_step(context(self.conn, self.paths))   # the next start
        self.assertEqual(self.store.status(sid), ("ready", 0))
        self.assertEqual(len(self.kept()), 2)

    def test_a_stop_while_the_last_voice_is_heard_stores_the_finished_job(self):
        sid = self.stopping_at(2)
        self.assertEqual(self.store.status(sid), ("ready", 0))
        self.assertEqual(len(self.kept()), 2)

    def test_with_suggestions_off_it_keeps_none(self):
        self.switch(False)
        self.assertEqual(heard.load(self.conn, self.label(), MODEL), {})

    def test_a_failure_there_does_not_touch_the_labels(self):
        with mock.patch.object(job.voiceprints, "plan", side_effect=RuntimeError("synthetic")), \
                self.assertLogs("escuchito_core.speakers", "ERROR"):
            ids = self.label()
        self.assertEqual((len(ids), heard.load(self.conn, ids, MODEL)), (2, {}))


class UnusableTests(HeardCase):
    def test_a_voiceprint_that_is_not_a_number_is_never_made(self):
        self.embedder.vec = lambda samples: np.full(8, np.nan, np.float32)
        self.embedder.loaded = True
        self.assertIsNone(embed.from_parts([np.ones(16000 * 40, np.float32)], self.embedder, min_s=30.0))

    def test_a_stored_one_is_left_out_of_every_profile(self):
        _s, (one, two) = self.labelled([[(0, 40)], [(40, 80)]])
        a, b = self.name(one, "Ana"), self.name(two, "Bea")
        self.stored_print(a, one, voice=0)
        bad = self.stored_print(b, two, voice=1)
        self.conn.execute("UPDATE voiceprints SET vector = ? WHERE id = ?",
                          (np.full(4, np.nan, "<f4").tobytes(), bad))
        profiles = profile.load(self.conn, MODEL)
        self.assertEqual(list(profiles), [a])
        self.assertEqual(profile.match(one_hot(0), profiles).person_id, a)
        self.assertIsNone(profile.match(np.full(4, np.nan, np.float32), profiles))


class RuleTests(HeardCase):
    def test_too_little_speech_is_looked_at_again_under_another_rule(self):
        _s, (one, two) = self.labelled([(0, [(0, 40)]), (1, [(0, 38), (40, 45)])], kept=True)
        self.name(two, "Ana")
        self.run_steps()
        self.assertEqual(self.prints(), [])   # they spoke over each other
        self.assertEqual(voice_job._due(self.conn, voiceprints.key(self.conn, MODEL)), ([], []))
        rule = constants.VOICE_RULE
        self.addCleanup(setattr, constants, "VOICE_RULE", rule)
        constants.VOICE_RULE = rule + 1
        self.assertEqual(len(voice_job._due(self.conn, voiceprints.key(self.conn, MODEL))[1]), 1)


if __name__ == "__main__":
    unittest.main()
