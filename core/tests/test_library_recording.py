"""``library.query.recording_view``: one recording for the reader (LIB-4, LIB-7, SPK-4, SPK-13, SAT-33)."""
import json
import unittest
from datetime import date

from escuchito_core.library import query
from escuchito_core.pipeline import publish
from escuchito_core.pipeline.transcript_render import _fmt_elapsed, rebase, render_body

from tests._library_store import StoreCase

T0 = "2026-11-17T10:00:00-07:00"


def shown(row):
    """A row as the published file writes it (a speech line with its times)."""
    if row["type"] == "line":
        return f"[{_fmt_elapsed(row['start_s'])} - {_fmt_elapsed(row['end_s'])}] {row['text']}"
    return row["text"]


class EveryRowTests(StoreCase):
    def test_each_of_the_seven_non_speech_rows_reaches_the_reader_as_published(self):
        # SAT-33: a fixture holding [PAUSED], [SOURCE ...], [MARKED ...], [QUARANTINED ...],
        # [DISCARDED: ...], [TRANSCRIPTION FAILED ...] and [<incomplete_reason>].
        ident = self.session(T0)
        first = self.segment(ident, [(0.0, 2.0, "opening words"), (3.0, 5.0, "more words")],
                             started_at=T0, ended_at="2026-11-17T10:00:10-07:00", duration_s=10.0)
        self.marker(ident, first, 4.0, "2026-11-17T10:00:04-07:00")
        self.segment(ident, status="gated", withheld="junk gate", duration_s=8.0)
        self.segment(ident, status="discarded", withheld="micro", duration_s=0.4)
        self.segment(ident, [(1.0, 2.0, "after a pause")], source="omi", duration_s=5.0,
                     started_at="2026-11-17T10:05:00-07:00", ended_at="2026-11-17T10:05:05-07:00",
                     incomplete="truncated pull recovered by operator: 12s short")
        self.segment(ident, status="failed", source="omi", duration_s=6.0,
                     started_at="2026-11-17T10:05:05-07:00", ended_at="2026-11-17T10:05:11-07:00")
        view = query.recording_view(self.conn, ident)
        kinds = [row["type"] for row in view["rows"]]
        for kind in ("paused", "source", "marked", "quarantined", "discarded", "failed", "incomplete"):
            self.assertIn(kind, kinds)
        segs = publish._load_segments(self.conn, ident)
        rebase(segs)
        published = render_body(segs, publish._load_withheld(self.conn, ident)).split("\n")
        self.assertEqual([shown(row) for row in view["rows"]], published)
        marked = next(row for row in view["rows"] if row["type"] == "marked")
        self.assertEqual((marked["at_s"], marked["text"]), (4.0, "[MARKED 10:00:04]"))

    def test_a_missing_recording_and_one_in_the_trash(self):
        with self.assertRaises(LookupError):
            query.recording_view(self.conn, 999)
        trashed = self.session(T0, review={"deleted": True, "trashed_at": "2026-11-17T00:00:00+00:00"})
        with self.assertRaisesRegex(LookupError, "Trash"):
            query.recording_view(self.conn, trashed)


class SpeakerTests(StoreCase):
    def setUp(self):
        super().setUp()
        self.ident = self.session(T0, speakers_status="ready")
        self.segment(self.ident, [(0.0, 3.5, "Hello, there. How are you?"), (4.0, 6.0, "Fine.")], duration_s=10.0,
                     words=[[0.0, 0.5, "Hello,"], [0.6, 1.4, "there."], [2.1, 2.4, "How"], [2.5, 2.7, "are"],
                            [2.8, 3.5, "you?"], [4.0, 6.0, "Fine."]])
        self.alpha = self.person("Alpha")
        self.one = self.speaker(self.ident, 1, person_id=self.alpha, talk_s=3.0, clip="/clips/1.m4a")
        self.two = self.speaker(self.ident, 2, talk_s=4.0)
        self.three = self.speaker(self.ident, 3, talk_s=1.0, merged_into=self.two)
        self.turn(self.ident, self.one, 0.0, 2.0)
        self.turn(self.ident, self.three, 2.0, 3.0)    # merged into speaker 2
        self.turn(self.ident, self.two, 3.0, 7.0)

    def test_a_line_is_split_where_the_speaker_changes(self):
        view = query.recording_view(self.conn, self.ident)
        first, second = [row for row in view["rows"] if row["type"] == "line"]
        self.assertEqual([(p["text"], p["speaker"]["label"], p["speaker"]["name"]) for p in first["pieces"]],
                         [("Hello, there.", 1, "Alpha"), ("How are you?", 2, None)])
        self.assertEqual(first["speaker"]["id"], self.one)       # the speaker who holds most of the line
        self.assertEqual([(p["text"], p["speaker"]["label"]) for p in second["pieces"]], [("Fine.", 2)])
        self.assertEqual((first["segment_id"], first["start_s"]), (first["pieces"][0]["segment_id"], 0.0))

    def test_the_speakers_and_their_clips(self):
        view = query.recording_view(self.conn, self.ident)
        self.assertEqual([(s["label"], s["name"], s["clip"]) for s in view["speakers"]],
                         [(1, "Alpha", "/clips/1.m4a"), (2, None, None)])
        self.assertEqual(view["speakers_status"], "ready")


class TitleAndTimeTests(StoreCase):
    def title(self, **kwargs):
        ident = self.session(T0, **kwargs)
        view = query.recording_view(self.conn, ident)
        return view["title"], view["title_source"]

    def test_the_users_title_else_the_models_else_the_file_name(self):
        path = "/out/2026-11-17 1000 - First words here.md"
        self.assertEqual(self.title(title="Board meeting", title_source="rename", review={"title": "Model"},
                                    transcript_path=path), ("Board meeting", "user"))
        self.assertEqual(self.title(title="First words here", title_source="heuristic", review={"title": "Model"},
                                    transcript_path=path), ("Model", "model"))
        self.assertEqual(self.title(title="First words here", title_source="heuristic", review={"title": " "},
                                    transcript_path=path), ("First words here", "file"))
        self.assertEqual(self.title(title="First words", title_source="heuristic"), ("First words", "file"))
        self.assertEqual(self.title(), (None, None))

    def test_recorded_and_imported_dates_and_where_the_time_came_from(self):
        live = query.recording_view(self.conn, self.session(T0, kind="live", created_at=T0))
        pendant = query.recording_view(self.conn, self.session("2026-11-16T22:30:00-07:00", kind="offline",
                                                               created_at="2026-11-17T09:00:00-07:00"))
        imported = query.recording_view(self.conn, self.session("2026-11-17T08:00:00-07:00", kind="ingest",
                                                                created_at="2026-11-17T08:00:00-07:00"))
        self.assertEqual((live["recorded_at"], live["imported_at"], live["recorded_time_source"]), (T0, None, "mac"))
        self.assertEqual((pendant["recorded_at"], pendant["imported_at"], pendant["recorded_time_source"]),
                         ("2026-11-16T22:30:00-07:00", "2026-11-17T09:00:00-07:00", "device"))
        self.assertEqual((imported["recorded_at"], imported["imported_at"], imported["recorded_time_source"]),
                         (None, "2026-11-17T08:00:00-07:00", "unknown"))
        self.assertEqual((pendant["day"], pendant["part"], pendant["clock"]), ("2026-11-16", "night", "22:30"))

    def test_day_parts_place_the_recording(self):
        ident = self.session("2026-11-18T05:00:00-07:00")
        self.assertEqual(query.recording_view(self.conn, ident)["day"], "2026-11-18")
        view = query.recording_view(self.conn, ident, day_parts=("06:00", "12:00", "17:00", "22:00"))
        self.assertEqual((view["day"], view["part"]), (date(2026, 11, 17).isoformat(), "night"))

    def test_the_summary_and_its_state(self):
        ident = self.session(T0, review={"summary": "A short summary.", "analysis_status": "filtered",
                                         "analysis_error": "", "topics": ["budget"], "deleted": True})
        view = query.recording_view(self.conn, ident)
        self.assertEqual(view["summary"], {"text": "A short summary.", "status": "filtered", "error": "",
                                           "reason": None})
        self.assertTrue(view["deleted"])


class AudioTests(StoreCase):
    def view(self, *states, speakers_status=None):
        ident = self.session(T0, speakers_status=speakers_status)
        for n, state in enumerate(states):
            self.segment(ident, [(0.0, 1.0, f"line {n}")], duration_s=30.0, kept_state=state,
                         kept_path=self.kept_file(n) if state == "kept" else None)
        return query.recording_view(self.conn, ident)

    def kept_file(self, n) -> str:
        """A kept file on disk: the read model offers only a regular file (L09 row 29)."""
        path = self.paths.home / "kept" / f"{n}.m4a"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"synthetic")
        return str(path)

    def test_kept_audio_has_a_player_and_its_files_on_the_session_clock(self):
        view = self.view("kept", "kept")
        self.assertEqual(view["audio"]["state"], "kept")
        self.assertTrue(view["audio"]["player"])
        self.assertEqual([(f["path"], f["start_s"], f["duration_s"]) for f in view["audio"]["files"]],
                         [(self.kept_file(0), 0.0, 30.0), (self.kept_file(1), 30.0, 30.0)])
        self.assertIsNone(view["speakers_reason"])

    def test_a_recording_that_never_had_kept_audio_says_so(self):
        # SPK-13: no player and no speakers, said plainly (AUD-10's legacy recordings).
        view = self.view("legacy", speakers_status="no_audio")
        self.assertEqual((view["audio"]["state"], view["audio"]["player"]), ("never", False))
        self.assertEqual(view["speakers_reason"], "no_audio")

    def test_expired_audio_has_no_player_and_keeps_its_labels(self):
        view = self.view("expired", speakers_status="pending")
        self.assertEqual((view["audio"]["state"], view["audio"]["player"]), ("expired", False))
        self.assertEqual(view["speakers_reason"], "expired")
        ready = self.view("expired", speakers_status="ready")
        self.assertIsNone(ready["speakers_reason"])

    def test_a_failed_part_of_a_recording_from_before_1_0_0_does_not_make_it_pending(self):
        # Only transcribed segments are kept (LIB-9); a failed one keeps no state of its own.
        ident = self.session(T0, speakers_status="no_audio")
        self.segment(ident, [(0.0, 1.0, "old line")], duration_s=30.0, kept_state="legacy")
        self.segment(ident, status="failed", duration_s=30.0)
        self.assertEqual(query.recording_view(self.conn, ident)["audio"]["state"], "never")

    def test_audio_not_kept_yet_and_audio_that_failed_to_keep(self):
        self.assertEqual(self.view(None)["audio"]["state"], "pending")
        self.assertEqual(self.view("failed")["audio"]["state"], "failed")
        self.assertEqual(self.view("kept", None)["audio"]["state"], "kept")


if __name__ == "__main__":
    unittest.main()
