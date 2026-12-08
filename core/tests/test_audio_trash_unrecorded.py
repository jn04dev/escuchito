"""A recording in the Trash never loses the last copy of its audio outside the Mac Trash
(lane L31, fix round 3, ADV-F1; AUD-6).

The gate's case: recordings A and B share an import's copy in ``staging/`` (the original
is gone). B was transcribed and its conversion failed for good; it is past retention. A,
newer, was transcribed and is to keep. A's keep step stops (a crash, or the Trash and
expiry run between two of its steps), and A is deleted. Whatever the order of the Trash,
expiry and the next worker start, and wherever a crash cuts the keep step or the Trash's
move, at least one copy of the audio is left after every pass: the shared copy, A's
converted copy, or either one in the Mac Trash. A's converted copy, once renamed into
place, goes to the Mac Trash with A's plan, or stays where it is; it is never unlinked.

Every file here is made by the test in a scratch home (``tests._audio_home``).
"""
import itertools
import unittest
from datetime import timedelta

from tests._audio_home import NOW, AudioHome, speech_wav
from tests._audio_rows import DUE, Crash, at_point, crash, import_row
from tests.test_audio_trash_unfinished import TrashBin
from escuchito_core import audio_store, review, trash
from escuchito_core.audio_store import convert, expire, states
from escuchito_core.settings import Settings

LATER = DUE + timedelta(days=400)
PASSES = ("trash", "expiry", "start")


class Case:
    """The gate's case in a scratch home, with the passes run on it and a count of the
    copies of the audio left after each."""

    def __init__(self, test):
        self.test = test
        self.home = home = AudioHome(test)
        self.shared = home.place(speech_wav(60), "staging", "abc-1.wav")
        self.sound = self.shared.read_bytes()
        b_session = home.session(kind="ingest")
        import_row(home, b_session, "processed")
        self.b = home.segment(b_session, path=self.shared, source="file", duration_s=60.0, state="failed")
        self.a_session = home.session(kind="ingest", created=NOW + timedelta(days=20))
        import_row(home, self.a_session, "processed")
        self.a = home.segment(self.a_session, path=self.shared, source="file", duration_s=60.0)
        transcript = home.paths.library_dir / "a.md"
        transcript.parent.mkdir(exist_ok=True)
        transcript.write_text("synthetic transcript\n")
        home.conn.execute("UPDATE sessions SET transcript_path = ? WHERE id = ?", (str(transcript), self.a_session))
        self.final = states.kept_file(home.paths, self.a)
        self.converted = None   # A's converted copy's bytes, once renamed into place
        self.bin = TrashBin(home)
        self.log = []

    # -- what happens -------------------------------------------------------------------
    def keep_stops_at(self, point):
        """A's keep step crashes at ``point`` of AUD-2's order."""
        with crash(point), self.test.assertRaises(Crash):
            convert.keep_one(self.home.reconcile_ctx())
        self.note_converted()

    def note_converted(self):
        if self.final.exists() and self.converted is None:
            self.converted = self.final.read_bytes()

    def delete_a(self):
        self.home.review(self.a_session, {"deleted": True, "deleted_at": NOW.isoformat()})

    def run(self, name, *, mover=None, at=DUE):
        if name == "trash":
            trash.empty_deleted(self.home.conn, self.home.paths, now=at, mover=mover or self.bin)
        elif name == "expiry":
            expire.expire(self.home.conn, self.home.paths, Settings(), at)
        else:   # the next worker start: the keep step's first tick
            audio_store.reconcile_step(self.home.reconcile_ctx(first_tick=True))
        self.check(name)

    def settle(self):
        """Two more rounds of every pass, the mover working, far past every retention."""
        for _ in range(2):
            for name in PASSES:
                self.run(name, at=LATER)

    # -- what is left -------------------------------------------------------------------
    def copies(self) -> list:
        found = []
        if self.shared.exists() and self.shared.read_bytes() == self.sound:
            found.append("staging/abc-1.wav")
        if self.converted is not None and self.final.exists() and self.final.read_bytes() == self.converted:
            found.append(f"kept/{self.final.name}")
        for path in sorted(self.bin.folder.iterdir()):
            if (path.name, path.read_bytes()) in (("abc-1.wav", self.sound), (self.final.name, self.converted)):
                found.append(f"mac-trash/{path.name}")
        return found

    def check(self, after):
        left = self.copies()
        self.log.append((after, left))
        self.test.assertTrue(left, f"no copy of the audio is left after {after}: {self.log}")


class GateReproductionTests(unittest.TestCase):
    def test_a_crash_after_the_rename_then_the_trash_expiry_and_a_worker_start(self):
        # The gate's first probe: A's converted copy was renamed into place and not
        # recorded; A goes to the Trash, B's expiry runs, then a worker starts.
        case = Case(self)
        case.keep_stops_at("renamed")
        case.delete_a()
        for name in PASSES:
            case.run(name)
        case.settle()
        self.assertIn(f"mac-trash/{case.final.name}", case.copies())

    def test_the_trash_and_expiry_between_the_rename_and_the_record(self):
        # The gate's second probe, with no crash: the keep step's record is refused, as A
        # is in the Trash by then, and the converted copy the plan moved is not unlinked.
        case = Case(self)

        def meanwhile():
            case.note_converted()
            case.delete_a()
            case.run("trash")
            case.run("expiry")
        with at_point("renamed", meanwhile):
            self.assertEqual(convert.keep_one(case.home.reconcile_ctx()), 0)
        case.check("the refused record")
        case.run("start")
        case.settle()
        self.assertIn(f"mac-trash/{case.final.name}", case.copies())


class PlanWithoutTheFileTests(unittest.TestCase):
    """A's plan does not list the converted copy: committed before this fix, made before
    the copy was renamed into place, or not readable. The copy stays where it is."""

    def old_plan(self, case) -> dict:
        """The plan ``trash._plan`` wrote before this fix: A's transcript only."""
        transcript = case.home.paths.library_dir / "a.md"
        return {"files": [{"path": str(transcript), "kind": "transcript",
                           "identity": trash._identity(transcript), "done": False}], "preserved_external": 0}

    def test_a_plan_committed_before_this_fix_leaves_the_copy(self):
        for plan, works in (("old", True), ("old", False), ("not a plan", True), ({"files": 3}, True)):
            with self.subTest(plan=plan, mover_works=works):
                case = Case(self)
                case.keep_stops_at("renamed")
                case.home.review(case.a_session, {"deleted": True, "deleted_at": NOW.isoformat(),
                                                  "trash_plan": self.old_plan(case) if plan == "old" else plan})
                case.bin.failing = not works
                for name in PASSES:
                    case.run(name)
                case.bin.failing = False
                case.settle()
                self.assertIn(f"kept/{case.final.name}", case.copies())

    def test_the_trash_and_expiry_before_the_rename_leave_the_copy(self):
        # A is planned for the Trash while its audio converts: the plan was made with no
        # converted copy, and the record that follows the rename is refused.
        case = Case(self)

        def meanwhile():
            case.delete_a()
            case.run("trash")
            case.run("expiry")
        with at_point("written", meanwhile):
            self.assertEqual(convert.keep_one(case.home.reconcile_ctx()), 0)
        case.note_converted()
        case.check("the refused record")
        case.run("start")
        case.settle()
        self.assertIn(f"kept/{case.final.name}", case.copies())


class CrashAtEachStepTests(unittest.TestCase):
    """A crash at each step of A's keep step (``convert.FAULT_POINTS``) and of the Trash's
    move (before and after each file it moves); the passes in each order."""

    def crashing(self, case, number, after):
        calls = []

        def mover(path):
            calls.append(path)
            if len(calls) == number and not after:
                raise Crash("before the move")
            moved = case.bin(path)
            if len(calls) == number:
                raise Crash("after the move")
            return moved
        return mover

    def scenario(self, point, order, move_crash=None):
        case = Case(self)
        case.keep_stops_at(point)
        case.delete_a()
        for name in order:
            if name == "trash" and move_crash is not None:
                with self.assertRaises(Crash):
                    case.run(name, mover=self.crashing(case, *move_crash))
                case.check("a crash in the move")
                move_crash = None
            case.run(name)
        case.settle()
        return case

    def test_every_end_state_keeps_a_copy(self):
        for point in convert.FAULT_POINTS:
            for order in itertools.permutations(PASSES):
                with self.subTest(keep=point, order=order):
                    case = self.scenario(point, order)
                    self.assertEqual(review.metadata(case.home.conn, case.a_session).get("trashed_at"), DUE.isoformat())
            items = 1 if point == "written" else 2   # A's transcript, and its converted copy
            for number, after in itertools.product(range(1, items + 1), (False, True)):
                with self.subTest(keep=point, move_crash=(number, "after" if after else "before")):
                    self.scenario(point, PASSES, (number, after))

    def test_the_converted_copy_goes_to_the_mac_trash_with_its_recording(self):
        for point in ("renamed", "recorded"):
            with self.subTest(keep=point):
                case = self.scenario(point, PASSES)
                self.assertIn(f"mac-trash/{case.final.name}", case.copies())

    def test_with_no_converted_copy_the_shared_copy_stays(self):
        # A's plan left the shared copy to B, which still needed it; B's expiry then
        # leaves it, as A, in the Trash, never had it moved to the Mac Trash.
        case = self.scenario("written", PASSES)
        self.assertEqual(case.copies(), ["staging/abc-1.wav"])
        self.assertEqual(case.home.row(case.b)["kept_audio_state"], "expired")


if __name__ == "__main__":
    unittest.main()
