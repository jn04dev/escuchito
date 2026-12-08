"""The library's read model and the speaker store take the kept-audio states and the
playable rule from ``audio_store.states`` (lane L31, L09 deferred row 29).

Every recording here is synthetic, in a temporary store (``tests._library_store``).
"""
import re
import unittest
from pathlib import Path

import escuchito_core
from escuchito_core.library import query
from tests._library_store import StoreCase

CORE = Path(escuchito_core.__file__).parent
# A kept-audio state written out where a state is compared or listed: after ``==``, ``!=``
# or SQL ``=``, or inside a set. ``failed`` is left out: these modules also compare a
# segment's and a recording's own statuses, which share that word.
STATE_LITERAL = re.compile(r"(?:==|!=|=)\s*['\"](?:kept|expired|legacy)['\"]|\{[^}]*['\"](?:kept|legacy)['\"][^}]*\}")


class SharedStateNamesTests(unittest.TestCase):
    def test_neither_module_writes_a_kept_audio_state_out(self):
        found = []
        for name in ("library/query.py", "speakers/store.py"):
            text = (CORE / name).read_text(encoding="utf-8")
            found += [f"{name}: {m}" for m in STATE_LITERAL.findall(text)]
            if "audio_store import states" not in text:
                found.append(f"{name}: does not import audio_store.states")
        self.assertEqual(found, [])


class PlayableFileTests(StoreCase):
    def test_the_read_model_offers_only_a_kept_file_that_is_a_regular_file(self):
        kept = self.paths.home / "kept"
        kept.mkdir(exist_ok=True)
        ident = self.session()
        good, gone, linked = (kept / name for name in ("1.m4a", "2.m4a", "3.m4a"))
        good.write_bytes(b"synthetic")
        linked.symlink_to(good)
        for n, path in enumerate((good, gone, linked)):
            self.segment(ident, [(0.0, 1.0, f"line {n}")], duration_s=30.0, kept_state="kept", kept_path=str(path))
        audio = query.recording_view(self.conn, ident)["audio"]
        self.assertEqual([f["path"] for f in audio["files"]], [str(good)])
        self.assertTrue(audio["player"])



class NotKeptReasonTests(StoreCase):
    """Row 28: a recording one of whose transcribed parts could not be kept says so
    (``speakers_reason`` ``not_kept``, AUD-2), though another part was kept."""

    def recording(self, *states, speakers_status="failed"):
        ident = self.session(speakers_status=speakers_status)
        kept = self.paths.home / "kept"
        kept.mkdir(exist_ok=True)
        for n, state in enumerate(states):
            path = kept / f"{ident}-{n}.m4a"
            if state == "kept":
                path.write_bytes(b"synthetic")
            self.segment(ident, [(0.0, 1.0, f"line {n}")], duration_s=30.0, kept_state=state,
                         kept_path=str(path) if state == "kept" else None)
        return query.recording_view(self.conn, ident)

    def test_one_part_that_could_not_be_kept_beside_one_kept(self):
        view = self.recording("kept", "failed")
        self.assertEqual((view["audio"]["state"], view["speakers_reason"]), ("kept", "not_kept"))

    def test_a_recording_of_one_part_that_could_not_be_kept(self):
        self.assertEqual(self.recording("failed")["speakers_reason"], "not_kept")

    def test_no_reason_once_the_speakers_are_ready_and_expired_once_it_expired(self):
        self.assertIsNone(self.recording("kept", "failed", speakers_status="ready")["speakers_reason"])
        self.assertEqual(self.recording("expired", speakers_status="pending")["speakers_reason"], "expired")


if __name__ == "__main__":
    unittest.main()
