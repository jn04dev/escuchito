"""Titling chain tests for FR-34 and SAT-G1."""
import json
import os
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timezone
from pathlib import Path

from escuchito_core.db import open_db
from escuchito_core.pipeline.titling import (
    FALLBACK_TITLE,
    answer_naming_prompt,
    end_session_title_hook,
    first_words_heuristic,
    naming_prompt_enabled,
    rename_session,
    resolve_title,
    sanitize_title,
    session_filename,
    set_naming_prompt_enabled,
    set_start_title,
    timestamp_prefix,
    transcript_filename,
)


NOW = datetime(2026, 7, 21, 14, 5, tzinfo=timezone.utc)
STARTED = "2026-07-21T14:05:19+00:00"


class PureTitlingTests(unittest.TestCase):
    def test_timestamp_prefix_is_windows_safe(self):
        self.assertEqual(timestamp_prefix(STARTED), "2026-07-21 1405")
        self.assertEqual(timestamp_prefix(NOW), "2026-07-21 1405")
        self.assertNotIn(":", timestamp_prefix(STARTED))

    def test_start_title_has_priority_over_end_title_and_heuristic(self):
        choice = resolve_title(
            "a transcript fallback", start_title="Inicio", end_title="Final"
        )
        self.assertEqual((choice.title, choice.source), ("Inicio", "user_start"))

    def test_end_title_has_priority_over_heuristic(self):
        choice = resolve_title("fallback words", end_title="Reunión de prueba")
        self.assertEqual(
            (choice.title, choice.source), ("Reunión de prueba", "user_prompt")
        )

    def test_spanish_heuristic_skips_fillers_and_keeps_accents(self):
        self.assertEqual(
            first_words_heuristic("Eh, bueno, la reunión de mañana sobre diseño técnico"),
            "reunión mañana sobre diseño",
        )

    def test_english_heuristic_skips_fillers_and_markers(self):
        text = "[0:00:00 - 0:00:04] Um, so the quarterly roadmap needs review"
        self.assertEqual(first_words_heuristic(text), "quarterly roadmap needs review")

    def test_heuristic_falls_back_for_empty_or_filler_only_text(self):
        self.assertEqual(first_words_heuristic(""), FALLBACK_TITLE)
        self.assertEqual(first_words_heuristic("um eh pues the la y"), FALLBACK_TITLE)

    def test_windows_forbidden_set_and_controls_are_replaced(self):
        unsafe = '<Reunión>: de "prueba" / \\ | ? *\n.'
        safe = sanitize_title(unsafe)
        for forbidden in '<>:"/\\|?*':
            self.assertNotIn(forbidden, safe)
        self.assertNotIn("\n", safe)
        self.assertFalse(safe.endswith((".", " ")))
        self.assertIn("Reunión", safe)

    def test_accents_are_preserved_verbatim(self):
        title = "Árbol, Reunión de pingüinos Ñandú"
        self.assertEqual(sanitize_title(title), title)

    def test_reserved_windows_device_names_are_avoided(self):
        for reserved in ("CON", "prn.txt", "AUX", "nul", "COM1", "lpt9.md"):
            with self.subTest(reserved=reserved):
                safe = sanitize_title(reserved)
                self.assertNotEqual(
                    safe.split(".", 1)[0].upper(),
                    reserved.split(".", 1)[0].upper(),
                )

    def test_sat_g1_decline_both_filename(self):
        choice = resolve_title("Eh, la reunión semanal del equipo continúa")
        self.assertEqual(
            transcript_filename(STARTED, choice.title),
            "2026-07-21 1405 - reunión semanal equipo continúa.md",
        )

    def test_sat_g1_end_title_is_verbatim(self):
        choice = resolve_title("ignored", end_title="Reunión de prueba")
        self.assertEqual(
            transcript_filename(STARTED, choice.title),
            "2026-07-21 1405 - Reunión de prueba.md",
        )


class DatabaseTitlingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.conn = open_db(str(self.root / "state.db"))

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _session(self, session_id: str = "s1", **values) -> int:
        row = dict(
            uuid=session_id,
            kind="live",
            status="ended",
            started_at=STARTED,
            created_at=STARTED,
            updated_at=STARTED,
        )
        row.update(values)
        columns = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        cur = self.conn.execute(
            f"INSERT INTO sessions ({columns}) VALUES ({marks})", tuple(row.values())
        )
        return int(cur.lastrowid)

    def _segment(self, session_id: int, text: str, seq: int = 0) -> None:
        self.conn.execute(
            "INSERT INTO segments "
            "(session_id, seq, source, status, started_at, start_reason, asr_segments) "
            "VALUES (?, ?, 'mic', 'transcribed', ?, 'user_start', ?)",
            (session_id, seq, STARTED, json.dumps([[0, 2, text, "es"]])),
        )

    def _row(self, session_id: int):
        return self.conn.execute(
            "SELECT * FROM sessions WHERE id=?", (session_id,)
        ).fetchone()

    def test_prompt_preference_is_on_by_default_and_can_be_disabled(self):
        self.assertTrue(naming_prompt_enabled(self.conn))
        set_naming_prompt_enabled(self.conn, False)
        self.assertFalse(naming_prompt_enabled(self.conn))
        set_naming_prompt_enabled(self.conn, True)
        self.assertTrue(naming_prompt_enabled(self.conn))

    def test_start_title_suppresses_end_prompt(self):
        session_id = self._session()
        choice = set_start_title(self.conn, session_id, "Notas de café", NOW)
        result = end_session_title_hook(self.conn, session_id, now=NOW)
        self.assertEqual(result, choice)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0
        )

    def test_default_end_hook_emits_one_key_only_prompt(self):
        session_id = self._session()
        self.assertIsNone(end_session_title_hook(self.conn, session_id, now=NOW))
        self.assertIsNone(end_session_title_hook(self.conn, session_id, now=NOW))
        events = self.conn.execute("SELECT * FROM events").fetchall()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["kind"], "naming_prompt")
        self.assertEqual(json.loads(events[0]["payload"]), {"session_id": session_id})
        self.assertEqual(self._row(session_id)["naming_prompt"], "pending")

    def test_disabled_prompt_uses_ordered_asr_heuristic(self):
        session_id = self._session()
        self._segment(session_id, "Eh, la planificación técnica para mañana")
        set_naming_prompt_enabled(self.conn, False)
        choice = end_session_title_hook(self.conn, session_id, now=NOW)
        self.assertEqual(choice.title, "planificación técnica mañana")
        row = self._row(session_id)
        self.assertEqual(row["title_source"], "heuristic")
        self.assertEqual(row["naming_prompt"], "skipped")

    def test_declining_prompt_uses_heuristic_and_sat_filename(self):
        session_id = self._session()
        self._segment(session_id, "Pues la reunión semanal del equipo continúa")
        end_session_title_hook(self.conn, session_id, now=NOW)
        choice = answer_naming_prompt(self.conn, session_id, None, now=NOW)
        self.assertEqual(choice.source, "heuristic")
        self.assertEqual(
            session_filename(self.conn, session_id),
            "2026-07-21 1405 - reunión semanal equipo continúa.md",
        )

    def test_accepting_prompt_preserves_title_verbatim(self):
        session_id = self._session()
        end_session_title_hook(self.conn, session_id, now=NOW)
        choice = answer_naming_prompt(
            self.conn, session_id, "Reunión de prueba", now=NOW
        )
        self.assertEqual(choice.title, "Reunión de prueba")
        self.assertEqual(self._row(session_id)["naming_prompt"], "answered")
        self.assertEqual(
            session_filename(self.conn, session_id),
            "2026-07-21 1405 - Reunión de prueba.md",
        )

    def test_rename_unpublished_session_updates_metadata(self):
        session_id = self._session()
        result = rename_session(self.conn, session_id, "Nuevo título", NOW)
        self.assertIsNone(result.path)
        row = self._row(session_id)
        self.assertEqual(row["user_title"], "Nuevo título")
        self.assertEqual(row["title_source"], "rename")

    def test_rename_published_session_moves_file_atomically(self):
        old_path = self.root / "2026-07-21 1405 - Viejo.md"
        old_path.write_text("transcript", encoding="utf-8")
        session_id = self._session(
            status="published", user_title="Viejo", transcript_path=str(old_path)
        )
        result = rename_session(self.conn, session_id, "Reunión de prueba", NOW)
        expected = self.root / "2026-07-21 1405 - Reunión de prueba.md"
        self.assertEqual(result.path, expected)
        self.assertFalse(old_path.exists())
        self.assertEqual(expected.read_text(encoding="utf-8"), "transcript")
        self.assertEqual(self._row(session_id)["transcript_path"], str(expected))

    def test_rename_directory_fsync_failure_keeps_db_recorded_file_reachable(self):
        old_path = self.root / "2026-07-21 1405 - Viejo.md"
        old_path.write_text("transcript", encoding="utf-8")
        session_id = self._session(
            status="published", user_title="Viejo", transcript_path=str(old_path)
        )

        with unittest.mock.patch(
            "escuchito_core.pipeline.publish.fsync_directory",
            side_effect=OSError("simulated directory durability failure"),
        ):
            with self.assertRaisesRegex(OSError, "directory durability failure"):
                rename_session(self.conn, session_id, "Nuevo", NOW)

        # The transaction rolled back, so the transcript must be reachable at the
        # path the database still records even though the install itself completed
        # before the injected durability failure.
        row = self._row(session_id)
        recorded = Path(row["transcript_path"])
        self.assertEqual(recorded, old_path)
        self.assertTrue(recorded.exists())
        self.assertEqual(recorded.read_text(encoding="utf-8"), "transcript")
        self.assertFalse((self.root / "2026-07-21 1405 - Nuevo.md").exists())

    def test_rename_refuses_to_overwrite_another_file(self):
        old_path = self.root / "2026-07-21 1405 - Viejo.md"
        target = self.root / "2026-07-21 1405 - Ocupado.md"
        old_path.write_text("mine", encoding="utf-8")
        target.write_text("other", encoding="utf-8")
        session_id = self._session(
            status="published", user_title="Viejo", transcript_path=str(old_path)
        )
        with self.assertRaises(FileExistsError):
            rename_session(self.conn, session_id, "Ocupado", NOW)
        self.assertEqual(old_path.read_text(encoding="utf-8"), "mine")
        self.assertEqual(target.read_text(encoding="utf-8"), "other")
        self.assertEqual(self._row(session_id)["user_title"], "Viejo")

    def test_rename_refuses_a_target_created_after_the_existence_check(self):
        # The exists() check is NOT atomic with the install. A OneDrive sync or any
        # other writer creating the target in that window used to have its file
        # silently replaced, because the install defaulted to overwrite. The test
        # above only covers a target present BEFORE the check, so it misses this race.
        old_path = self.root / "2026-07-21 1405 - Viejo.md"
        old_path.write_text("mine", encoding="utf-8")
        target = self.root / "2026-07-21 1405 - Ocupado.md"
        session_id = self._session(
            status="published", user_title="Viejo", transcript_path=str(old_path)
        )

        real_link = os.link

        def racing_link(src, dst, *a, **kw):
            # a concurrent writer wins the window, after the check, before the install
            if Path(dst) == target and not target.exists():
                target.write_text("racer wrote first", encoding="utf-8")
            return real_link(src, dst, *a, **kw)

        with unittest.mock.patch("escuchito_core.pipeline.publish.os.link", racing_link):
            with self.assertRaises(Exception):
                rename_session(self.conn, session_id, "Ocupado", NOW)

        # the racer's bytes survive, our transcript survives, the row is unchanged
        self.assertEqual(target.read_text(encoding="utf-8"), "racer wrote first")
        self.assertEqual(old_path.read_text(encoding="utf-8"), "mine")
        self.assertEqual(self._row(session_id)["user_title"], "Viejo")
        self.assertEqual(self._row(session_id)["transcript_path"], str(old_path))


    def test_dangling_symlink_target_is_reported_occupied_not_wedged(self):
        # Same root cause as the publish case: the guard must agree with the
        # no-clobber installer. A dangling symlink at the target is invisible to
        # exists(), so the guard passed and atomic_publish then raised, making rename
        # fail permanently instead of reporting the destination as occupied.
        old_path = self.root / "2026-07-21 1405 - Viejo.md"
        old_path.write_text("mine", encoding="utf-8")
        target = self.root / "2026-07-21 1405 - Ocupado.md"
        os.symlink(self.root / "nonexistent-target.md", target)
        session_id = self._session(
            status="published", user_title="Viejo", transcript_path=str(old_path)
        )
        with self.assertRaises(FileExistsError):
            rename_session(self.conn, session_id, "Ocupado", NOW)
        self.assertEqual(old_path.read_text(encoding="utf-8"), "mine")
        self.assertEqual(self._row(session_id)["user_title"], "Viejo")


if __name__ == "__main__":
    unittest.main()
