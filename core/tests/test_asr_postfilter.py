"""The engine-neutral filters (ENG-5) and lines of at most 15 seconds (ENG-3), lane L05.

The two filters were written for Whisper's failure modes (lesson L2), so these tests keep
the Whisper-shaped strings they were proved on. Parakeet's own output on ambient audio
made in a test (room tone, silence) is empty: measured on the mini on 2026-11-20 over
ten synthetic cases, from silence to pink noise at -20 dBFS and five minutes long; the
live test in ``test_engine_live`` runs it again. So the Parakeet-side case here is that
empty output gives no line and no error.
"""
import unittest

from escuchito_core.asr import postfilter
from escuchito_core.asr.backend import Segment, Word


class DegenerateTextTest(unittest.TestCase):
    """The first filter, carried from ``asr/mlx_backend.py:127-133``."""

    def test_fewer_than_eight_words_are_never_degenerate(self):
        self.assertFalse(postfilter.degenerate("the the the the the the the"))

    def test_varied_words_are_kept(self):
        self.assertFalse(postfilter.degenerate("one two three four five six seven eight nine"))

    def test_exactly_six_in_ten_is_kept_and_seven_in_ten_is_dropped(self):
        self.assertFalse(postfilter.degenerate("the the the the the the a b c d"))
        self.assertTrue(postfilter.degenerate("the the the the the the the a b c"))

    def test_punctuation_and_case_are_ignored_when_counting(self):
        self.assertTrue(postfilter.degenerate("The, the. the! the? the the the the the"))
        self.assertTrue(postfilter.degenerate("¿Gracias? gracias, gracias. ¡gracias! gracias gracias gracias gracias"))


def span(start, end, text, words=None):
    """An engine span: its segment and its words. ``words`` defaults to the text's words,
    spread evenly over the span (enough for the filters, which read text)."""
    if words is None:
        parts = text.split()
        step = (end - start) / max(len(parts), 1)
        words = [Word(start + i * step, start + (i + 1) * step, w) for i, w in enumerate(parts)]
    return Segment(start, end, text), list(words)


class FiltersTest(unittest.TestCase):
    def test_a_run_of_identical_lines_keeps_its_first_two(self):
        """The second filter, carried from ``asr/mlx_backend.py:228-238``: "It's hard." x30
        over ambient noise was the case it was written for."""
        out = postfilter.clean([
            span(0.0, 1.0, "Hello world"),
            span(1.0, 2.0, "It's hard."),
            span(2.0, 3.0, "It's hard"),
            span(3.0, 4.0, "it's hard!"),
            span(4.0, 5.0, "It's hard?"),
            span(5.0, 6.0, "Goodbye now"),
        ])
        self.assertEqual([s.text for s in out.segments],
                         ["Hello world", "It's hard.", "It's hard", "Goodbye now"])
        self.assertEqual(out.dropped, 2)
        self.assertEqual([w.text for w in out.words],
                         ["Hello", "world", "It's", "hard.", "It's", "hard", "Goodbye", "now"])

    def test_a_repeat_after_another_line_starts_a_new_run(self):
        out = postfilter.clean([span(0, 1, "Yes."), span(1, 2, "Yes."), span(2, 3, "No."),
                                span(3, 4, "Yes."), span(4, 5, "Yes.")])
        self.assertEqual([s.text for s in out.segments], ["Yes.", "Yes.", "No.", "Yes.", "Yes."])
        self.assertEqual(out.dropped, 0)

    def test_a_degenerate_span_goes_with_its_words_and_an_empty_one_is_skipped(self):
        out = postfilter.clean([
            span(0.0, 2.0, "Hello world"),
            span(2.0, 2.5, "   ", words=[]),
            span(3.0, 5.0, "the the the the the the the the the"),
            span(5.0, 6.0, "Hola mundo"),
        ])
        self.assertEqual([(s.start, s.end, s.text) for s in out.segments],
                         [(0.0, 2.0, "Hello world"), (5.0, 6.0, "Hola mundo")])
        self.assertEqual([w.text for w in out.words], ["Hello", "world", "Hola", "mundo"])
        self.assertEqual(out.dropped, 2)

    def test_a_long_degenerate_span_is_dropped_whole_before_it_is_cut(self):
        out = postfilter.clean([span(0.0, 30.0, " ".join(["gracias"] * 40))])
        self.assertEqual((out.segments, out.words, out.dropped), ([], [], 1))

    def test_parakeets_output_on_room_tone_and_silence_gives_no_line(self):
        """Parakeet wrote no segment and no word for any ambient case on the mini."""
        out = postfilter.clean([])
        self.assertEqual((out.segments, out.words, out.dropped), ([], [], 0))


def timed(*rows):
    """Words from (start, end, text) rows, and their span (Parakeet's segments run to 30 s)."""
    words = [Word(a, b, t) for a, b, t in rows]
    return Segment(words[0].start, words[-1].end, " ".join(w.text for w in words)), words


def lines(spans):
    return [(round(s.start, 3), round(s.end, 3), s.text) for s in postfilter.clean(spans).segments]


class LineLengthTest(unittest.TestCase):
    """ENG-3: lines of at most 15 seconds, cut at a sentence end or a pause."""

    def test_a_span_of_fifteen_seconds_or_less_stays_one_line(self):
        seg = Segment(2.0, 17.0, "Hola. Buenos días, ¿cómo estás?")
        self.assertEqual(lines([(seg, [Word(2.0, 2.6, "Hola."), Word(3.0, 17.0, "días")])]),
                         [(2.0, 17.0, "Hola. Buenos días, ¿cómo estás?")])

    def test_a_long_span_is_cut_after_the_last_sentence_end_that_fits(self):
        rows = [(i, i + 0.9, f"w{i}") for i in range(24)]
        rows[9] = (9, 9.9, "nine.")
        rows[13] = (13, 13.9, "thirteen?")
        self.assertEqual(lines([timed(*rows)]), [
            (0.0, 13.9, "w0 w1 w2 w3 w4 w5 w6 w7 w8 nine. w10 w11 w12 thirteen?"),
            (14.0, 23.9, "w14 w15 w16 w17 w18 w19 w20 w21 w22 w23"),
        ])

    def test_with_no_sentence_end_it_is_cut_at_the_longest_pause(self):
        rows = [(i, i + 0.9, f"a{i}") for i in range(7)] + [(i + 1, i + 1.9, f"b{i}") for i in range(7, 20)]
        out = lines([timed(*rows)])
        self.assertEqual([(a, b) for a, b, _ in out], [(0.0, 6.9), (8.0, 20.9)])
        self.assertEqual(out[0][2], "a0 a1 a2 a3 a4 a5 a6")

    def test_a_sentence_end_wins_over_a_longer_pause_without_one(self):
        rows = [(i, i + 0.9, f"w{i}") for i in range(5)] + [(i + 0.5, i + 1.4, f"x{i}") for i in range(5, 22)]
        rows[3] = (3, 3.9, "three.")  # the pause after w4 (0.6 s) is longer than the one after it
        out = lines([timed(*rows)])
        self.assertEqual(out[0], (0.0, 3.9, "w0 w1 w2 three."))
        self.assertTrue(all(b - a <= 15.0 for a, b, _ in out), out)

    def test_a_pause_the_engine_folds_into_the_word_before_it_still_counts(self):
        """Parakeet gives the last word before a pause the pause's time: on the mini, a word
        said in about half a second ran from 2.72 to 9.52 s, then 0.32 s to the next word.
        Here a5 (said in 0.4 s, stretched to 8.0) hides a 4.5 s pause behind a 0.2 s gap,
        beside a plain 0.3 s gap after a2. The line keeps the engine's times."""
        rows = [(0.0, 0.4, "a0"), (0.5, 0.9, "a1"), (1.0, 1.4, "a2"), (1.7, 2.1, "a3"), (2.2, 2.6, "a4"),
                (2.7, 8.0, "a5")] + [(8.2 + n * 0.5, 8.6 + n * 0.5, f"b{n}") for n in range(20)]
        self.assertEqual([(a, b) for a, b, _ in lines([timed(*rows)])], [(0.0, 8.0), (8.2, 18.1)])

    def test_speech_with_no_sentence_end_and_no_pause_still_gives_lines_of_fifteen_seconds_or_less(self):
        rows = [(i * 0.5, i * 0.5 + 0.4, f"w{i}") for i in range(100)]
        self.assertEqual([(a, b) for a, b, _ in lines([timed(*rows)])],
                         [(0.0, 14.9), (15.0, 29.9), (30.0, 44.9), (45.0, 49.9)])

    def test_one_word_longer_than_fifteen_seconds_is_held_to_fifteen(self):
        self.assertEqual(lines([timed((0.0, 0.5, "Hmm."), (1.0, 40.0, "aaah"), (40.5, 41.0, "ok"))]),
                         [(0.0, 0.5, "Hmm."), (1.0, 16.0, "aaah"), (40.5, 41.0, "ok")])

    def test_a_long_spans_last_word_stretched_past_fifteen_seconds_ends_its_own_line(self):
        """Parakeet gives the last word before a pause the pause's time: a speaker's last
        word before a silence of 15 s or more, inside one engine span, runs past the limit
        from its own start. It makes a line of its own, held to the limit."""
        out = lines([timed((3.0, 3.4, "a"), (3.5, 4.2, "b"), (4.3, 24.0, "c"))])
        self.assertEqual(out, [(3.0, 4.2, "a b"), (4.3, 19.3, "c")])

    def test_a_one_word_span_over_fifteen_seconds_with_no_word_times_is_held_to_fifteen(self):
        out = postfilter.clean([(Segment(0.0, 20.0, "Hmm"), [])])
        self.assertEqual(([(s.start, s.end, s.text) for s in out.segments], out.words), ([(0.0, 15.0, "Hmm")], []))

    def test_a_long_span_without_word_times_is_still_cut_and_invents_no_word_times(self):
        text = " ".join(f"w{i}" for i in range(20))
        out = postfilter.clean([(Segment(0.0, 30.0, text), [])])
        self.assertTrue(all(s.end - s.start <= 15.0 for s in out.segments), out.segments)
        self.assertEqual(" ".join(s.text for s in out.segments), text)
        self.assertEqual((out.segments[0].start, out.segments[-1].end), (0.0, 30.0))
        self.assertEqual(out.words, [])

    def test_repeats_are_counted_on_the_lines_after_the_cut(self):
        """One 43-second span of the same 14-second sentence three times: not degenerate as a
        span (3 of 21 words), but cut into three identical lines, of which the third goes."""
        words = "one two three four five six seven.".split()
        rows = [(14.5 * k + 2 * i, 14.5 * k + 2 * i + 1.9, w) for k in range(3) for i, w in enumerate(words)]
        out = postfilter.clean([timed(*rows)])
        self.assertEqual([(s.start, s.end, s.text) for s in out.segments],
                         [(0.0, 13.9, "one two three four five six seven."),
                          (14.5, 28.4, "one two three four five six seven.")])
        self.assertEqual((len(out.words), out.dropped), (14, 1))



def words_of(out):
    return [(round(w.start, 3), round(w.end, 3), w.text) for w in out.words]


class WordTimesTest(unittest.TestCase):
    """The stored words are in time order and each lies inside its line, whatever times the
    engine gave them: SPK-4 (L11) places lines by their words' times."""

    def test_words_the_engine_gives_out_of_order_are_stored_in_time_order(self):
        out = postfilter.clean([span(0.0, 3.0, "a b c", [Word(1.0, 1.5, "b"), Word(0.0, 0.5, "a"), Word(2.0, 3.0, "c")])])
        self.assertEqual(words_of(out), [(0.0, 0.5, "a"), (1.0, 1.5, "b"), (2.0, 3.0, "c")])
        self.assertEqual([(s.start, s.end, s.text) for s in out.segments], [(0.0, 3.0, "a b c")])

    def test_a_word_reaching_outside_its_span_is_held_to_it_and_one_wholly_outside_is_held_and_counted(self):
        out = postfilter.clean([
            span(1.0, 3.0, "a b c", [Word(0.8, 1.5, "a"), Word(2.0, 3.6, "b"), Word(5.0, 5.5, "c")]),
            span(6.0, 7.0, "d", [Word(6.0, 7.0, "d")]),
        ])
        self.assertEqual(words_of(out), [(1.0, 1.5, "a"), (2.0, 3.0, "b"), (3.0, 3.0, "c"), (6.0, 7.0, "d")])
        self.assertEqual((out.words_held, out.dropped), (1, 0))

    def test_a_word_stretched_past_its_lines_held_end_is_held_to_it(self):
        """A word longer than 15 s makes a line held to 15 s; the word is held with it."""
        out = postfilter.clean([timed((0.0, 0.5, "Hmm."), (0.6, 20.0, "aaah"), (20.5, 21.0, "ok"))])
        self.assertEqual([(s.start, s.end) for s in out.segments], [(0.0, 0.5), (0.6, 15.6), (20.5, 21.0)])
        self.assertEqual(words_of(out), [(0.0, 0.5, "Hmm."), (0.6, 15.6, "aaah"), (20.5, 21.0, "ok")])

    def test_every_stored_word_lies_inside_its_line_after_a_cut(self):
        """Out of order inside a long span, one word ending after the next: each line's words
        stay inside it, in time order."""
        rows = [(i * 1.0, i * 1.0 + 0.8, f"w{i}") for i in range(25)]
        rows[5] = (5.0, 6.9, "w5")       # ends after w6 does
        rows[10], rows[11] = rows[11], rows[10]
        seg, words = timed(*rows)
        out = postfilter.clean([(Segment(0.0, 24.8, seg.text), words)])
        stored = [(w.start, w.end) for w in out.words]
        self.assertEqual(stored, sorted(stored, key=lambda t: t[0]))
        for w in out.words:
            line = next(s for s in out.segments if s.start <= w.start <= s.end)
            self.assertLessEqual(line.start, w.start, (w, line))
            self.assertLessEqual(w.end, line.end, (w, line))


if __name__ == "__main__":
    unittest.main()
