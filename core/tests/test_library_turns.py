"""``library.turns``: lines split by speaker when read (SPK-4) and the person filter's rule (LIB-2)."""
import unittest

from escuchito_core.library import turns
from escuchito_core.library.turns import Turn

A, B = 11, 22


class SplitTests(unittest.TestCase):
    WORDS = [(0.0, 0.5, "Hello,"), (0.6, 1.4, "there."), (2.1, 2.4, "How"), (2.5, 2.7, "are"), (2.8, 3.5, "you?")]

    def test_a_line_is_split_where_the_speaker_changes_and_keeps_its_own_text(self):
        pieces = turns.split(0.0, 3.5, "Hello, there.  How are you?", self.WORDS,
                             [Turn(A, 0.0, 2.0), Turn(B, 2.0, 5.0)])
        self.assertEqual([(p.text, p.speaker_id, p.start_s, p.end_s) for p in pieces],
                         [("Hello, there.", A, 0.0, 1.4), ("How are you?", B, 2.1, 3.5)])

    def test_one_speaker_keeps_the_line_whole_with_its_own_times(self):
        pieces = turns.split(0.0, 3.6, "Hello, there.  How are you?", self.WORDS, [Turn(A, 0.0, 9.0)])
        self.assertEqual([(p.text, p.speaker_id, p.start_s, p.end_s) for p in pieces],
                         [("Hello, there.  How are you?", A, 0.0, 3.6)])

    def test_a_word_between_turns_stays_with_the_word_before_it_and_a_first_one_with_the_next(self):
        pieces = turns.split(0.0, 3.5, "Hello, there. How are you?", self.WORDS,
                             [Turn(A, 0.55, 1.5), Turn(B, 2.45, 5.0)])
        self.assertEqual([(p.text, p.speaker_id) for p in pieces], [("Hello, there. How", A), ("are you?", B)])

    def test_no_turns_is_one_piece_with_no_speaker(self):
        pieces = turns.split(0.0, 3.5, "Hello, there. How are you?", self.WORDS, [])
        self.assertEqual([(p.text, p.speaker_id) for p in pieces], [("Hello, there. How are you?", None)])

    def test_no_word_timings_puts_the_whole_line_under_who_holds_most_of_it(self):
        pieces = turns.split(10.0, 20.0, "an old line", [], [Turn(A, 0.0, 14.0), Turn(B, 14.0, 30.0)])
        self.assertEqual([(p.text, p.speaker_id, p.start_s, p.end_s) for p in pieces], [("an old line", B, 10.0, 20.0)])

    def test_words_the_text_does_not_hold_are_joined_by_spaces(self):
        words = [(0.0, 1.0, "uno"), (1.0, 2.0, "dos"), (2.0, 3.0, "tres")]
        pieces = turns.split(0.0, 3.0, "one two three", words, [Turn(A, 0.0, 1.5), Turn(B, 1.5, 3.0)])
        self.assertEqual([(p.text, p.speaker_id) for p in pieces], [("uno", A), ("dos tres", B)])


class RuleTests(unittest.TestCase):
    def test_more_than_half_of_the_line(self):
        self.assertTrue(turns.holds_most(0.0, 10.0, [Turn(A, 0.0, 6.0)]))
        self.assertFalse(turns.holds_most(0.0, 10.0, [Turn(A, 0.0, 5.0)]))       # half is not more than half
        self.assertFalse(turns.holds_most(0.0, 10.0, [Turn(A, 0.0, 4.0), Turn(A, 2.0, 5.0)]))   # overlap counted once
        self.assertTrue(turns.holds_most(0.0, 10.0, [Turn(A, 0.0, 3.0), Turn(A, 7.0, 10.0), Turn(A, 4.0, 4.5)]))

    def test_a_line_with_no_length_is_held_by_the_turn_it_falls_in(self):
        self.assertTrue(turns.holds_most(5.0, 5.0, [Turn(A, 4.0, 6.0)]))
        self.assertFalse(turns.holds_most(5.0, 5.0, [Turn(A, 6.0, 7.0)]))

    def test_main_speaker(self):
        self.assertEqual(turns.main_speaker(0.0, 10.0, [Turn(A, 0.0, 4.0), Turn(B, 4.0, 10.0)]), B)
        self.assertEqual(turns.main_speaker(0.0, 10.0, [Turn(B, 0.0, 5.0), Turn(A, 5.0, 10.0)]), B)   # a tie: who spoke first
        self.assertIsNone(turns.main_speaker(0.0, 10.0, [Turn(A, 20.0, 30.0)]))


class TurnIndexTests(unittest.TestCase):
    def test_around_gives_every_turn_touching_the_span_and_no_other(self):
        long = Turn(A, 0.0, 100.0)
        index = turns.TurnIndex([Turn(B, 30.0, 31.0), long, Turn(B, 10.0, 12.0), Turn(B, 50.0, 55.0)])
        self.assertEqual(index.around(40.0, 41.0), [long])
        self.assertEqual(index.around(11.0, 30.5), [long, Turn(B, 10.0, 12.0), Turn(B, 30.0, 31.0)])
        self.assertEqual(index.around(55.0, 55.0), [long])           # a turn ends where the span starts
        self.assertEqual(index.around(200.0, 300.0), [])
        self.assertEqual(index.around(50.0, 50.0), [long, Turn(B, 50.0, 55.0)])


class MergeTests(unittest.TestCase):
    def test_merges_are_followed_to_the_speaker_that_stays(self):
        into = {1: None, 2: 1, 3: 2, 4: 5, 5: 4, 6: 99}
        self.assertEqual(turns.resolve_merges(into), {1: 1, 2: 1, 3: 1, 4: 4, 5: 5, 6: 6})


class WordsForLinesTests(unittest.TestCase):
    def test_each_word_goes_to_the_line_its_middle_falls_in(self):
        lines = [(0.0, 2.0), (2.0, 4.0)]
        words = [(0.1, 0.5, "a"), (1.8, 2.4, "b"), (2.0, 2.2, "c"), (3.9, 4.0, "d"), (7.0, 8.0, "lost")]
        self.assertEqual(turns.words_for_lines(lines, words), [[(0.1, 0.5, "a")],
                                                              [(1.8, 2.4, "b"), (2.0, 2.2, "c"), (3.9, 4.0, "d")]])


if __name__ == "__main__":
    unittest.main()
