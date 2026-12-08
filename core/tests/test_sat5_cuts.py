"""SAT-5's checker at a cut, where the lost or doubled word repeats a word next to it or
one the stretch says often (lane L33, L05 rows 12 and 13)."""
import unittest

from tests._sat5_check import sat5_report
from tests.test_sat5_check import Fixture


def with_texts(manifest, *texts):
    return dict(manifest, turns=[dict(t, text=x) for t, x in zip(manifest["turns"], texts)])


class RepeatedWordAtACutTest(Fixture, unittest.TestCase):
    def setUp(self):
        self.manifest = self.MANIFEST

    def check(self, lines):
        return sat5_report(lines, self.manifest, [9.0, 19.0], 1.0)

    def test_a_lost_word_that_repeats_its_neighbour_right_after_a_cut_is_caught(self):
        """Row 12: the alignment may place the loss one word past the cut."""
        self.manifest = with_texts(self.MANIFEST, "One two three.", "Uno uno dos tres.", "Four five six.")
        r = self.check(self.GOOD)
        self.assertIn([9.0, "missing", ["uno"]], r["at_cuts"])

    def test_a_doubled_word_the_stretch_says_often_is_caught(self):
        """Row 13: the two lines at the cut hold the word no more often than the stretch says
        it, because the turn's other line holds the rest; the alignment shows the double."""
        self.manifest = with_texts(self.MANIFEST, "Three two three.", "Uno three dos three.", "Four five six.")
        lines = [[0.3, 7.9, "Three two three.", None], [9.8, 13.0, "Three. Uno three", None],
                 [13.2, 17.5, "dos three.", None], self.GOOD[2]]
        r = self.check(lines)
        self.assertIn([9.0, "doubled", ["three"]], r["at_cuts"])

    def test_repeated_words_said_and_heard_alike_pass(self):
        self.manifest = with_texts(self.MANIFEST, "Three two three.", "Uno uno three dos three.", "Four five six.")
        lines = [[0.3, 7.9, "Three two three.", None], [9.8, 13.0, "Uno uno three", None],
                 [13.2, 17.5, "dos three.", None], self.GOOD[2]]
        self.assertEqual(self.check(lines)["at_cuts"], [])


class RunOfOneWordAtACutTest(Fixture, unittest.TestCase):
    """A word lost from a run of one word said over and over that touches a cut: the
    alignment may place the loss anywhere in the run, as far from the cut as the run is
    long, and every place is the same loss (fix round 1, ADV-2)."""

    def check(self, said, heard):
        manifest = dict(self.MANIFEST, turns=[dict(t, text=x) for t, x in zip(self.MANIFEST["turns"], said)])
        return sat5_report(heard, manifest, [9.0, 19.0], 1.0)

    def after_the_cut(self, n, lost=None):
        run = ["uno"] * n
        kept = run if lost is None else run[:lost] + run[lost + 1:]
        said = ("One two three.", " ".join(run + ["dos", "tres."]), "Four five six.")
        return self.check(said, [self.GOOD[0], [9.8, 17.5, " ".join(kept + ["dos", "tres."]), None], self.GOOD[2]])

    def before_the_cut(self, n, lost=None):
        run = ["three"] * n
        kept = run if lost is None else run[:lost] + run[lost + 1:]
        said = (" ".join(["One", "two"] + run) + ".", "Uno dos tres.", "Four five six.")
        return self.check(said, [[0.3, 7.9, " ".join(["One", "two"] + kept) + ".", None], self.GOOD[1], self.GOOD[2]])

    def test_a_word_lost_anywhere_in_a_run_right_after_a_cut_is_caught(self):
        for n in (2, 3, 4, 5):
            for lost in range(n):
                with self.subTest(n=n, lost=lost):
                    self.assertEqual(self.after_the_cut(n, lost)["at_cuts"], [[9.0, "missing", ["uno"]]])

    def test_a_word_lost_anywhere_in_a_run_right_before_a_cut_is_caught(self):
        for n in (2, 3, 4, 5):
            for lost in range(n):
                with self.subTest(n=n, lost=lost):
                    self.assertEqual(self.before_the_cut(n, lost)["at_cuts"], [[9.0, "missing", ["three"]]])

    def test_a_run_heard_whole_on_either_side_of_a_cut_passes(self):
        for n in (2, 3, 4, 5):
            with self.subTest(n=n):
                self.assertEqual(self.after_the_cut(n)["at_cuts"], [])
                self.assertEqual(self.before_the_cut(n)["at_cuts"], [])

    def test_the_gates_case_three_alike_after_the_cut_the_first_lost(self):
        """The gate's reproduction at ``599f03a``: the deletion aligned two words past the
        cut, the turn kept 80% of its words (the floor), and every list came back empty."""
        r = self.after_the_cut(3, lost=0)
        failures = {k: r[k] for k in ("over_15s", "out_of_order", "outside", "jumps", "at_cuts",
                                      "turns_under_floor", "doubled") if r[k]}
        self.assertEqual(failures, {"at_cuts": [[9.0, "missing", ["uno"]]]})
        self.assertEqual(r["lowest_turn_share"], 0.8)

    def test_a_misheard_word_inside_a_run_at_a_cut_is_not_a_lost_word(self):
        """Guard: the loss the alignment makes of a misheard word in the run does not move
        past a word heard differently."""
        said = ("One two three.", "Uno uno uno.", "Four five six.")
        r = self.check(said, [self.GOOD[0], [9.8, 17.5, "Uno dos uno.", None], self.GOOD[2]])
        self.assertEqual(r["at_cuts"], [])

    def test_a_misheard_word_anywhere_in_a_run_on_either_side_of_a_cut_is_not_a_lost_word(self):
        """The alignment can write a misheard word as a word heard but not said and a word
        of the run lost at the run's far end; moved along the run, that loss meets the word
        heard, and the two are one misheard word."""
        for n in (2, 3, 4, 5):
            for k in range(n):
                with self.subTest(n=n, misheard=k, side="after"):
                    heard = ["uno"] * n
                    heard[k] = "si"
                    said = ("One two three.", " ".join(["uno"] * n) + ".", "Four five six.")
                    lines = [self.GOOD[0], [9.8, 17.5, " ".join(heard) + ".", None], self.GOOD[2]]
                    self.assertEqual(self.check(said, lines)["at_cuts"], [])
                with self.subTest(n=n, misheard=k, side="before"):
                    heard = ["three"] * n
                    heard[k] = "si"
                    said = (" ".join(["three"] * n) + ".", "Uno dos tres.", "Four five six.")
                    lines = [[0.3, 7.9, " ".join(heard) + ".", None], self.GOOD[1], self.GOOD[2]]
                    self.assertEqual(self.check(said, lines)["at_cuts"], [])

    def test_a_word_of_a_run_misheard_as_its_neighbour_at_a_cut_inside_a_turn_is_not_a_lost_word(self):
        """The alignment writes it as a word of the run lost and the neighbour heard twice;
        the fewest edits read it as one misheard word. The neighbour heard twice at the cut
        is still reported doubled, as before."""
        cases = [("Uno uno uno uno dos tres cuatro.", "Uno uno uno dos", "dos tres cuatro."),
                 ("Uno uno uno uno uno uno dos.", "Uno uno uno uno uno", "dos dos."),
                 ("Dos uno uno.", "Dos", "dos uno.")]
        for said, before, after in cases:
            with self.subTest(said=said):
                texts = ("One two three.", said, "Four five six.")
                lines = [self.GOOD[0], [10.0, 12.9, before, None], [13.1, 17.5, after, None], self.GOOD[2]]
                manifest = dict(self.MANIFEST, turns=[dict(t, text=x) for t, x in zip(self.MANIFEST["turns"], texts)])
                self.assertEqual(sat5_report(lines, manifest, [13.0], 1.0)["at_cuts"], [[13.0, "doubled", ["dos"]]])

    def test_a_word_lost_at_a_cut_between_two_runs_of_one_word_is_caught(self):
        """The alignment loses three words there and hears two of the run's words where none
        was lost; the fewest edits read it as the one word lost at the cut."""
        for said, before, after in (("Si si dos si si si si si si.", "Si si", "si si si si si si."),
                                    ("Si si dos si si si si.", "Si si", "si si si si.")):
            with self.subTest(said=said):
                texts = ("One two three.", said, "Four five six.")
                lines = [self.GOOD[0], [10.0, 12.9, before, None], [13.1, 17.5, after, None], self.GOOD[2]]
                manifest = dict(self.MANIFEST, turns=[dict(t, text=x) for t, x in zip(self.MANIFEST["turns"], texts)])
                self.assertEqual([(c, tag) for c, tag, _ in sat5_report(lines, manifest, [13.0], 1.0)["at_cuts"]],
                                 [(13.0, "missing")])

    def test_a_word_lost_at_a_cut_is_caught_while_a_word_away_from_it_is_heard_twice(self):
        """A word doubled well before or after the cut cannot stand in for the loss: reading
        the two as one misheard word takes more edits than a word lost and one doubled."""
        said = ("One two three four five.", "Uno dos tres cuatro cinco.", "Four five six.")
        cases = {"before": ("One one two three four five.", "Dos tres cuatro cinco."),
                 "after": ("One two three four five.", "Dos tres cuatro cinco cinco.")}
        for side, (a, b) in cases.items():
            with self.subTest(doubled=side):
                r = self.check(said, [[0.3, 7.9, a, None], [9.8, 17.5, b, None], self.GOOD[2]])
                self.assertIn([9.0, "missing", ["uno"]], r["at_cuts"])

    def test_a_word_doubled_into_a_line_of_its_own_one_word_from_the_cut_is_caught(self):
        """Guard: the alignment puts the copy one word before the cut, and the two lines at
        the cut hold the word once."""
        lines = [[0.3, 7.0, "One two three.", None], [7.2, 7.9, "three", None], self.GOOD[1], self.GOOD[2]]
        self.assertEqual(sat5_report(lines, self.MANIFEST, [9.0, 19.0], 1.0)["at_cuts"], [[9.0, "doubled", ["three"]]])


class AnotherErrorBesideALossAtACutTest(Fixture, unittest.TestCase):
    """A word misheard or heard extra near a cut stands in for at most one lost word, and
    only at its own place: a word lost at the cut beside it is still lost (fix round 2, RG1)."""

    def one_turn(self, before, middle, after):
        """One turn of 18 s cut at 13 s inside it, heard as three lines."""
        manifest = {"seconds": 20.0, "speakers": [{"id": "S1", "language": "en"}],
                    "turns": [{"speaker": "S1", "start_s": 0.0, "end_s": 18.0, "text": "P Q R S T B D A A C A A"}]}
        lines = [[0.3, 4.0, before, None], [4.2, 12.9, middle, None], [13.1, 17.5, after, None]]
        return sat5_report(lines, manifest, [13.0], 1.0)

    def test_a_word_lost_after_a_cut_is_caught_while_a_word_before_it_is_misheard_as_its_neighbour(self):
        """D heard as A, and C lost one word after the cut: one A heard too many cannot
        stand in for both D and C."""
        r = self.one_turn("P Q R S T B A", "A", "A A A")
        self.assertEqual(r["at_cuts"], [[13.0, "missing", ["c"]]])

    def test_the_loss_alone_is_caught_and_the_misheard_word_alone_and_every_word_heard_pass(self):
        """The controls of the case above."""
        self.assertEqual(self.one_turn("P Q R S T B D", "A", "A A A")["at_cuts"], [[13.0, "missing", ["c"]]])
        self.assertEqual(self.one_turn("P Q R S T B A", "A", "A C A A")["at_cuts"], [])
        self.assertEqual(self.one_turn("P Q R S T B D", "A", "A C A A")["at_cuts"], [])

    def inside_a_turn(self, said, before, after):
        texts = ("One two three.", said, "Four five six.")
        manifest = dict(self.MANIFEST, turns=[dict(t, text=x) for t, x in zip(self.MANIFEST["turns"], texts)])
        lines = [self.GOOD[0], [10.0, 12.9, before, None], [13.1, 17.5, after, None], self.GOOD[2]]
        return sat5_report(lines, manifest, [13.0], 1.0)["at_cuts"]

    def test_a_word_lost_one_word_before_a_cut_is_caught(self):
        """Guard: the one-word tolerance before the cut, as on the other side."""
        self.assertEqual(self.inside_a_turn("Uno dos tres cuatro cinco seis.", "Uno dos cuatro", "cinco seis."),
                         [[13.0, "missing", ["tres"]]])

    def test_a_word_lost_at_a_cut_is_caught_while_a_word_three_before_it_is_heard_extra(self):
        """The alignment writes the extra word and the loss as two blocks of four words that
        share three words; only the extra word and the lost word differ, at two places."""
        self.assertEqual(self.inside_a_turn("Dos si uno dos si dos uno.", "Dos si zork uno dos si", "uno."),
                         [[13.0, "missing", ["dos"]]])

    def test_a_word_lost_at_a_cut_is_caught_while_a_word_two_after_it_is_heard_extra(self):
        self.assertEqual(self.inside_a_turn("Dos no no dos no dos si.", "Dos", "no dos zork no dos si."),
                         [[13.0, "missing", ["no"]]])

    def test_a_word_lost_at_a_cut_is_caught_while_a_word_well_before_it_is_heard_extra(self):
        """A generated case of the same kind (seed 1, pair 1413 of this round's sweep)."""
        self.assertEqual(self.inside_a_turn("No tres tres no tres si tres.", "No tres zork tres no tres", "tres."),
                         [[13.0, "missing", ["si"]]])


class WordDoubledInARunAtACutTest(Fixture, unittest.TestCase):
    """A word of a run of one word said over and over, heard once more than said where the
    run crosses a cut and spread over several lines: the alignment may place the extra copy
    anywhere in the run, as far from the cut as the run is long (final round 1, ADV-F1)."""

    def check(self, said, *texts):
        """One turn of 18 s cut at 13 s inside it, heard as four lines."""
        manifest = {"seconds": 20.0, "speakers": [{"id": "S1", "language": "en"}],
                    "turns": [{"speaker": "S1", "start_s": 0.0, "end_s": 18.0, "text": said}]}
        times = [(0.3, 4.0), (4.2, 12.9), (13.1, 14.0), (14.2, 17.5)]
        lines = [[start, end, text, None] for (start, end), text in zip(times, texts)]
        return sat5_report(lines, manifest, [13.0], 1.0)["at_cuts"]

    def test_a_word_doubled_at_a_cut_in_a_run_over_several_lines_is_caught(self):
        """Four A said, five heard: one before the cut, four after it."""
        self.assertEqual(self.check("P Q R S T B C A A A A X", "P Q R S T B C", "A", "A A", "A A X"),
                         [[13.0, "doubled", ["a"]]])

    def test_the_same_run_heard_once_for_each_word_said_passes(self):
        self.assertEqual(self.check("P Q R S T B C A A A A X", "P Q R S T B C", "A", "A A", "A X"), [])

    def test_a_word_doubled_one_word_before_or_after_the_word_at_the_cut_is_caught(self):
        """The copy as far out as a lost word one word from the cut, on either side."""
        self.assertEqual(self.check("P Q A A B C X", "P P", "Q", "A A", "B C X"), [[13.0, "doubled", ["p"]]])
        self.assertEqual(self.check("P Q R S A B C", "P", "Q R", "S A", "A B C"), [[13.0, "doubled", ["a"]]])

    def test_a_made_up_word_heard_extra_at_the_cut_is_not_doubled(self):
        """Guard: only a word the stretch says can be doubled."""
        self.assertEqual(self.check("P Q R S A B C", "P Q", "R S", "Zork A", "B C"), [])

    def test_a_word_doubled_on_the_line_after_the_cut_that_ends_in_the_next_turn_is_caught(self):
        """That line overlaps the next turn a little, but is a line at the cut: its words
        are the stretch's own, even where the next turn starts with the same word."""
        for text, line in (("Four five six.", "Four five six."), ("A five six.", "A five six.")):
            with self.subTest(next_turn=text):
                manifest = {"seconds": 30.0, "speakers": [{"id": "S1", "language": "en"}, {"id": "S2", "language": "es"}],
                            "turns": [{"speaker": "S1", "start_s": 0.0, "end_s": 18.0, "text": "P Q R S T B C A A A A A A"},
                                      {"speaker": "S2", "start_s": 18.1, "end_s": 25.0, "text": text}]}
                lines = [[0.3, 4.0, "P Q R S T B C A A A", None], [4.2, 12.9, "A", None], [13.1, 18.3, "A A A", None],
                         [18.5, 24.8, line, None]]
                self.assertEqual(sat5_report(lines, manifest, [13.0], 1.0)["at_cuts"], [[13.0, "doubled", ["a"]]])

    def three_turns(self, said, lines, cut):
        manifest = dict(self.MANIFEST, turns=[dict(t, text=x) for t, x in zip(self.MANIFEST["turns"], said)])
        return sat5_report(lines, manifest, [cut], 1.0)["at_cuts"]

    def test_words_of_another_turn_on_a_line_across_two_turns_are_not_doubled_at_the_cut(self):
        """Guard: a line that also reaches a turn beyond the stretch carries that turn's words;
        read as heard extra, a tie could slide one of them to the cut. At the stretch's end,
        with the line at the cut long or one word, and at its start."""
        after = ("One two three.", "Bravo juliett no echo no mike.", "Bravo echo no mike.")
        across = [12.2, 26.0, "no echo no mike. Bravo echo no mike.", None]
        cases = {"end": (after, [self.GOOD[0], [10.0, 10.8, "Bravo", None], [11.2, 12.0, "juliett", None], across], 11.0),
                 "end, one word at the cut": (after, [self.GOOD[0], [10.0, 10.8, "Bravo", None], [11.2, 11.8, "juliett", None],
                                                      [12.2, 12.8, "no", None], [13.0, 26.0, across[2][3:], None]], 12.0),
                 "end, after three lines": (after, [self.GOOD[0], [10.0, 10.8, "Bravo juliett", None], [11.0, 11.4, "no", None],
                                                    [11.8, 12.2, "echo", None], [12.4, 26.0, across[2][8:], None]], 11.6),
                 "start": (("Mike no echo bravo.", "Mike no echo no juliett bravo.", "Four five six."),
                           [[2.0, 15.8, "Mike no echo bravo. Mike no echo no", None], [16.0, 16.8, "juliett", None],
                            [17.2, 17.9, "bravo.", None], self.GOOD[2]], 17.0)}
        for name, (said, lines, cut) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.three_turns(said, lines, cut), [])

    def test_a_word_doubled_one_word_from_the_cut_on_a_line_across_two_turns_is_caught(self):
        """The line carries the turn before's last words too; the copy sits among the
        stretch's own words, so it is a word heard extra, even where the turn before says
        the same word, or the line overlaps that turn by under half a second and the turn
        does not say the word."""
        cases = {"turn before ends otherwise": ("One two three mike uno.", "Golf bravo", "mike uno. Golf bravo bravo", 6.5),
                 "turn before says the word": ("One two three mike bravo.", "Golf bravo", "mike bravo. Golf bravo bravo", 6.5),
                 "barely overlapping": ("One two three mike uno.", "Golf bravo", "uno. Golf bravo bravo", 7.7),
                 "the stretch's first word": ("One two three mike uno.", "Bravo", "uno. Bravo bravo", 7.7)}
        for name, (before, first, carried, start) in cases.items():
            with self.subTest(name):
                said = (before, first + " echo india.", "Four five six.")
                lines = [[0.3, 6.0, "One two three", None], [start, 14.9, carried, None],
                         [15.0, 15.8, "echo", None], [16.2, 17.5, "india.", None], self.GOOD[2]]
                self.assertEqual(self.three_turns(said, lines, 16.0), [[16.0, "doubled", ["bravo"]]])

    def test_a_turns_last_word_on_a_line_that_barely_overlaps_it_is_not_doubled(self):
        """Guard: the line overlaps the turn by less than half a second, so the stretch does
        not take that turn in, yet the line carries the turn's last word, the word of the run
        that reaches the cut."""
        said = ("One two three hotel.", "Hotel hotel hotel hotel hotel hotel mike golf.", "Four five six.")
        lines = [[0.3, 7.0, "One two three", None], [7.7, 12.2, "hotel. Hotel hotel", None], [12.4, 12.9, "hotel", None],
                 [13.1, 13.6, "hotel", None], [13.8, 17.5, "hotel hotel mike golf.", None], self.GOOD[2]]
        self.assertEqual(self.three_turns(said, lines, 13.0), [])


if __name__ == "__main__":
    unittest.main()
