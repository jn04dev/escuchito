"""Rules of the two export formats that no other test pins (UI-8, SAT-18; lane L31, L13
deferred rows 8 and 18). Each test fails when the rule it names is removed from
``export_service``.

Every recording here is synthetic: made-up words, speakers by number, people by role.
"""
import os
from pathlib import Path
from unittest import mock

from escuchito_core import export_service

from tests._export_case import STARTED, ExportCase
from tests.test_export_markdown import NamesOnCase


def _spoken_by(case, holders):
    """A recording of one line per entry of ``holders``, 5 s apart, each line held by the
    speaker the entry names (``None``: no speaker holds it). Returns its id."""
    ident = case.session(STARTED, title="Weekly sync", title_source="user_start")
    words = ("alpha", "bravo", "charlie", "delta", "echo")
    case.segment(ident, [(5.0 * n, 5.0 * n + 4.0, words[n]) for n in range(len(holders))], duration_s=30.0)
    speakers = {}
    for n, holder in enumerate(holders):
        if holder is not None:
            if holder not in speakers:
                speakers[holder] = case.speaker(ident, len(speakers) + 1, person_id=case.person(holder))
            case.turn(ident, speakers[holder], 5.0 * n, 5.0 * n + 4.5)
    return ident


class MarkdownNamesTests(NamesOnCase):
    def test_names_off_on_a_recording_with_speakers_is_the_published_file(self):
        # Row 8: with names off no name line is added, though the recording has speakers.
        ident = self.two_speakers()
        published = self.publish(ident)
        [exported] = self.export([ident], format="markdown", names=False)
        self.assertEqual(exported.read_bytes(), published.read_bytes())

    def test_a_file_with_one_speech_line_more_than_the_recording_is_written_unchanged(self):
        # Row 18 (a): the line-count check. The extra line comes last, so every line the
        # recording has still matches; without the check the names would be placed anyway.
        ident = self.two_speakers()
        published = self.publish(ident)
        published.write_bytes(published.read_bytes() + b"[0:00:40 - 0:00:44] mike november\n")
        done = self.write({"ids": [ident], "format": "markdown", "names": True})
        [entry] = done["result"]["files"]
        self.assertEqual(entry["names_left_out"], "file_differs")
        self.assertEqual(Path(entry["path"]).read_bytes(), published.read_bytes())

    def test_a_file_that_is_not_utf_8_is_written_unchanged(self):
        # Row 18 (g): a published file that cannot be read as UTF-8 gets no name line.
        ident = self.two_speakers()
        published = self.publish(ident)
        published.write_bytes(published.read_bytes() + b"\xff\xfe stray bytes\n")
        done = self.write({"ids": [ident], "format": "markdown", "names": True})
        [entry] = done["result"]["files"]
        self.assertEqual(entry["names_left_out"], "file_differs")
        self.assertEqual(Path(entry["path"]).read_bytes(), published.read_bytes())

    def test_two_lines_in_a_row_no_speaker_holds_are_one_run(self):
        # Row 18 (b), Markdown: one "Unknown speaker" line before both.
        ident = _spoken_by(self, ("Person A", None, None, "Person A"))
        self.publish(ident)
        [exported] = self.export([ident], format="markdown", names=True)
        self.assertTrue(exported.read_text(encoding="utf-8").endswith(
            "\n\n**Person A**\n[0:00:00 - 0:00:04] alpha\n\n**Unknown speaker**\n[0:00:05 - 0:00:09] bravo\n"
            "[0:00:10 - 0:00:14] charlie\n\n**Person A**\n[0:00:15 - 0:00:19] delta\n"))

    def test_the_unknown_speaker_is_written_in_spanish(self):
        # Row 18 (g): the word for lines no speaker holds follows the app's language.
        self.settings = self.settings.__class__(language="es")
        ident = _spoken_by(self, ("Person A", None))
        self.publish(ident)
        [exported] = self.export([ident], format="markdown", names=True)
        self.assertIn("\n\n**Hablante desconocido**\n[0:00:05 - 0:00:09] bravo\n",
                      exported.read_text(encoding="utf-8"))


class PlainTextTests(ExportCase):
    def text(self, ident, **options):
        [path] = self.export([ident], format="text", **options)
        return path.read_text(encoding="utf-8")

    def test_two_pieces_in_a_row_no_speaker_holds_are_one_turn(self):
        # Row 18 (b), plain text.
        ident = _spoken_by(self, ("Person A", None, None, "Person A"))
        self.publish(ident)
        self.assertTrue(self.text(ident).endswith(
            "\n\nPerson A [0:00]\nalpha\n\nUnknown speaker [0:05]\nbravo charlie\n\nPerson A [0:15]\ndelta\n"),
            self.text(ident))

    def test_every_gap_ends_a_turn_not_only_a_pause(self):
        # Row 18 (c): a part withheld, a source switch and a failed part each end a turn,
        # with no pause between the parts.
        gaps = {"withheld": dict(status="gated", withheld="ambient"),
                "source switch": None,
                "failed part": dict(status="failed")}
        for gap, between in gaps.items():
            with self.subTest(gap=gap):
                ident = self.session(STARTED, title="Weekly sync", title_source="user_start")
                self.segment(ident, [(0.0, 4.0, "alpha")], started_at=STARTED,
                             ended_at="2026-11-17T14:05:10-07:00", duration_s=10.0)
                if between is not None:
                    self.segment(ident, seq=1, started_at="2026-11-17T14:05:10-07:00",
                                 ended_at="2026-11-17T14:05:20-07:00", duration_s=10.0, **between)
                self.segment(ident, [(0.0, 4.0, "bravo")], seq=2, source="omi" if between is None else "mic",
                             started_at="2026-11-17T14:05:20-07:00", ended_at="2026-11-17T14:05:30-07:00",
                             duration_s=10.0)
                self.turn(ident, self.speaker(ident, 1), 0.0, 60.0)
                self.publish(ident)
                text = self.text(ident)
                self.assertEqual(text.count("Speaker 1 ["), 2, text)

    def test_from_exactly_one_hour_the_clock_shows_hours(self):
        # Row 18 (f): ``_clock`` at 3600 s.
        ident = self.session(STARTED, title="Long", title_source="user_start")
        self.segment(ident, [(5.0, 9.0, "alpha"), (3600.0, 3604.0, "bravo")], duration_s=4000.0)
        self.publish(ident)
        self.assertTrue(self.text(ident).endswith("\n\n[1:00:00]\nbravo\n"), self.text(ident))

    def test_a_piece_with_no_words_makes_no_turn(self):
        # Row 18 (g): the line is cut where the speaker changes, and the second speaker's
        # piece has only a blank word, so it is no turn.
        ident = self.session(STARTED, title="Weekly sync", title_source="user_start")
        self.segment(ident, [(0.0, 5.0, "alpha")], duration_s=30.0, words=[[0.0, 1.0, "alpha"], [3.0, 4.0, " "]])
        self.turn(ident, self.speaker(ident, 1), 0.0, 2.0)
        self.turn(ident, self.speaker(ident, 2), 2.0, 5.0)
        self.publish(ident)
        self.assertTrue(self.text(ident).endswith(
            "Exported from Escuchito.\n\nSpeaker 1 [0:00]\nalpha\n"), self.text(ident))


class JobRuleTests(ExportCase):
    def test_a_cancel_before_the_first_recording_writes_nothing(self):
        # Row 18 (d).
        ids = [self.recording(f"Part {n}") for n in range(2)]
        self.after_push = lambda payload: (payload.get("progress", {}).get("done") == 0
                                           and self.runner.cancel(payload["job_id"]))
        self.table["export.write"]({"ids": ids, "format": "text"})
        self.assertEqual([p.get("progress", {}).get("done") for _n, p in self.pushes], [0, None])
        self.assertEqual(self.pushes[-1][1]["state"], "cancelled")
        self.assertEqual(self.folder(), [])

    def test_progress_counts_a_recording_that_failed(self):
        # Row 18 (e).
        ident = self.recording()
        done = self.write({"ids": [9999, ident], "format": "text"})
        self.assertEqual([p.get("progress", {}).get("done") for _n, p in self.pushes], [0, 1, 2, None])
        self.assertEqual([entry["id"] for entry in done["result"]["failed"]], [9999])


class InstallRuleTests(ExportCase):
    NAME = "2026-11-17 1405 - Weekly sync - u0001"

    def test_a_file_that_appears_after_the_name_check_is_never_overwritten(self):
        # Row 7: the user's file appears between the name check and the install; the
        # no-clobber install refuses it and the next number is taken.
        ident = self.recording(title="Weekly sync", title_source="user_start")
        users = self.paths.transcripts_dir / f"{self.NAME}.md"
        real_lexists = os.path.lexists

        def lexists(path):
            if Path(path) == users and not users.exists():
                users.write_bytes(b"the user's own note\n")
                return False
            return real_lexists(path)

        with mock.patch.object(export_service.os.path, "lexists", lexists):
            [path] = self.export([ident], format="markdown", names=False)
        self.assertEqual(path.name, f"{self.NAME} (2).md")
        self.assertEqual(users.read_bytes(), b"the user's own note\n")

    def test_the_file_is_staged_in_the_homes_staging_folder(self):
        # Row 9: staged under ``staging_dir``, never in a system temporary folder.
        ident = self.recording(title="Weekly sync", title_source="user_start")
        staged = []
        real_publish = export_service.atomic_publish

        def publish(src, dst, **kwargs):
            staged.append(Path(src))
            return real_publish(src, dst, **kwargs)

        with mock.patch.object(export_service, "atomic_publish", publish):
            self.export([ident], format="text")
        self.assertEqual([p.parent for p in staged], [self.paths.staging_dir])

    def test_an_install_that_fails_leaves_both_folders_empty(self):
        # Row 9: the ``finally`` clean-up removes the staged file when the install raises.
        ident = self.recording(title="Weekly sync", title_source="user_start")

        def publish(src, dst, **kwargs):
            raise OSError(28, "No space left on device")

        with mock.patch.object(export_service, "atomic_publish", publish), \
                self.assertLogs("escuchito_core.export_service", "WARNING"):
            done = self.write({"ids": [ident], "format": "markdown"})
        self.assertEqual([entry["id"] for entry in done["result"]["failed"]], [ident])
        self.assertEqual(sorted(p.name for p in self.paths.staging_dir.iterdir()), [])
        self.assertEqual(self.folder(), [])
