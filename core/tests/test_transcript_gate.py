"""FR-9 post-transcription gate.

The corpus figures asserted here were measured on 2026-08-31 by transcribing the eleven
labelled device files of the 2026-07-29 drain with the shipped mlx large-v3-turbo
backend. The audio lives outside this repo by ruling (`~/Code/escuchito-corpus/`), so the
SCORES are pinned here rather than the files: these tests exist to stop the thresholds
drifting back across the measured boundary without someone re-measuring first.
"""
import unittest

from escuchito_core.pipeline.transcript_gate import (
    MIN_DISTINCT_NGRAMS,
    MIN_DURATION_S,
    NGRAM_N,
    decide_transcript,
    distinct_ngrams,
)

# The junk signature: Whisper looping one phrase, sometimes inside a single span.
LOOP = "And I'll give you one more time " * 12
THANKS = "Thank you. Thank you."
REAL = (
    "So in teams I'm going to share the sheet, but I don't have time right now to "
    "explain the whole thing. The deposit was corrected to four thousand and we have "
    "the week free from the third to the twelfth of November. Alex is handling the "
    "reservations handoff, and the guest who reserved last week wants the same unit."
)


class DistinctNgramsTests(unittest.TestCase):
    def test_repetition_saturates_instead_of_accumulating(self):
        # THE PROPERTY THE WHOLE GATE RESTS ON, stated exactly. A repeated phrase does
        # not score the same from the first repetition -- going round once contributes
        # the wrap-around grams -- but it stops growing after that, however long the loop
        # runs. The bound is the phrase's length, never the repetition count, which is
        # precisely what the whole-span drop-ratio signal could not see.
        phrase = "And I'll give you one more time. "
        twice = distinct_ngrams(phrase * 2)
        self.assertEqual(twice, distinct_ngrams(phrase * 20))
        self.assertEqual(twice, distinct_ngrams(phrase * 200))
        self.assertLess(twice, 12)

    def test_content_does_grow_the_count_without_a_ceiling(self):
        self.assertGreater(distinct_ngrams(REAL), 5 * distinct_ngrams(LOOP))
        # And unlike the loop, it keeps growing as more is said.
        self.assertGreater(distinct_ngrams(REAL + " " + REAL.replace("deposit", "invoice")),
                           distinct_ngrams(REAL))

    def test_texts_shorter_than_n_fall_back_to_distinct_words(self):
        # Without the fallback every one- to three-word transcript scores 0 and becomes
        # indistinguishable from silence.
        self.assertEqual(distinct_ngrams("thank you"), 2)
        self.assertEqual(distinct_ngrams("and"), 1)
        self.assertEqual(distinct_ngrams(""), 0)

    def test_accents_and_case_are_handled_as_one_word(self):
        self.assertEqual(distinct_ngrams("Reunión reunión REUNIÓN"), 1)

    def test_n_must_be_positive(self):
        with self.assertRaises(ValueError):
            distinct_ngrams("anything", n=0)


class MeasuredCorpusTests(unittest.TestCase):
    """The measured boundary, pinned so a change across it must re-measure first.

    REWRITTEN 2026-08-31 after mutation testing showed the previous version did not do
    what its own comment claimed. It asserted `7 <= MIN` and `MIN < 682 // 10`, which
    bounds the constant to [7, 67] -- so `MIN_DISTINCT_NGRAMS = 50` SURVIVED, a 7x raise
    toward the speech floor, under a comment promising "this test says so before the
    merge rather than after the loss". It also asserted the relationship symbolically at
    n=4 while never pinning `NGRAM_N`, so `NGRAM_N = 3` survived too and silently
    invalidated both measured figures.

    These now drive the real function against the recorded corpus scores, so they fail on
    a threshold change AND on an n change.
    """

    # (label, distinct 4-grams measured 2026-08-31, duration, is-real-speech)
    CORPUS = (
        ("offline-...1784907764, Product spec talk", 682, 313.0, True),
        ("offline-...1785246370, thank-you loop", 7, 96.3, False),
        ("offline-...1785211438", 1, 35.2, False),
        ("offline-...1785218061", 1, 32.2, False),
        ("offline-...1785243149", 1, 55.0, False),
    )

    def _verdict_for(self, score, duration):
        """Drive the real rule from a recorded score, without the audio.

        The corpus lives outside this repo by ruling, so the SCORES are the fixture. The
        text is synthesised to hit the recorded distinct-4-gram count exactly, which is
        checked, so this exercises decide_transcript rather than restating a constant.
        """
        words = " ".join(f"w{i}" for i in range(score + NGRAM_N - 1)) if score else ""
        self.assertEqual(distinct_ngrams(words), score)
        return decide_transcript(words, duration)

    def test_every_measured_junk_file_is_withheld(self):
        for label, score, duration, real in self.CORPUS:
            if real:
                continue
            with self.subTest(label):
                self.assertTrue(self._verdict_for(score, duration).junk)

    def test_the_measured_real_conversation_is_not_withheld(self):
        for label, score, duration, real in self.CORPUS:
            if not real:
                continue
            with self.subTest(label):
                self.assertFalse(self._verdict_for(score, duration).junk)

    def test_the_worst_junk_and_the_real_conversation_stay_on_opposite_sides(self):
        # The 97x margin is the finding. If a change narrows it to nothing, the two
        # assertions above still pass individually only while the boundary sits between
        # 7 and 682; this states that as one fact so the margin itself is visible.
        worst_junk = self._verdict_for(7, 96.3)
        real = self._verdict_for(682, 313.0)
        self.assertTrue(worst_junk.junk)
        self.assertFalse(real.junk)
        self.assertLess(worst_junk.distinct_ngrams, real.distinct_ngrams)

    def test_ngram_width_is_pinned_to_what_the_corpus_was_measured_at(self):
        # Both figures above were measured at n=4. Changing n silently invalidates them,
        # and the module's own comment says a 3-gram window fits INSIDE one repetition of
        # "We'll be right back", which is the failure n=4 was chosen to prevent.
        self.assertEqual(NGRAM_N, 4)

    def test_the_threshold_may_not_be_raised_toward_the_speech_floor(self):
        # The asymmetry, pinned as a real bound rather than a loose one. A false negative
        # publishes a near-empty transcript nobody minds; a false positive quarantines a
        # real conversation. The threshold sits AT the observed junk ceiling (7), so 8 is
        # the only value consistent with "below the lowest observed true positive" while
        # still catching everything measured. This is the test that must fail before a
        # later author re-makes the mistake FR-9 was amended for.
        self.assertEqual(MIN_DISTINCT_NGRAMS, 8)
        self.assertEqual(MIN_DURATION_S, 30.0)


class DecideTranscriptTests(unittest.TestCase):
    def test_long_and_empty_is_junk(self):
        verdict = decide_transcript(THANKS, 96.0)
        self.assertTrue(verdict.junk)
        self.assertIn("distinct", verdict.reason)

    def test_a_long_internal_loop_is_junk_despite_its_length_in_characters(self):
        # 372 characters of text, and the reason the character count alone is not the rule.
        self.assertGreater(len(LOOP), 300)
        self.assertTrue(decide_transcript(LOOP, 60.0).junk)

    def test_a_real_conversation_is_not_junk(self):
        self.assertFalse(decide_transcript(REAL, 313.0).junk)

    def test_a_short_recording_is_never_judged_however_empty(self):
        # Short real recordings are short. Content volume cannot separate a brief real
        # utterance from brief junk, and the gate must not pretend it can.
        verdict = decide_transcript("", 10.0)
        self.assertFalse(verdict.junk)
        self.assertEqual(verdict.reason, "too_short_to_judge")

    def test_a_brief_real_utterance_just_under_the_clock_survives(self):
        brief = "Yes, do it. I'll send the deposit today."
        self.assertLess(distinct_ngrams(brief), MIN_DISTINCT_NGRAMS)  # content cannot save it
        self.assertFalse(decide_transcript(brief, MIN_DURATION_S - 1).junk)  # the clock does

    def test_the_duration_boundary_is_inclusive_of_the_minimum(self):
        self.assertTrue(decide_transcript(THANKS, MIN_DURATION_S).junk)
        self.assertFalse(decide_transcript(THANKS, MIN_DURATION_S - 0.01).junk)

    def test_the_ngram_boundary_gates_at_the_threshold_and_passes_above_it(self):
        at = " ".join(f"w{i}" for i in range(MIN_DISTINCT_NGRAMS + NGRAM_N - 1))
        above = " ".join(f"w{i}" for i in range(MIN_DISTINCT_NGRAMS + NGRAM_N))
        self.assertEqual(distinct_ngrams(at), MIN_DISTINCT_NGRAMS)
        self.assertEqual(distinct_ngrams(above), MIN_DISTINCT_NGRAMS + 1)
        self.assertTrue(decide_transcript(at, 60.0).junk)
        self.assertFalse(decide_transcript(above, 60.0).junk)

    def test_the_verdict_carries_the_measurement_for_the_row(self):
        verdict = decide_transcript(THANKS, 96.0)
        self.assertEqual(verdict.distinct_ngrams, distinct_ngrams(THANKS))
        self.assertEqual(verdict.duration_s, 96.0)
        self.assertEqual(verdict.min_distinct_ngrams, MIN_DISTINCT_NGRAMS)
        self.assertEqual(verdict.min_duration_s, MIN_DURATION_S)

    def test_a_missing_duration_is_treated_as_zero_and_never_judged(self):
        self.assertFalse(decide_transcript("", None).junk)

    def test_thresholds_must_be_non_negative(self):
        with self.assertRaises(ValueError):
            decide_transcript("x", 60.0, min_distinct_ngrams=-1)
        with self.assertRaises(ValueError):
            decide_transcript("x", 60.0, min_duration_s=-1)


if __name__ == "__main__":
    unittest.main()
