"""build/run_scratch.py: what a scratch home's saved settings may name (PD-5's outer layer).

A copied profile's ``settings.json`` may name watch folders. The core imports audio from
each, so each saved watch folder is checked as the export folder is: refused at or under a
protected path or V1's home, or holding a link into one; a value that is not a list of
folders is refused unread (deferred L14 row 3). A copied store's ``transcript_path`` rows
must lie in the scratch home or the export folder (the variable's; a saved one must be that
folder, ruling R29-7, so it widens nothing): a rename moves the file a row names, so a row
naming a real transcript is refused, read only (row 13). Each rule is held by a seeded sweep against an oracle written here (pinned
seeds and a fresh one, printed). The defaults are injected through the guard's seam, as
in ``test_run_scratch``.
"""
import contextlib
import json
import random
import sqlite3
import unittest

from tests.test_run_scratch import LauncherCase, run_scratch
from tests.test_run_scratch_roots import SEEDS, _fresh_seed, _key, _respell


class SavedWatchFoldersTest(LauncherCase):
    def save(self, settings):
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "settings.json").write_text(json.dumps(settings))

    def test_a_saved_watch_folder_in_the_default_transcripts_folder_is_refused(self):
        self.save({"watch_folders": [str(self.tmp / "scratch" / "watch"), str(self.default_transcripts / "inbox")]})
        self.assertRefused(self.env(), "watch folder", "settings.json")

    def test_a_saved_watch_folder_holding_a_link_into_a_protected_home_is_refused(self):
        watch = self.tmp / "scratch" / "watch"
        watch.mkdir(parents=True)
        (watch / "audio").symlink_to(self.default_home / "audio")
        self.save({"watch_folders": [str(watch)]})
        self.assertRefused(self.env(), "watch folder", "audio")

    def test_scratch_watch_folders_pass(self):
        self.save({"watch_folders": [str(self.tmp / "scratch" / "watch"), str(self.tmp / "scratch" / "more")]})
        run_scratch.scratch_env(self.env())

    def test_a_generated_sweep_of_saved_watch_folders(self):
        """Oracle: refused when ``watch_folders`` is saved and is not a list, holds anything
        but a non-empty string, or names a folder that is, by parts with case folded, at or
        under a protected path or V1's home."""
        (self.tmp / "detour").mkdir()
        protected = [_key(p.relative_to(self.tmp).parts)
                     for p in (self.default_home, self.default_transcripts, self.v1_home)]
        pool = [["Real", "AppHome"], ["Real", "AppHome", "audio"], ["Real", "Exports"], ["Real", "Exports", "in"],
                ["Real", "V1Home"], ["scratch", "watch"], ["Real", "AppHome-scratch"], ["Real", "Exports2"],
                ["scratch", "Real", "Exports"]]
        for seed in (*SEEDS, _fresh_seed()):
            rng = random.Random(seed)
            for _ in range(60):
                kind = rng.choice(["absent", "list", "list", "list", "not a list"])
                settings, expected = {"source": "mic"}, False
                if kind == "not a list":
                    settings["watch_folders"], expected = rng.choice(["/tmp/watch", 3, {}, None, True]), True
                elif kind == "list":
                    folders = []
                    for _ in range(rng.randint(0, 3)):
                        pick = rng.random()
                        if pick < 0.1:
                            folders.append(rng.choice(["", 5, None]))
                            expected = True
                        else:
                            parts = rng.choice(pool)
                            folders.append(str(self.tmp.joinpath(*_respell(rng, parts))))
                            expected = expected or any(_key(parts)[:len(k)] == k for k in protected)
                    settings["watch_folders"] = folders
                self.save(settings)
                with self.subTest(seed=seed, settings=settings):
                    try:
                        run_scratch.scratch_env(self.env())
                        refused = False
                    except run_scratch.Refused as exc:
                        refused = "watch" in str(exc)
                    self.assertEqual(refused, expected)


class CopiedStoreTest(LauncherCase):
    def store(self, paths, *, table=True):
        self.home.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(self.home / "escuchito.sqlite3")) as conn, conn:
            if table:
                conn.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY, transcript_path TEXT)")
                conn.executemany("INSERT INTO sessions (transcript_path) VALUES (?)", [(p,) for p in paths])

    def test_a_row_naming_a_transcript_in_the_default_transcripts_folder_is_refused(self):
        self.store([str(self.home / "library" / "a.md"), str(self.default_transcripts / "2026" / "a.md")])
        self.assertRefused(self.env(), "transcript_path", str(self.default_transcripts / "2026"))

    def test_rows_in_the_home_and_the_export_folder_pass_and_the_store_is_unchanged(self):
        self.store([str(self.home / "library" / "a.md"), str(self.transcripts / "b.md"), None])
        before = (self.home / "escuchito.sqlite3").read_bytes()
        run_scratch.scratch_env(self.env())
        self.assertEqual((self.home / "escuchito.sqlite3").read_bytes(), before)

    def test_a_store_with_no_sessions_table_passes(self):
        self.store([], table=False)
        run_scratch.scratch_env(self.env())

    def test_a_generated_sweep_of_copied_stores(self):
        """Oracle: refused when any row's path is not absolute, or is not, by parts with case
        folded, in the home or the export folder. A saved ``transcripts_dir`` names the export
        folder by another spelling (ruling R29-7), so rows in another folder stay refused."""
        (self.tmp / "detour").mkdir()
        saved = self.tmp / "scratch" / "saved-exports"
        inside = [p.relative_to(self.tmp).parts for p in (self.home, self.transcripts)]
        pool = [[*self.home.relative_to(self.tmp).parts, "library", "a.md"],
                [*self.transcripts.relative_to(self.tmp).parts, "2026", "b.md"],
                [*saved.relative_to(self.tmp).parts, "c.md"], ["Real", "Exports", "2026", "d.md"],
                ["scratch", "other", "e.md"], ["scratch", "home-old", "f.md"]]
        for seed in (*SEEDS, _fresh_seed()):
            rng = random.Random(seed)
            for _ in range(40):
                (self.home / "escuchito.sqlite3").unlink(missing_ok=True)
                (self.home / "settings.json").unlink(missing_ok=True)
                allowed = [_key(parts) for parts in inside]
                if rng.random() < 0.4:
                    self.home.mkdir(parents=True, exist_ok=True)
                    settings = {"transcripts_dir": f"/.nofollow{self.transcripts}"}  # the export folder, respelt
                    (self.home / "settings.json").write_text(json.dumps(settings))
                    saved_too = True
                else:
                    saved_too = False
                rows, expected = [], False
                for _ in range(rng.randint(0, 4)):
                    pick = rng.random()
                    if pick < 0.1:
                        rows.append(None)
                    elif pick < 0.2:
                        rows.append(rng.choice(["", "library/a.md"]))
                        expected = True
                    else:
                        parts = rng.choice(pool)
                        rows.append(str(self.tmp.joinpath(*_respell(rng, parts))))
                        expected = expected or not any(_key(parts)[:len(k)] == k for k in allowed)
                self.store(rows)
                with self.subTest(seed=seed, rows=rows, saved=saved_too):
                    try:
                        run_scratch.scratch_env(self.env())
                        refused = False
                    except run_scratch.Refused as exc:
                        refused = "transcript_path" in str(exc)
                    self.assertEqual(refused, expected)


if __name__ == "__main__":
    unittest.main()
