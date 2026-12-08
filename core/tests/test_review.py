"""Synthetic review-library regressions; no model, device, or production data access."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from escuchito_core import config, review
from escuchito_core.app_service import AppService
from escuchito_core.db import open_db
from escuchito_core.settings import Settings
from escuchito_core.worker import WorkerCoordinator

NOW = "2026-09-21T12:00:00+00:00"


class ReviewLibraryTests(unittest.TestCase):
    def setUp(self):
        # Preserve fixtures for diagnosis; never touch production state.
        self.root = Path(tempfile.mkdtemp(prefix="escuchito-review-test-"))
        self.app = AppService(home=self.root / "state", transcripts_dir=self.root / "vault",
                              settings=Settings(consent_accepted=False))
        self.paths = self.app.paths
        self.paths.library_dir.mkdir()
        self.conn = open_db(self.paths.store)
        self.addCleanup(self.conn.close)

    def session(self, n=1, *, path=None, status="published"):
        if path is None:
            path = self.paths.library_dir / f"conversation-{n}.md"
            path.write_text("Maya: We will request the garden repair estimate.\n")
        return self.conn.execute(
            "INSERT INTO sessions(uuid,kind,status,started_at,created_at,updated_at,transcript_path,user_title) VALUES (?,?,?,?,?,?,?,?)",
            (f"synthetic-{n}", "ingest", status, NOW, NOW, NOW, str(path), "Garden repairs"),
        ).lastrowid

    def test_delete_restore_preserves_transcript_and_review_metadata(self):
        ident = self.session()
        source = review.transcript_path(self.conn, self.paths, ident)
        before = source.read_bytes()
        review.update(self.conn, ident, {"title": "Garden", "summary": "Repair estimate pending."})
        self.app._review_update({"id": ident, "action": "delete"})
        self.assertTrue(review.metadata(self.conn, ident)["deleted"])
        self.app._review_update({"id": ident, "action": "restore"})
        data = review.metadata(self.conn, ident)
        self.assertFalse(data["deleted"])
        self.assertEqual(data["summary"], "Repair estimate pending.")
        self.assertEqual(source.read_bytes(), before)
        for action in ("edit", "reviewed", "send", "decision", "categories", "categories_auto", "retry_jev"):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "unknown review action"):
                self.app._review_update({"id": ident, "action": action})  # REM-1

    def test_delete_refuses_active_in_progress_and_pending_command_sessions(self):
        from escuchito_core.pipeline.worker_commands import dispatch
        from escuchito_core import commands as cmds
        for status in ("open", "ended"):
            with self.subTest(session_status=status):
                ident = self.session(n=10 if status == "open" else 11, status=status)
                with self.assertRaisesRegex(ValueError, "still active"):
                    self.app._review_update({"id": ident, "action": "delete"})
                self.assertFalse(review.metadata(self.conn, ident).get("deleted"))
        for seg_status in ("recording", "captured", "transcribing"):
            with self.subTest(segment_status=seg_status):
                ident = self.session(n=20 + len(seg_status), status="published")
                self.conn.execute(
                    "INSERT INTO segments(session_id,seq,source,status,started_at,start_reason,duration_s) VALUES (?,?,?,?,?,?,?)",
                    (ident, 0, "file", seg_status, NOW, "ingest", 5),
                )
                self.conn.commit()
                with self.assertRaisesRegex(ValueError, "still being processed"):
                    self.app._review_update({"id": ident, "action": "delete"})
                self.assertFalse(review.metadata(self.conn, ident).get("deleted"))
        pending_id = self.session(n=40, status="published")
        settled_id = self.session(n=41, status="published")
        cmds.enqueue(self.conn, "rename_session", {"session_id": pending_id, "title": "Queued"})
        batch = self.app._review_batch({"ids": [pending_id, settled_id], "action": "delete"})
        self.assertEqual(batch["succeeded"], 1)
        self.assertEqual(batch["failed"], 1)
        self.assertEqual(batch["results"][0]["ok"], False)
        self.assertIn("pending operation", batch["results"][0]["error"])
        self.assertEqual(batch["results"][1], {"id": settled_id, "ok": True})
        self.assertTrue(review.metadata(self.conn, settled_id).get("deleted"))
        with self.assertRaisesRegex(ValueError, "Restore this recording"):
            dispatch(self.conn, self.paths, object(), "rename_session", {"session_id": settled_id, "title": "Late"})

    def test_worker_publication_stays_local(self):
        ident = self.session(status="ended")
        self.conn.execute("UPDATE sessions SET transcript_path=NULL WHERE id=?", (ident,))
        self.conn.execute("INSERT INTO segments(session_id,seq,source,status,started_at,start_reason,duration_s,asr_segments) VALUES (?,?,?,?,?,?,?,?)",
                          (ident, 0, "file", "transcribed", NOW, "ingest", 5, '[[0,5,"Maya discusses a garden repair estimate."]]'))
        worker = WorkerCoordinator(self.conn, self.paths, object())
        self.assertEqual(worker._publish_ready(), [ident])
        source = review.transcript_path(self.conn, self.paths, ident)
        self.assertIn(self.paths.library_dir.resolve(), source.parents)
        self.assertFalse(self.paths.transcripts_dir.exists())

    def test_rejects_outside_source_and_symlink_escape(self):
        outside = self.root / "outside.md"
        outside.write_text("Outside text")
        link = self.paths.library_dir / "escape.md"
        link.symlink_to(outside)
        for n, path in enumerate((outside, link), 1):
            with self.subTest(path=path):
                ident = self.session(n, path=path)
                with self.assertRaisesRegex(ValueError, "outside"):
                    review.transcript_path(self.conn, self.paths, ident)

    def test_legacy_preview_survives_output_folder_change_and_restart(self):
        self.paths.transcripts_dir.mkdir()
        old = self.paths.transcripts_dir / "legacy.md"
        old.write_text(text := "Synthetic legacy transcript")
        ident = self.session(path=old)
        new_root = self.root / "new-vault"
        self.app._settings_set({"values": {"transcripts_dir": str(new_root)}})
        self.assertEqual(review.transcript_path(self.conn, self.app.paths, ident).read_text(), text)
        # The restart is given neither the folder nor the settings: it reads the saved settings
        # file. The variable names a different scratch folder, which the saved value must beat.
        decoy = self.root / "decoy-vault"
        with patch.dict(os.environ, {config.ENV_TRANSCRIPTS: str(decoy)}):
            restarted = AppService(home=self.paths.home)
        self.assertEqual(restarted.paths.transcripts_dir, new_root)
        self.assertEqual(review.transcript_path(self.conn, restarted.paths, ident).read_text(), text)
        unrelated = self.root / "outside.md"
        unrelated.write_text("Still not trusted")
        bad_id = self.session(2, path=unrelated)
        with self.assertRaisesRegex(ValueError, "outside"):
            review.transcript_path(self.conn, restarted.paths, bad_id)


class ReviewAnalysisTests(unittest.TestCase):
    @staticmethod
    def result(participants=(), summary="Garden repair estimate discussed."):
        return {"title": "Garden repairs", "summary": summary, "topics": ["Garden"], "participants": list(participants)}

    def test_long_conversation_covers_every_chunk_and_last_topic(self):
        text = "\n".join(f"TOPIC{i:04d} " + "garden discussion " * 8 for i in range(130)) + "\nFINAL_DECISION"
        calls = []
        def invoke(chunk, language):
            calls.append(chunk)
            return self.result(summary="FINAL_DECISION" if "FINAL_DECISION" in chunk else "Garden discussion")
        result = review.analyze(text, invoke=invoke)
        originals = calls[:result["analysis_chunks"]]
        self.assertGreater(len(originals), 3)
        for i in range(130):
            self.assertTrue(any(f"TOPIC{i:04d}" in chunk for chunk in originals), i)
        self.assertIn("FINAL_DECISION", originals[-1])
        self.assertIn("FINAL_DECISION", result["summary"])

    def test_rejects_absent_person_and_nonverbatim_evidence(self):
        text = "Lucía: Soy Lucía. Andrés no está en esta conversación."
        proposed = [{"name": "Andrés", "evidence": "Andrés no está en esta conversación."},
                    {"name": "Andres", "evidence": "Soy Andres."}]
        result = review.analyze(text, "es", invoke=lambda *_: self.result(proposed))
        self.assertEqual(result["participants"], [])

    def test_preserves_explicit_english_and_spanish_speakers(self):
        for language, name, evidence in [("en", "Maya", "My name is Maya."), ("en", "Sam", "Sam: We need an estimate."),
                                          ("es", "Lucía", "Soy Lucía."), ("es", "José", "José: Falta el presupuesto.")]:
            with self.subTest(language=language, name=name):
                participant = {"name": name, "evidence": evidence}
                result = review.analyze(evidence, language, invoke=lambda *_: self.result([participant]))
                self.assertEqual(result["participants"], [participant])

    def test_rejects_generic_speaker_placeholders(self):
        for name in ("Unknown speaker", "Persona no identificada", "Speaker 1"):
            with self.subTest(name=name):
                text = name + ": We need an estimate."
                result = review.analyze(text, invoke=lambda *_: self.result([{"name": name, "evidence": text}]))
                self.assertEqual(result["participants"], [])


if __name__ == "__main__":
    unittest.main()
