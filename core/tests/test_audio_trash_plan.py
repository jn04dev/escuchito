"""A source that a sharer's unfinished Trash plan still has to move is left to that plan
(lane L31, fix round 2, A1-R2).

While a recording that shares a source has a committed Trash plan whose move has not
completed, ``guards.remove_source`` answers ``SHARED`` when that plan lists the file as an
item not yet done (the plan moves it to the Mac Trash, so the caller's row may end), and
``REFUSED``, as before, when an unfinished plan left the file out or cannot be read. So a
sharer whose conversion failed for good no longer waits on the Trash while the Trash waits
on it.

Every file here is made by the test in a scratch home (``tests._audio_home``).
"""
import itertools
import os
import unittest
from unittest import mock

from tests._audio_home import NOW, AudioHome, speech_wav
from tests._audio_rows import DUE, import_row
from tests.test_audio_trash_unfinished import TrashBin, empty_deleted
from escuchito_core import review
from escuchito_core.audio_store import convert, expire, guards, states
from escuchito_core.settings import Settings

ROUND = {"the Trash": lambda case: empty_deleted(case.home, case.bin),
         "expiry": lambda case: expire.expire(case.home.conn, case.home.paths, Settings(), DUE),
         "the start-up clean-up": lambda case: convert.startup_cleanup(case.home.reconcile_ctx(first_tick=True))}


class FailedMove:
    """Fix round 1's case: A, imported and kept, and B, a re-transcribe of the same staged
    copy whose transcription failed, share the copy; B is in Deleted, its Trash plan lists
    the copy (A needs it no more), and the move fails. With ``b_kept``, B was kept instead,
    so its own segment needs the copy no more either and its plan lists its kept file too."""

    def __init__(self, test, b_kept=False):
        self.test = test
        self.home = home = AudioHome(test)
        self.copy = home.place(speech_wav(60), "staging", "abc-1.wav")
        self.original = self.copy.read_bytes()
        a_session = home.session(kind="ingest")
        import_row(home, a_session, "processed")
        self.a = self.keep(home.segment(a_session, path=self.copy, source="file", duration_s=60.0, state="kept"))
        self.b_session = home.session(kind="ingest", status="published" if b_kept else "failed")
        import_row(home, self.b_session, "processed")
        if b_kept:
            self.keep(home.segment(self.b_session, path=self.copy, source="file", duration_s=60.0, state="kept"))
        else:
            home.segment(self.b_session, path=self.copy, source="file", status="failed", duration_s=60.0)
        home.review(self.b_session, {"deleted": True, "deleted_at": NOW.isoformat()})
        self.bin = TrashBin(home)
        self.bin.failing = True
        test.assertEqual(empty_deleted(home, self.bin)["failed"], 1)
        test.assertIn(str(self.copy), [item["path"] for item in self.plan(self.b_session)["files"]])

    def keep(self, segment) -> int:
        """The kept segment's kept file, recorded."""
        kept = states.kept_file(self.home.paths, segment)
        kept.parent.mkdir(exist_ok=True)
        kept.write_bytes(b"synthetic kept audio")
        self.home.conn.execute("UPDATE segments SET kept_audio_path = ? WHERE id = ?", (str(kept), segment))
        return segment

    def plan(self, session) -> dict:
        return review.metadata(self.home.conn, session)["trash_plan"]

    def re_transcribe(self, state=None) -> int:
        """Another recording naming the same copy, made after B's plan."""
        session = self.home.session(kind="ingest")
        import_row(self.home, session, "processed")
        return self.home.segment(session, path=self.copy, source="file", duration_s=60.0, state=state)

    def deleted_sharer(self) -> int:
        """E, another re-transcribe of the copy whose transcription failed, with a transcript,
        put in Deleted now: its plan, made by a Trash pass whose mover fails, leaves the copy
        out (B still needs it) and lists the transcript."""
        session = self.home.session(kind="ingest", status="failed")
        self.home.segment(session, path=self.copy, source="file", status="failed", duration_s=60.0)
        transcript = self.home.paths.library_dir / f"{session}.md"
        transcript.parent.mkdir(exist_ok=True)
        transcript.write_text("synthetic transcript\n")
        self.home.conn.execute("UPDATE sessions SET transcript_path = ? WHERE id = ?", (str(transcript), session))
        self.home.review(session, {"deleted": True, "deleted_at": NOW.isoformat()})
        failing, self.bin.failing = self.bin.failing, True
        empty_deleted(self.home, self.bin)
        self.bin.failing = failing
        self.test.assertEqual([item["path"] for item in self.plan(session)["files"]], [str(transcript)])
        return session

    def assert_never_removed_outside_the_trash(self, when=""):
        if self.copy.exists():
            self.test.assertEqual(self.copy.read_bytes(), self.original, when)
        else:
            self.test.assertIn("abc-1.wav", self.bin.names(), f"the copy was removed outside the Mac Trash {when}")
            self.test.assertEqual((self.bin.folder / "abc-1.wav").read_bytes(), self.original, when)

    def assert_ended(self, *segments):
        """The copy is in the stand-in Mac Trash with its bytes, nothing is left in
        ``staging/``, B's move has completed, and no row outside the Trash is left for expiry
        (a recording in the Trash is passed over)."""
        for segment in segments:
            row = self.home.row(segment)
            self.test.assertEqual((row["kept_audio_state"], row["kept_audio_path"]), ("expired", None),
                                  f"segment {segment}'s expiry has not ended")
        self.test.assertTrue(review.metadata(self.home.conn, self.b_session).get("trashed_at"),
                             "B's move to the Trash has not completed")
        self.test.assertIn("abc-1.wav", self.bin.names())
        self.test.assertEqual((self.bin.folder / "abc-1.wav").read_bytes(), self.original)
        self.test.assertEqual(os.listdir(self.home.paths.staging_dir), [])
        self.test.assertEqual(self.home.conn.execute(
            f"SELECT id FROM segments WHERE {states.expirable()} AND session_id != ?", (self.b_session,)).fetchall(), [])


class GateCaseTests(unittest.TestCase):
    """Re-gate 1's case (F1): C, a re-transcribe of the copy made after B's plan, ends with its
    conversion failed for good, and is past its retention. Before, C's expiry was refused while
    B's plan was unfinished, and B's retried move refused a file C still needed: each waited
    on the other for good."""

    def test_it_ends_within_two_rounds_in_each_order(self):
        for b_kept, order in itertools.product((False, True), itertools.permutations(ROUND)):
            with self.subTest(b="kept" if b_kept else "failed to transcribe", order=order):
                case = FailedMove(self, b_kept)
                c = case.re_transcribe(state="failed")
                case.bin.failing = False
                for n in range(2):
                    for step in order:
                        ROUND[step](case)
                        case.assert_never_removed_outside_the_trash(f"(round {n + 1}, {step})")
                case.assert_ended(c, case.a)


class AnswerTests(unittest.TestCase):
    """``remove_source``'s answer for A's copy by what B's unfinished plan says of it. Nothing
    is removed in any case."""

    def setUp(self):
        self.case = FailedMove(self)
        self.item = self.case.plan(self.case.b_session)["files"][0]

    def answer(self, plan=None) -> str:
        case = self.case
        if plan is not None:
            record = review.metadata(case.home.conn, case.b_session)
            case.home.review(case.b_session, {**record, "trash_plan": plan})
        outcome = guards.remove_source(case.home.conn, case.home.paths, case.a, case.copy)
        case.assert_never_removed_outside_the_trash()
        self.assertTrue(case.copy.exists())
        return outcome

    def test_a_plan_that_lists_the_file_not_yet_moved_takes_it(self):
        self.assertEqual(self.answer(), guards.SHARED)

    def test_a_plan_that_left_the_file_out_or_moved_it_already_holds_it(self):
        link = self.case.copy.with_name("abc-1-link.wav")
        link.symlink_to(self.case.copy)
        for name, files in (("left out", []),
                            ("moved already", [{**self.item, "done": True, "trash_path": "elsewhere"}]),
                            ("a link's name, not the file's", [{**self.item, "path": str(link)}])):
            with self.subTest(name):
                self.assertEqual(self.answer({"files": files, "preserved_external": 0}), guards.REFUSED)

    def test_a_plan_that_cannot_be_read_holds_it(self):
        item = self.item
        for name, plan in (("not an object", "a plan"), ("a list", [item]), ("no files", {}),
                           ("files not a list", {"files": item}), ("an item not an object", {"files": [item, 1]}),
                           ("no done", {"files": [{k: v for k, v in item.items() if k != "done"}]}),
                           ("done not a truth value", {"files": [{**item, "done": 0}]}),
                           ("no path", {"files": [{k: v for k, v in item.items() if k != "path"}]}),
                           ("a path not text", {"files": [{**item, "path": 7}]}),
                           ("no kind", {"files": [{k: v for k, v in item.items() if k != "kind"}]}),
                           ("no identity", {"files": [{k: v for k, v in item.items() if k != "identity"}]})):
            with self.subTest(name):
                self.assertEqual(self.answer(plan), guards.REFUSED)

    def test_a_review_record_that_is_not_json_raises_before_anything_is_removed(self):
        self.case.home.conn.execute("UPDATE meta SET value = '{not json' WHERE key = ?",
                                    (f"review.{self.case.b_session}",))
        with self.assertRaises(ValueError):
            self.answer()
        self.assertTrue(self.case.copy.exists())


class SeveralSharersTests(unittest.TestCase):
    """With several recordings whose plans are unfinished, ``REFUSED`` wins: the copy is left
    to the plans only when every one of them still has it to move."""

    def setUp(self):
        self.case = FailedMove(self)
        self.e_session = self.case.deleted_sharer()

    def answer(self, e_plan=None) -> str:
        case = self.case
        if e_plan is not None:
            record = review.metadata(case.home.conn, self.e_session)
            case.home.review(self.e_session, {**record, "trash_plan": e_plan})
        outcome = guards.remove_source(case.home.conn, case.home.paths, case.a, case.copy)
        self.assertTrue(case.copy.exists())
        self.assertEqual(case.copy.read_bytes(), case.original)
        return outcome

    def test_one_plan_that_leaves_the_file_out_holds_it(self):
        self.assertEqual(self.answer(), guards.REFUSED)

    def test_one_plan_that_cannot_be_read_holds_it(self):
        self.assertEqual(self.answer("a plan"), guards.REFUSED)

    def test_plans_that_all_list_the_file_not_yet_moved_take_it(self):
        b_item = self.case.plan(self.case.b_session)["files"][0]
        e_plan = self.case.plan(self.e_session)
        self.assertEqual(self.answer({**e_plan, "files": e_plan["files"] + [b_item]}), guards.SHARED)

    def test_a_plan_that_has_completed_holds_nothing(self):
        self.case.bin.failing = False
        self.assertEqual(empty_deleted(self.case.home, self.case.bin)["trashed"], 1)   # E's; B's is refused
        self.assertTrue(review.metadata(self.case.home.conn, self.e_session).get("trashed_at"))
        self.assertEqual(self.answer(), guards.SHARED)

    def test_the_failed_sharer_waits_for_the_plan_that_left_the_file_out_then_ends(self):
        # E's plan left the copy out (B still needed it). C, a re-transcribe made after both
        # plans, failed to convert for good and is past its retention.
        case = self.case
        c = case.re_transcribe(state="failed")
        expire.expire(case.home.conn, case.home.paths, Settings(), DUE)
        self.assertEqual(case.home.row(c)["kept_audio_state"], "failed")   # held: E's plan left it out
        case.assert_never_removed_outside_the_trash()
        self.assertTrue(case.copy.exists())
        case.bin.failing = False
        for _ in range(2):
            for step in ROUND.values():
                step(case)
                case.assert_never_removed_outside_the_trash()
        self.assertTrue(review.metadata(case.home.conn, self.e_session).get("trashed_at"))
        case.assert_ended(c, case.a)


class KeepStepTests(unittest.TestCase):
    def test_a_sharer_kept_while_the_plan_is_unfinished_leaves_the_copy_to_the_plan(self):
        # C, a re-transcribe of A's import made after B's plan, is kept: its removal of the
        # copy answers SHARED, and B's retried move takes the copy to the Mac Trash.
        for b_kept in (False, True):
            with self.subTest(b="kept" if b_kept else "failed to transcribe"):
                self.keep_while_the_plan_is_unfinished(FailedMove(self, b_kept))

    def keep_while_the_plan_is_unfinished(self, case):
        c = case.re_transcribe()
        answers = []

        def remove_source(*args):
            answers.append(real(*args))
            return answers[-1]
        real = guards.remove_source
        with mock.patch.object(guards, "remove_source", remove_source):
            self.assertEqual(convert.keep_one(case.home.reconcile_ctx()), 1)
        self.assertEqual(case.home.row(c)["kept_audio_state"], "kept")
        self.assertEqual(answers, [guards.SHARED])
        case.assert_never_removed_outside_the_trash()
        self.assertTrue(case.copy.exists())
        case.bin.failing = False
        self.assertEqual(empty_deleted(case.home, case.bin)["trashed"], 1)
        convert.startup_cleanup(case.home.reconcile_ctx(first_tick=True))   # a worker start: nothing left
        self.assertIn("abc-1.wav", case.bin.names())
        self.assertEqual((case.bin.folder / "abc-1.wav").read_bytes(), case.original)
        self.assertEqual(os.listdir(case.home.paths.staging_dir), [])
        self.assertTrue(states.has_kept_file(case.home.paths, c))


class OtherRefusalsTests(unittest.TestCase):
    """``SHARED`` never comes before another refusal: with B's plan still listing the file,
    each of these answers as before, and the file stays."""

    def setUp(self):
        self.case = FailedMove(self)

    def answer(self, source) -> str:
        case = self.case
        outcome = guards.remove_source(case.home.conn, case.home.paths, case.a, source)
        self.assertTrue(os.path.lexists(source))
        case.assert_never_removed_outside_the_trash()
        return outcome

    def test_a_pending_command_on_a_sharers_recording(self):
        d = self.case.re_transcribe(state="kept")
        self.case.home.command("set_title", {"session_id": self.case.home.row(d)["session_id"], "title": "synthetic"})
        self.assertEqual(self.answer(self.case.copy), guards.REFUSED)

    def test_an_imports_original(self):
        import_row(self.case.home, self.case.home.session(), "processed", original=self.case.copy)
        self.assertEqual(self.answer(self.case.copy), guards.REFUSED)

    def test_a_second_link_to_the_file(self):
        os.link(self.case.copy, self.case.home.paths.staging_dir / "abc-2.wav")
        self.assertEqual(self.answer(self.case.copy), guards.REFUSED)

    def test_a_link_or_a_path_outside_the_folders_source_removal_reaches(self):
        case = self.case
        link = case.copy.with_name("abc-1-link.wav")
        link.symlink_to(case.copy)
        outside = case.home.root / "elsewhere" / "abc-1.wav"
        outside.parent.mkdir()
        outside.write_bytes(case.original)
        for path, expected in ((link, guards.REFUSED), (outside, guards.OUTSIDE)):
            with self.subTest(str(path)):   # B names it too, and its plan lists it not yet moved
                case.home.segment(case.b_session, path=path, source="file", status="failed")
                record = review.metadata(case.home.conn, case.b_session)
                record["trash_plan"]["files"].append({**record["trash_plan"]["files"][0], "path": str(path)})
                case.home.review(case.b_session, record)
                self.assertEqual(self.answer(path), expected)


if __name__ == "__main__":
    unittest.main()
