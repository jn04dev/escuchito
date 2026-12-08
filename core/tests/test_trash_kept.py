"""The Trash takes a recording's kept audio and clips with it (AUD-6; SAT-29's Trash half).

Deleted, then Empty Deleted: the recording's ``<home>/kept/`` and ``<home>/clips/`` files
go to the Mac Trash with its transcript and source, through the same plan, checks and
injected mover as today's files; a voiceprint taken from it stays with its person
(SPK-16). The mover here renames into a synthetic Trash folder; the native one is never
called.
"""
import sqlite3
import unittest
from datetime import timedelta

from tests._audio_home import NOW, AudioHome
from tests.test_audio_fail_closed import old_store, unreadable_store
from escuchito_core import trash


class KeptAudioInTheTrashTests(unittest.TestCase):
    def setUp(self):
        self.home = home = AudioHome(self)
        self.bin = home.root / "synthetic-trash"
        self.bin.mkdir()
        self.moved = []
        self.session = home.session(review={"deleted": True,
                                            "deleted_at": (NOW - timedelta(days=60)).isoformat()})
        self.kept = home.paths.kept_dir / "1.m4a"
        self.clip = home.paths.clips_dir / "1-1.m4a"
        for path in (self.kept, self.clip):
            path.parent.mkdir()
            path.write_bytes(b"synthetic m4a")
        seg = home.segment(self.session, state="kept", kept_path=self.kept)
        assert seg == 1
        person = home.conn.execute("INSERT INTO people(name, name_key, created_at, updated_at) "
                                   "VALUES ('Person A', 'person a', ?, ?)", (NOW.isoformat(),) * 2).lastrowid
        speaker = home.conn.execute(
            "INSERT INTO speakers(session_id, label, person_id, talk_s, clip_path, created_at) "
            "VALUES (?, 1, ?, 40.0, ?, ?)", (self.session, person, str(self.clip), NOW.isoformat())).lastrowid
        home.conn.execute("INSERT INTO voiceprints(person_id, model, vector, source_session_id, "
                          "source_speaker_id, created_at) VALUES (?, 'm', x'01', ?, ?, ?)",
                          (person, self.session, speaker, NOW.isoformat()))

    def mover(self, path):
        target = self.bin / f"{len(self.moved)}-{path.name}"
        path.rename(target)
        self.moved.append(path.name)
        return str(target)

    def empty(self, conn=None):
        return trash.empty_deleted(conn or self.home.conn, self.home.paths, now=NOW, mover=self.mover)

    def test_empty_deleted_moves_kept_audio_and_clips_to_the_trash_and_keeps_the_voiceprint(self):
        result = self.empty()

        self.assertEqual((result["trashed"], result["failed"]), (1, 0))
        self.assertEqual(sorted(self.moved), ["1-1.m4a", "1.m4a"])
        self.assertEqual(list(self.home.paths.kept_dir.iterdir()), [])
        self.assertEqual(list(self.home.paths.clips_dir.iterdir()), [])
        self.assertEqual(self.home.conn.execute("SELECT COUNT(*) FROM voiceprints").fetchone()[0], 1)

    def test_a_kept_file_that_is_a_symlink_is_refused(self):
        target = self.home.root / "elsewhere.m4a"
        self.kept.rename(target)
        self.kept.symlink_to(target)
        result = self.empty()
        self.assertEqual((result["trashed"], result["failed"]), (0, 1))
        self.assertEqual(self.moved, [])
        self.assertTrue(target.exists())

    def test_an_old_store_moves_nothing(self):
        result = self.empty(old_store(self.home))
        self.assertEqual(result["failed"], 1)
        self.assertEqual(self.moved, [])
        self.assertTrue(self.kept.exists() and self.clip.exists())

    def test_an_unreadable_store_moves_nothing(self):
        with self.assertRaises(sqlite3.DatabaseError):
            self.empty(unreadable_store(self.home))
        self.assertEqual(self.moved, [])
        self.assertTrue(self.kept.exists() and self.clip.exists())


if __name__ == "__main__":
    unittest.main()
