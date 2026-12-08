"""The plain-text export, the reading copy (UI-8, SAT-18): title, date and turns from the
read model, lines split where the speaker changes, names and timestamps each on or off."""
from tests._export_case import STARTED, ExportCase

# SAT-18's golden format, timestamps and names on.
GOLDEN = """\
Weekly sync

Recorded Tuesday 17 November 2026, 14:05. Exported from Escuchito.

Person A [0:14]
alpha bravo charlie hotel india

Speaker 2 [0:59]
juliet kilo lima mike
"""


class TextCase(ExportCase):
    def two_speakers(self, started_at=STARTED, **session):
        """Person A, then Speaker 2, who takes over inside the second line (its words
        say where); a marker, which a reading copy does not carry."""
        ident = self.session(started_at, **{"title": "Weekly sync", "title_source": "user_start", **session})
        segment = self.segment(ident, [(14.0, 20.0, "alpha bravo charlie"), (40.0, 62.0, "hotel india juliet kilo"),
                                       (63.0, 70.0, "lima mike")], duration_s=90.0,
                               words=[[40.0, 41.0, "hotel"], [42.0, 43.0, "india"], [59.0, 60.0, "juliet"],
                                      [61.0, 62.0, "kilo"]])
        self.marker(ident, segment, 30.0, "2026-11-17T14:05:30-07:00")
        a = self.speaker(ident, 1, person_id=self.person("Person A"))
        b = self.speaker(ident, 2)
        self.turn(ident, a, 14.0, 58.0)
        self.turn(ident, b, 59.0, 90.0)
        self.publish(ident)
        return ident

    def text(self, ident, **options):
        [path] = self.export([ident], format="text", **options)
        return path.read_text(encoding="utf-8")


class GoldenTests(TextCase):
    def test_timestamps_and_names_on(self):
        self.assertEqual(self.text(self.two_speakers(), names=True, timestamps=True), GOLDEN)

    def test_each_option(self):
        ident = self.two_speakers()
        self.assertEqual(self.text(ident, names=False, timestamps=True), GOLDEN.replace(
            "Person A [0:14]", "[0:14]").replace("Speaker 2 [0:59]", "[0:59]"))
        self.assertEqual(self.text(ident, names=True, timestamps=False), GOLDEN.replace(
            "Person A [0:14]", "Person A").replace("Speaker 2 [0:59]", "Speaker 2"))
        self.assertEqual(self.text(ident, names=False, timestamps=False), """\
Weekly sync

Recorded Tuesday 17 November 2026, 14:05. Exported from Escuchito.

alpha bravo charlie hotel india

juliet kilo lima mike
""")

    def test_names_and_timestamps_are_on_by_default(self):
        self.assertEqual(self.text(self.two_speakers()), GOLDEN)


class DateAndClockTests(TextCase):
    def test_an_import_reads_imported_and_the_time_the_app_stored_it(self):
        ident = self.two_speakers(kind="ingest", started_at="2026-03-02T09:00:00-07:00",
                                  created_at="2026-11-17T14:05:41-07:00")
        self.assertIn("\n\nImported Tuesday 17 November 2026, 14:05. Exported from Escuchito.\n\n",
                      self.text(ident))

    def test_the_wall_clock_is_read_as_stored_and_never_shifted(self):
        ident = self.two_speakers(started_at="2026-11-18T01:30:00+09:00")   # 01:30 Wednesday, as stored
        self.assertIn("\n\nRecorded Wednesday 18 November 2026, 01:30.", self.text(ident))

    def test_from_an_hour_on_the_clock_shows_hours(self):
        ident = self.session(STARTED, title="Long", title_source="user_start")
        self.segment(ident, [(5.0, 9.0, "alpha"), (3725.0, 3729.0, "bravo")], duration_s=4000.0)
        self.publish(ident)
        text = self.text(ident)
        self.assertTrue(text.endswith("\n\n[0:05]\nalpha\n\n[1:02:05]\nbravo\n"), text)

    def test_spanish_writes_the_weekday_and_month_in_spanish(self):
        self.settings = self.settings.__class__(language="es")
        text = self.text(self.two_speakers())
        self.assertIn("\n\nGrabado el martes 17 de noviembre de 2026, 14:05. Exportado desde Escuchito.\n\n", text)
        self.assertIn("\n\nHablante 2 [0:59]\n", text)


class UnknownSpeakerTests(TextCase):
    def test_lines_no_speaker_holds_are_each_a_turn_without_a_name(self):
        ident = self.session(STARTED, title="Weekly sync", title_source="user_start")
        self.segment(ident, [(0.0, 4.0, "alpha bravo"), (5.0, 9.0, "charlie")], duration_s=60.0)
        self.publish(ident)
        self.assertTrue(self.text(ident).endswith(
            "Exported from Escuchito.\n\n[0:00]\nalpha bravo\n\n[0:05]\ncharlie\n"))


    def test_with_speakers_a_line_no_speaker_holds_reads_unknown_speaker(self):
        ident = self.session(STARTED, title="Weekly sync", title_source="user_start")
        self.segment(ident, [(0.0, 4.0, "alpha"), (5.0, 9.0, "bravo"), (10.0, 14.0, "charlie")], duration_s=30.0)
        a = self.speaker(ident, 1, person_id=self.person("Person A"))
        self.turn(ident, a, 0.0, 4.5)
        self.turn(ident, a, 9.5, 14.0)
        self.publish(ident)
        self.assertTrue(self.text(ident).endswith(
            "\n\nPerson A [0:00]\nalpha\n\nUnknown speaker [0:05]\nbravo\n\nPerson A [0:10]\ncharlie\n"),
            self.text(ident))


class GapTests(TextCase):
    def test_a_gap_in_the_recording_starts_a_new_turn_and_a_marker_does_not(self):
        ident = self.session(STARTED, title="Weekly sync", title_source="user_start")
        first = self.segment(ident, [(0.0, 4.0, "alpha"), (5.0, 9.0, "bravo")], started_at=STARTED,
                             ended_at="2026-11-17T14:05:30-07:00", duration_s=30.0)
        self.marker(ident, first, 4.5, "2026-11-17T14:05:04-07:00")
        self.segment(ident, [(0.0, 4.0, "charlie")], seq=1, started_at="2026-11-17T14:10:00-07:00",
                     ended_at="2026-11-17T14:10:30-07:00", duration_s=30.0)
        self.turn(ident, self.speaker(ident, 1), 0.0, 60.0)
        self.publish(ident)
        self.assertTrue(self.text(ident).endswith(
            "\n\nSpeaker 1 [0:00]\nalpha bravo\n\nSpeaker 1 [0:30]\ncharlie\n"), self.text(ident))
