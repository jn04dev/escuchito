"""The Markdown export, the full record (UI-8, SAT-18): the published file from
``<home>/library``, with only name lines added when names are on."""
import re

from tests._export_case import STARTED, ExportCase

# The published body of ``two_speakers``, as the frozen publisher writes it.
PUBLISHED_BODY = """\
[0:00:00 - 0:00:04] alpha bravo
[0:00:05 - 0:00:09] charlie delta
[0:00:10 - 0:00:14] echo foxtrot
[MARKED 14:05:12]
[0:00:15 - 0:00:19] golf hotel
[0:00:20 - 0:00:24] india juliet
[QUARANTINED: ambient (audio no longer present, 20s)]
[0:00:30 - 0:00:35] kilo lima
"""
# SAT-18's golden format: a name line before each run of lines by one speaker.
NAMED_BODY = """\

**Person A**
[0:00:00 - 0:00:04] alpha bravo
[0:00:05 - 0:00:09] charlie delta

**Speaker 2**
[0:00:10 - 0:00:14] echo foxtrot
[MARKED 14:05:12]
[0:00:15 - 0:00:19] golf hotel

**Person A**
[0:00:20 - 0:00:24] india juliet
[QUARANTINED: ambient (audio no longer present, 20s)]

**Speaker 2**
[0:00:30 - 0:00:35] kilo lima
"""
MARKER = re.compile(r"^\[MARKED \d{2}:\d{2}:\d{2}\]$", re.M)   # REF - Escuchito Marker Contract


class NamesOnCase(ExportCase):
    def two_speakers(self):
        """Person A and Speaker 2 taking turns; "golf hotel" is shared, Speaker 2 holding most."""
        ident = self.session(STARTED, title="Weekly sync", title_source="user_start")
        first = self.segment(ident, [(0.0, 4.0, "alpha bravo"), (5.0, 9.5, "charlie delta"),
                                     (10.0, 14.5, "echo foxtrot"), (15.0, 19.5, "golf hotel"),
                                     (20.0, 24.5, "india juliet")],
                             started_at=STARTED, ended_at="2026-11-17T14:05:30-07:00", duration_s=30.0)
        self.marker(ident, first, 12.0, "2026-11-17T14:05:12-07:00")
        self.segment(ident, seq=1, status="gated", withheld="ambient", duration_s=20.0)
        self.segment(ident, [(0.0, 5.0, "kilo lima")], seq=2, started_at="2026-11-17T14:06:00-07:00",
                     ended_at="2026-11-17T14:06:30-07:00", duration_s=30.0)
        if not hasattr(self, "person_a"):
            self.person_a = self.person("Person A")
        a = self.speaker(ident, 1, person_id=self.person_a)
        b = self.speaker(ident, 2)
        for speaker, start, end in ((a, 0.0, 9.5), (b, 10.0, 14.5), (a, 15.0, 16.0), (b, 16.0, 19.5),
                                    (a, 20.0, 24.5), (b, 30.0, 35.0)):
            self.turn(ident, speaker, start, end)
        return ident


class NamesOnTests(NamesOnCase):
    def test_a_name_line_before_each_run_and_every_published_line_unchanged(self):
        ident = self.two_speakers()
        published = self.publish(ident).read_text(encoding="utf-8")
        header, body = published.split("[0:00:00 - 0:00:04]", 1)
        self.assertEqual("[0:00:00 - 0:00:04]" + body, PUBLISHED_BODY)
        [exported] = self.export([ident], format="markdown", names=True)
        self.assertEqual(exported.read_text(encoding="utf-8"), header.rstrip("\n") + "\n" + NAMED_BODY)

    def test_it_differs_only_by_the_name_lines_and_keeps_every_marker_line(self):
        ident = self.two_speakers()
        published = self.publish(ident).read_text(encoding="utf-8")
        [exported] = self.export([ident], format="markdown", names=True)
        text = exported.read_text(encoding="utf-8")
        self.assertEqual(re.sub(r"\n\n\*\*[^\n]*\*\*(?=\n)", "", text), published)
        self.assertEqual(MARKER.findall(text), ["[MARKED 14:05:12]"])
        self.assertEqual(MARKER.findall(text), MARKER.findall(published))


class FileDiffersTests(NamesOnCase):
    """Names are placed only when the file's speech lines are the recording's, one for one;
    otherwise the file is exported unchanged and the result says why it has no names."""

    def test_a_file_that_no_longer_matches_its_recording_is_exported_unchanged(self):
        def edited_file(ident, path):
            path.write_bytes(path.read_bytes().replace(b"golf hotel", b"golf hotel and more"))

        def store_moved_on(ident, _path):   # a part transcribed again, not yet published again
            self.conn.execute("UPDATE segments SET asr_segments = ? WHERE session_id = ? AND seq = 2",
                              ('[[0.0, 5.0, "kilo lima mike", "en"]]', ident))

        for change in (edited_file, store_moved_on):
            with self.subTest(change=change.__name__):
                ident = self.two_speakers()
                published = self.publish(ident)
                change(ident, published)
                done = self.write({"ids": [ident], "format": "markdown", "names": True})
                [entry] = done["result"]["files"]
                self.assertEqual(entry["names_left_out"], "file_differs")
                with open(entry["path"], "rb") as exported:
                    self.assertEqual(exported.read(), published.read_bytes())

    def test_names_on_without_speakers_is_the_published_file(self):
        ident = self.session(STARTED, title="Weekly sync", title_source="user_start")
        self.segment(ident, [(0.0, 4.0, "alpha bravo")], duration_s=60.0)
        published = self.publish(ident)
        done = self.write({"ids": [ident], "format": "markdown", "names": True})
        [entry] = done["result"]["files"]
        self.assertNotIn("names_left_out", entry)
        with open(entry["path"], "rb") as exported:
            self.assertEqual(exported.read(), published.read_bytes())


class NamesOffTests(ExportCase):
    def test_names_off_is_the_published_file_byte_for_byte(self):
        ident = self.session(STARTED, title="Weekly sync", title_source="user_start")
        self.segment(ident, [(0.0, 4.0, "alpha bravo charlie"), (5.0, 9.5, "delta echo")], duration_s=60.0)
        published = self.publish(ident)
        [exported] = self.export([ident], format="markdown", names=False)
        self.assertEqual(exported.read_bytes(), published.read_bytes())
        self.assertEqual(exported.parent, self.paths.transcripts_dir)


class EveryNoticeTests(NamesOnCase):
    def test_every_marker_and_notice_line_is_kept_with_names_on(self):
        ident = self.session(STARTED, title="Weekly sync", title_source="user_start")
        first = self.segment(ident, [(0.0, 4.0, "alpha")], started_at=STARTED,
                             ended_at="2026-11-17T14:05:30-07:00", duration_s=30.0)
        self.marker(ident, first, 2.0, "2026-11-17T14:05:02-07:00")
        self.segment(ident, seq=1, status="gated", withheld="ambient", duration_s=10.0)
        self.segment(ident, seq=2, status="discarded", withheld="too short", duration_s=0.4)
        self.segment(ident, seq=3, status="failed", started_at="2026-11-17T14:07:00-07:00",
                     ended_at="2026-11-17T14:07:20-07:00", duration_s=20.0)
        self.segment(ident, [(0.0, 4.0, "bravo")], seq=4, source="omi", started_at="2026-11-17T14:07:20-07:00",
                     ended_at="2026-11-17T14:07:50-07:00", duration_s=30.0, incomplete="truncated pull, 5s short")
        self.turn(ident, self.speaker(ident, 1, person_id=self.person("Person A")), 0.0, 4.0)
        self.turn(ident, self.speaker(ident, 2), 50.0, 54.0)
        published = self.publish(ident).read_text(encoding="utf-8")
        [exported] = self.export([ident], format="markdown", names=True)
        text = exported.read_text(encoding="utf-8")
        notices = ["[MARKED 14:05:02]", "[QUARANTINED: ambient (audio no longer present, 10s)]",
                   "[DISCARDED: too short (audio not retained, 0.4s)]", "[PAUSED]",
                   "[TRANSCRIPTION FAILED (audio retained)]", "[SOURCE omi]", "[truncated pull, 5s short]"]
        for line in notices:
            with self.subTest(line=line):
                self.assertIn(f"\n{line}\n", published)
                self.assertIn(f"\n{line}\n", text)
        self.assertEqual(re.findall(r"^\*\*.*\*\*$", text, re.M), ["**Person A**", "**Speaker 2**"])
        self.assertIn("\n[truncated pull, 5s short]\n\n**Speaker 2**\n[0:00:50 - 0:00:54] bravo\n", text)
        self.assertEqual(re.sub(r"\n\n\*\*[^\n]*\*\*(?=\n)", "", text), published)


class LanguageTests(NamesOnCase):
    def test_a_speaker_with_no_name_is_numbered_in_the_apps_language(self):
        self.settings = self.settings.__class__(language="es")
        ident = self.two_speakers()
        self.publish(ident)
        [exported] = self.export([ident], format="markdown", names=True)
        self.assertIn("\n\n**Hablante 2**\n[0:00:10 - 0:00:14] echo foxtrot\n", exported.read_text(encoding="utf-8"))


class NobodyHoldsTests(NamesOnCase):
    def test_a_line_no_speaker_holds_is_not_put_under_the_speaker_before_it(self):
        ident = self.session(STARTED, title="Weekly sync", title_source="user_start")
        self.segment(ident, [(0.0, 4.0, "alpha"), (5.0, 9.0, "bravo"), (10.0, 14.0, "charlie")], duration_s=30.0)
        a = self.speaker(ident, 1, person_id=self.person("Person A"))
        self.turn(ident, a, 0.0, 4.5)
        self.turn(ident, a, 9.5, 14.0)
        self.publish(ident)
        [exported] = self.export([ident], format="markdown", names=True)
        self.assertTrue(exported.read_text(encoding="utf-8").endswith(
            "\n\n**Person A**\n[0:00:00 - 0:00:04] alpha\n\n**Unknown speaker**\n[0:00:05 - 0:00:09] bravo\n"
            "\n**Person A**\n[0:00:10 - 0:00:14] charlie\n"))

    def test_the_first_lines_no_speaker_holds_are_under_unknown_speaker_too(self):
        ident = self.session(STARTED, title="Weekly sync", title_source="user_start")
        self.segment(ident, [(0.0, 4.0, "alpha"), (5.0, 9.0, "bravo")], duration_s=30.0)
        self.turn(ident, self.speaker(ident, 1), 5.0, 9.0)
        self.publish(ident)
        [exported] = self.export([ident], format="markdown", names=True)
        self.assertTrue(exported.read_text(encoding="utf-8").endswith(
            "\n\n**Unknown speaker**\n[0:00:00 - 0:00:04] alpha\n\n**Speaker 1**\n[0:00:05 - 0:00:09] bravo\n"))
