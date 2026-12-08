"""The lines a span is cut into keep every spoken word, inside their own times (lane L33,
L05 rows 4, 9, 19 and 20; ENG-3)."""
import logging
import unittest

from escuchito_core.asr import postfilter
from escuchito_core.asr.backend import Segment, Word


def spaced(n, start=0.0, step=1.0, length=0.8, text="w{}"):
    return [Word(start + i * step, start + i * step + length, text.format(i)) for i in range(n)]


def long_span(words, text=None):
    text = " ".join(w.text for w in words) if text is None else text
    return Segment(words[0].start, max(w.end for w in words), text), words


class HeldWordTest(unittest.TestCase):
    def test_a_word_timed_wholly_after_a_long_span_keeps_its_text_at_the_spans_edge(self):
        """Row 9: a span over 15 s is stored as the text of its words, so a word dropped for
        its time was a word lost from the transcript. It is held to the span's end instead,
        and counted."""
        words = spaced(20)
        late = Word(30.0, 30.4, "late")
        segment = Segment(0.0, 19.8, " ".join(w.text for w in words) + " late")
        out = postfilter.clean([(segment, words + [late])])
        self.assertEqual(" ".join(s.text for s in out.segments).split()[-1], "late")
        self.assertIn(Word(19.8, 19.8, "late"), out.words)
        self.assertEqual(out.words_held, 1)

    def test_a_word_timed_wholly_before_its_span_is_held_to_its_start(self):
        out = postfilter.clean([(Segment(2.0, 3.0, "early a"), [Word(0.5, 1.0, "early"), Word(2.0, 3.0, "a")])])
        self.assertEqual([(w.start, w.end, w.text) for w in out.words], [(2.0, 2.0, "early"), (2.0, 3.0, "a")])
        self.assertEqual(out.words_held, 1)


class CutLineEndTest(unittest.TestCase):
    def test_a_cut_line_ends_by_the_time_the_next_line_starts(self):
        """Row 19: Parakeet stretches the last word before a pause over the pause, so that
        word can end after the next one starts. The line it ends stops where the next line
        starts, and the word is held with it: lines never overlap (SPK-4 places them)."""
        words = spaced(10) + [Word(10.0, 13.0, "stretched.")] + spaced(10, start=12.5)
        out = postfilter.clean([long_span(words)])
        self.assertGreater(len(out.segments), 1)
        for a, b in zip(out.segments, out.segments[1:]):
            self.assertLessEqual(a.end, b.start, (a, b))
        self.assertEqual((out.segments[0].end, out.segments[0].text.split()[-1]), (12.5, "stretched."))
        self.assertIn(Word(10.0, 12.5, "stretched."), out.words)


class BlankLineTest(unittest.TestCase):
    def test_a_cut_line_of_blank_words_only_is_not_stored_and_is_counted(self):
        """Row 20: a line's text is built from its non-blank words, so a stretch of blank
        words would be stored as a line with times and no text."""
        words = spaced(5) + spaced(30, start=5.0, text=" ") + spaced(3, start=35.0, text="z{}")
        out = postfilter.clean([long_span(words, text="w0 w1 w2 w3 w4 z0 z1 z2")])
        self.assertTrue(out.segments)
        self.assertEqual([s.text for s in out.segments if not s.text.strip()], [])
        self.assertEqual(" ".join(s.text for s in out.segments), "w0 w1 w2 w3 w4 z0 z1 z2")
        self.assertEqual(out.dropped, 1)


class TextDifferenceTest(unittest.TestCase):
    def test_a_cut_span_whose_text_holds_a_word_its_words_lack_is_logged_and_counted(self):
        """Row 4: a cut span's lines keep only its words' text. A word the span's text holds
        and its words do not is counted and logged (times and counts only, no text), so a
        real loss shows before anything changes what is stored."""
        words = spaced(20)
        text = " ".join(w.text for w in words[:10]) + " lost " + " ".join(w.text for w in words[10:])
        with self.assertLogs(postfilter.log, logging.WARNING) as logs:
            out = postfilter.clean([long_span(words, text=text)])
        self.assertEqual(out.text_differs, 1)
        message = logs.records[-1].getMessage()
        self.assertIn("0.0-19.8 s", message)
        self.assertNotIn("lost", message)
        self.assertNotIn("lost", " ".join(s.text for s in out.segments))

    def test_spans_whose_words_carry_their_text_are_not_counted(self):
        words = spaced(20, text="W{},")
        out = postfilter.clean([long_span(words, text=" ".join(w.text.lower() for w in words)),
                                (Segment(30.0, 31.0, "short extra"), [Word(30.0, 31.0, "short")])])
        self.assertEqual(out.text_differs, 0)


if __name__ == "__main__":
    unittest.main()
