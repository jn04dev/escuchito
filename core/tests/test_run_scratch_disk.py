"""build/run_scratch.py: a place named by another spelling of the same folder on disk (FADV-1).

macOS reaches a folder through spellings whose resolved text is not its plain path:
``/.vol/<device>/<inode>``, ``/.nofollow/<path>`` and ``/.resolve/1/<path>``. A check that
compares resolved text only lets each of them reach V1's home or the shared model cache,
and, through the folder above one, a walk into a protected home. The launcher compares disk
identity too, in both directions: at or under a protected folder, and (for a root, before
its walk, and a link to a folder) holding one.

Every source that names a folder is run against each spelling of each place: each stand-in
protected folder (the injected defaults, V1's home, the shared cache under ``$HOME`` and
under the account's home), a folder under it and the folder above it (all refused), a
sibling beside it and a plain scratch folder (both pass). A listing outside the test's
folder, or of a protected folder, stops the test at once, so no check walks a real folder
even at a commit that would. Stand-ins as in ``test_run_scratch_sources``.
"""
import fcntl
import json
import os
import sqlite3
import contextlib
import unittest
from pathlib import Path
from unittest import mock

from tests.test_run_scratch import run_scratch
from tests.test_run_scratch_sources import EverySourceCase

SOURCES = ("ESCUCHITO_HOME", "ESCUCHITO_TRANSCRIPTS_DIR", "HF_HUB_CACHE", "--hf-cache", "saved transcripts_dir",
           "saved watch folder", "checked_output", "a link in the home")


def vol(path) -> str:
    info = os.stat(path)
    return f"/.vol/{info.st_dev}/{info.st_ino}"


FORMS = {"/.vol": vol, "/.nofollow": lambda path: f"/.nofollow{path}", "/.resolve/1": lambda path: f"/.resolve/1{path}"}


class Listed(Exception):
    """A check listed a folder it must not (not an ``OSError``, so nothing turns it into a refusal)."""


def identity(path):
    info = os.stat(path)
    return info.st_dev, info.st_ino


def up_chain(path) -> set:
    """The folder ``path`` lands on and every folder above it, as ``..`` reaches them from
    the path the kernel names for it (``/.resolve/2`` refuses ``..`` itself)."""
    chain, here = set(), os.fspath(path)
    with contextlib.suppress(OSError):
        fd = os.open(here, os.O_RDONLY)
        try:
            here = os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0])
        finally:
            os.close(fd)
    for _ in range(256):
        try:
            found = identity(here)
        except (OSError, ValueError):
            break
        if found in chain:
            break
        chain.add(found)
        here = here.rstrip("/") + "/.."
    return chain


class DiskCase(EverySourceCase):
    def setUp(self):
        super().setUp()
        self.scratch = self.tmp / "scratch"
        for folder in (self.home, self.transcripts, self.hf_copy, self.scratch / "fresh"):
            folder.mkdir(parents=True, exist_ok=True)
        self.inside = identity(self.tmp)
        self.guarded = {identity(p) for p in self.protected}
        recorded = os.scandir

        def scandir(path):
            chain = up_chain(path)
            if self.inside not in chain:
                raise Listed(f"listed {path}, outside the test's folder")
            if chain & self.guarded:
                raise Listed(f"listed {path}, a protected folder or one under it")
            return recorded(path)
        patch = mock.patch.object(os, "scandir", scandir)
        patch.start()
        self.addCleanup(patch.stop)

    def kinds(self):
        return {"default home": self.default_home, "default transcripts": self.default_transcripts,
                "V1 home": self.v1_home, "cache under $HOME": self.caches[0], "cache under the account": self.caches[1]}

    def places(self):
        """Each place, spelt each alternate way: (spelling, what it is), where what it is is
        "at", "under" or "above" a protected folder, "beside" one, or "scratch"."""
        table = {}
        for form, spell in FORMS.items():
            for kind, folder in self.kinds().items():
                table[f"{form} {kind}"] = (spell(folder), "at")
                table[f"{form} under {kind}"] = (spell(folder) + "/deeper", "under")
                table[f"{form} above {kind}"] = (spell(folder.parent), "above")
                table[f"{form} beside {kind}"] = (f"{spell(folder.parent)}/{folder.name}-scratch", "beside")
            table[f"{form} a scratch folder"] = (spell(self.scratch / "fresh"), "scratch")
        return table

    def expected(self, source, what):
        """Refused or not (a saved ``transcripts_dir`` that is not the scratch export folder
        always, ruling R29-7): at, under or above a protected folder is refused from every
        source, but for a link to the folder above one: the kernel follows no link to these
        spellings (only a path that starts with one), so such a link is never walked into,
        and, as any link that leads nowhere, is judged by the place its text names."""
        if source == "a link in the home" and what == "above":
            return False
        if source == "saved transcripts_dir":  # R29-7: only the scratch export folder passes
            return True
        return what in ("at", "under", "above")

    def run_source(self, source, folder):
        if source != "a link in the home":
            return super().run_source(source, folder)
        link = self.home / "link"
        link.symlink_to(folder)
        try:
            return run_scratch.scratch_env(self.env())
        finally:
            link.unlink()


class EverySourceEveryFormTest(DiskCase):
    def test_every_source_against_every_alternate_spelling(self):
        for place, (spelling, what) in self.places().items():
            for source in SOURCES:
                with self.subTest(source=source, place=place, spelling=spelling):
                    try:
                        self.run_source(source, spelling)
                        refused = False
                    except run_scratch.Refused:
                        refused = True
                    self.assertEqual(refused, self.expected(source, what))


class RootAboveByAnotherSpellingTest(DiskCase):
    """Row 28: a root above a protected folder, however it is spelt, is refused before its
    walk lists anything (``Listed`` would stop the test first)."""

    def test_a_home_above_v1s_home_by_its_inode_is_refused_before_its_walk(self):
        with self.assertRaises(run_scratch.Refused) as caught:
            run_scratch.scratch_env(self.env(ESCUCHITO_HOME=vol(self.v1_home.parent)))
        self.assertIn("holds", str(caught.exception))

    def test_the_refusal_names_the_root_as_given(self):
        """RG4-4: a root spelt with a climb is refused naming the value given, not
        ``resolve()``'s text (``/.vol/<dev>``, a path the user never gave)."""
        (self.default_home.parent / "sub").mkdir()
        given = vol(self.default_home.parent / "sub") + "/.."
        with self.assertRaises(run_scratch.Refused) as caught:
            run_scratch.scratch_env(self.env(ESCUCHITO_HOME=given))
        self.assertIn(f"ESCUCHITO_HOME: {given} holds", str(caught.exception))

    def test_a_cache_above_the_shared_cache_through_nofollow_is_refused_before_its_walk(self):
        with self.assertRaises(run_scratch.Refused):
            run_scratch.scratch_env(self.env(HF_HUB_CACHE="/.nofollow" + str(self.caches[1].parent.parent)))

    def test_the_data_volume_by_its_inode_is_refused_before_its_walk(self):
        """``/System/Volumes/Data`` is the disk's root by another identity (firmlinks): as a
        root it holds every home, so it is refused before anything is listed."""
        if not os.path.isdir("/System/Volumes/Data"):
            self.skipTest("no data volume mount on this machine")
        with self.assertRaises(run_scratch.Refused):
            run_scratch.checked_output("--out", vol("/System/Volumes/Data"))

    def test_the_root_by_its_inode_and_through_resolve_is_refused_before_its_walk(self):
        for spelling in (vol("/"), "/.resolve/1/", "/.nofollow/"):
            with self.subTest(spelling), self.assertRaises(run_scratch.Refused):
                run_scratch.checked_output("--out", spelling)


class ClimbingAndOtherFlagsTest(DiskCase):
    """Spellings beyond the three prefixes: a ``..`` that climbs out of a folder named by its
    inode (``resolve()`` takes it as text, so the given spelling is checked too), a bare
    ``/.resolve/1`` (unreadable itself, while names below it resolve from ``/``), and the
    other ``/.resolve/<n>`` flags (``/.resolve/2`` refuses ``..``)."""

    def refused(self, spelling):
        for source in ("ESCUCHITO_TRANSCRIPTS_DIR", "checked_output", "saved watch folder"):
            with self.subTest(spelling=spelling, source=source), self.assertRaises(run_scratch.Refused):
                self.run_source(source, spelling)

    def test_a_climb_out_of_a_folder_named_by_its_inode_is_refused(self):
        (self.v1_home / "sub").mkdir()
        self.refused(vol(self.v1_home / "sub") + "/..")  # V1's home
        self.refused(vol(self.v1_home) + "/..")  # the folder above it
        self.refused(vol(self.caches[1] / "models--x") + "/../models--x")  # in the cache

    def test_a_bare_resolve_prefix_is_refused(self):
        for spelling in ("/.resolve/1", "/.resolve/1/", "/.resolve/2/", "/.nofollow"):
            self.refused(spelling)

    def test_a_link_to_a_climbing_spelling_is_judged_by_its_target(self):
        """The kernel follows no link to these spellings, and ``resolve()`` reads its ``..`` as
        text; the link is still judged by the place its target names, as any link is."""
        for folder in (self.default_home / "logs", self.v1_home / "sub", self.caches[1] / "models--x"):
            folder.mkdir(exist_ok=True)
            link = self.scratch / f"to-{folder.parent.name}"
            link.symlink_to(vol(folder) + "/../deeper")
            self.refused(str(link))
            with self.subTest(frame="a link in the home"), self.assertRaises(run_scratch.Refused):
                self.run_source("a link in the home", vol(folder) + "/../deeper")

    def test_a_missing_root_that_would_hold_a_missing_protected_folder_is_refused(self):
        """A root the kernel cannot reach yet, spelt from an existing folder's inode, that holds
        a protected path that does not exist yet either (the stand-in protected folders here
        are made beside it, so this one is moved out of the way first)."""
        missing = self.tmp / "Gone"
        with mock.patch.object(run_scratch.supervisor, "_V1_HOME", missing / "V1Home"):
            for spelling in (vol(self.tmp) + "/Gone", f"/.nofollow{missing}"):
                with self.subTest(spelling), self.assertRaises(run_scratch.Refused):
                    run_scratch.checked_output("--out", spelling)

    def test_other_resolve_flags_are_compared_on_disk(self):
        (self.v1_home / "sub").mkdir()
        for flag in ("0", "2", "3", "4"):
            self.refused(f"/.resolve/{flag}{self.v1_home / 'sub'}")
            self.refused(f"/.resolve/{flag}{self.caches[0] / 'models--x'}")
            self.refused(f"/.resolve/{flag}{self.default_home.parent}")
            with self.subTest(flag=flag, place="a scratch folder"):
                run_scratch.checked_output("--out", f"/.resolve/{flag}{self.scratch / 'fresh'}")


class StoreRowsByAnotherSpellingTest(DiskCase):
    """Row 13: a ``transcript_path`` row is judged where it lands on disk."""

    def rows(self, *paths):
        with contextlib.closing(sqlite3.connect(self.home / "escuchito.sqlite3")) as conn, conn:
            conn.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY, transcript_path TEXT)")
            conn.executemany("INSERT INTO sessions (transcript_path) VALUES (?)", [(p,) for p in paths])

    def test_a_row_in_v1s_home_or_the_cache_by_another_spelling_is_refused(self):
        for form, spell in FORMS.items():
            for folder in (self.v1_home, self.caches[1], self.default_transcripts):
                with self.subTest(form=form, folder=str(folder)):
                    (self.home / "escuchito.sqlite3").unlink(missing_ok=True)
                    self.rows(spell(folder) + "/t.md")
                    with self.assertRaises(run_scratch.Refused):
                        run_scratch.scratch_env(self.env())

    def test_a_row_in_the_home_or_the_export_folder_by_another_spelling_passes(self):
        (self.transcripts / "t.md").write_text("synthetic")
        for form, spell in FORMS.items():
            with self.subTest(form=form):
                (self.home / "escuchito.sqlite3").unlink(missing_ok=True)
                self.rows(spell(self.home) + "/t.md", spell(self.transcripts) + "/2026/t.md",
                          *([] if form == "/.vol" else [spell(self.transcripts / "t.md")]))
                run_scratch.scratch_env(self.env())

    def test_a_row_naming_a_home_or_export_file_by_its_own_inode_is_refused(self):
        """``/.vol/<dev>/<ino of the file>``: the folder the rename writes in is ``/.vol/<dev>``, in
        no bound (RG7-1; the core's rename cannot make a name there either), so it fails closed."""
        for folder in (self.home, self.transcripts):
            with self.subTest(str(folder)):
                (folder / "t.md").write_text("synthetic")
                (self.home / "escuchito.sqlite3").unlink(missing_ok=True)
                self.rows(vol(folder / "t.md"))
                with self.assertRaises(run_scratch.Refused):
                    run_scratch.scratch_env(self.env())

    def test_a_row_naming_a_file_in_v1s_home_by_its_inode_is_refused(self):
        (self.v1_home / "t.md").write_text("synthetic")
        self.rows(vol(self.v1_home / "t.md"))
        with self.assertRaises(run_scratch.Refused):
            run_scratch.scratch_env(self.env())


class OutputFileByAnotherSpellingTest(DiskCase):
    def test_a_file_in_v1s_home_or_the_cache_by_its_inode_is_refused_as_an_output(self):
        """Refused because it lies there (RG4-5), placed by the folder the kernel names for the
        file, not because the folders above it cannot be reached."""
        for folder, reason in ((self.v1_home, "lies under V1's home"), (self.caches[0], "lies under the shared model cache")):
            (folder / "f.wav").write_text("synthetic")
            with self.subTest(str(folder)), self.assertRaises(run_scratch.Refused) as caught:
                run_scratch.checked_output("--fixture-out", vol(folder / "f.wav"), risk=run_scratch.REPLACED)
            self.assertIn(reason, str(caught.exception))


class SavedSettingsByAnotherSpellingTest(DiskCase):
    def test_a_saved_watch_folder_in_v1s_home_by_its_inode_is_refused(self):
        (self.home / "settings.json").write_text(json.dumps({"watch_folders": [vol(self.v1_home)]}))
        with self.assertRaises(run_scratch.Refused) as caught:
            run_scratch.scratch_env(self.env())
        self.assertIn("V1", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
