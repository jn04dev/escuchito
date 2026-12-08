"""One owner for the kept-audio states and one classifier for the home's files (lane L09, A5).

The states ``segments.kept_audio_state`` takes, the moves between them and the rules read
from them (playable, removable, expirable, legacy) live in ``audio_store.states``; the
conversion, expiry, playback, guards and storage usage reach the column only through it.
The two destructive paths that act on the home's audio, the source removal
(``audio_store.guards``) and the Trash (``trash.py``), classify a path with one
classifier, ``home_files``, each through its own scope.
"""
import re
import shutil
import tempfile
import unittest
from pathlib import Path

import escuchito_core

CORE = Path(escuchito_core.__file__).parent
STATE_USERS = [CORE / "audio_store" / name for name in ("convert.py", "expire.py", "playback.py",
                                                        "guards.py")] + [CORE / "storage_service.py"]
# A state written out: an SQL literal ('kept'), or a Python string that is not a dict key
# (``storage.usage`` answers with a "kept" figure, which is not a state).
RAW_STATE = re.compile(r"'(?:kept|failed|expired|legacy)'|\"(?:kept|failed|expired|legacy)\"(?!\s*:)")


class OneStatePolicyTests(unittest.TestCase):
    def test_only_the_policy_module_reads_or_writes_a_kept_audio_state(self):
        found = []
        for path in STATE_USERS:
            text = path.read_text(encoding="utf-8")
            found += [f"{path.name}: kept_audio_state"] if "kept_audio_state" in text else []
            found += [f"{path.name}: {m}" for m in RAW_STATE.findall(text)]
        self.assertEqual(found, [])


class OnePathClassifierTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="l09-classifier-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.home = self.root / "home"
        for folder in ("staging", "audio", "gated", "failed", "kept", "clips", "library"):
            (self.home / folder).mkdir(parents=True)

    def verdicts(self, scope, names):
        from escuchito_core import home_files
        return {name: home_files.refusal(self.home / name, self.home, scope) is None for name in names}

    def test_the_source_removal_reaches_only_a_recording_directly_in_staging_or_audio(self):
        from escuchito_core import home_files
        names = ["staging/mic-1.wav", "audio/offline-1.omiopus", "staging/sha-1.m4a",
                 "gated/gated-1.wav", "failed/failed-1.omiopus", "kept/1.m4a", "clips/1-1.m4a",
                 "library/note.md", "mic-1.wav", "staging/nested/mic-1.wav",
                 "staging/.reserved.wav", "staging/pull-1.blocks", "staging/store.sqlite3"]
        reached = {"staging/mic-1.wav", "audio/offline-1.omiopus", "staging/sha-1.m4a"}
        self.assertEqual(self.verdicts(home_files.SOURCE_REMOVAL, names),
                         {name: name in reached for name in names})

    def test_the_trash_reaches_a_recording_in_the_six_audio_folders_and_a_transcript_in_the_library(self):
        from escuchito_core import home_files
        audio = ["staging/mic-1.wav", "audio/offline-1.omiopus", "gated/gated-1.wav",
                 "failed/failed-1.omiopus", "kept/1.m4a", "clips/1-1.m4a"]
        others = ["library/note.md", "mic-1.wav", "audio/nested/clip.omiopus",
                  "audio/.reserved.wav", "audio/settings.json", "staging/pull-1.blocks"]
        self.assertEqual(self.verdicts(home_files.TRASH, audio + others),
                         {name: name in audio for name in audio + others})
        self.assertEqual(self.verdicts(home_files.TRASH_TRANSCRIPT, ["library/note.md", "library/x.wav",
                                                                    "kept/note.md"]),
                         {"library/note.md": True, "library/x.wav": False, "kept/note.md": False})

    def test_a_link_is_outside_every_scope(self):
        from escuchito_core import home_files
        target = self.root / "elsewhere.wav"
        target.write_bytes(b"synthetic")
        (self.home / "staging" / "mic-link.wav").symlink_to(target)
        linked_folder = self.root / "linked-audio"
        linked_folder.mkdir()
        shutil.rmtree(self.home / "audio")
        (self.home / "audio").symlink_to(linked_folder, target_is_directory=True)
        for scope in (home_files.SOURCE_REMOVAL, home_files.TRASH):
            with self.subTest(scope=scope.name):
                self.assertEqual(self.verdicts(scope, ["staging/mic-link.wav", "audio/offline-1.omiopus"]),
                                 {"staging/mic-link.wav": False, "audio/offline-1.omiopus": False})

    def test_neither_destructive_path_keeps_a_folder_or_suffix_list_of_its_own(self):
        lists = re.compile(r"[\"'](?:gated|staging|kept|clips|\.omiopus|\.wav|\.m4a)[\"']")
        found = {path.name: lists.findall(path.read_text(encoding="utf-8"))
                 for path in (CORE / "trash.py", CORE / "audio_store" / "guards.py")}
        self.assertEqual(found, {"trash.py": [], "guards.py": []})


if __name__ == "__main__":
    unittest.main()
