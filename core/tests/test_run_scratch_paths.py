"""build/run_scratch.py: a generated sweep of path spellings from every frame (FADV-1, R29-7, D).

Each case takes a place (a stand-in protected folder, a folder under it, the folder above it,
a sibling beside it, a scratch folder, the test's own folder) and spells it with a chain of
two or three pieces of the launcher's vocabulary: an alternate prefix (``/.vol/<dev>/<ino>``,
the same of a folder inside it then ``..``, ``/.nofollow``, ``/.resolve/1``), ``zz/..``, ``.``, a doubled or a trailing separator, a
symlink to the spelling so far, a child name, any ``str.isspace()`` character or ``\\r\\n``
in a name (another name, so another place), a NUL, and, for a store row, its own last name a
link (``row link``, made where the kernel takes the row as given: RG5-1's symlink, to a home
file, an export file, a V1 file or nowhere, or RG6-1's hard link, a second name of a V1 file,
an export file or a scratch file; or RG7-1's ``own inode``, a plain file made there and the row
spelt ``/.vol/<dev>/<ino of that file>``, whose folder is ``/.vol/<dev>``; the row then ending
in nothing, ``/``, ``/.`` or ``//``, which the core's ``Path(row)`` drops). Three pieces are
RG4-1's forms, a climb the kernel takes elsewhere than the text:
``/.vol/<dev>/<ino of Q/qa/qb/qc>/../../..<place>`` and the same through a relative link in
``qc`` (``resolve()`` takes their ``..`` as text, so its text is the place while the kernel
goes to ``Q<place>``), and ``Q/zz/../..<to the place>``
with ``zz`` missing (``mkdir(parents=True)`` would make ``zz`` in ``Q``). Q is a folder no walk
lists (``up``, its links would otherwise be met) or a protected stand-in. The spelling then arrives in one
frame: an environment variable, a flag (``--hf-cache``, ``checked_output``'s ``--out``), a
saved setting (``transcripts_dir``, a watch folder), a link in the home's walk, or a store's
``transcript_path`` row.

THE ORACLE, written from the places, never from the launcher. A spelling names the place
its text resolves to (``resolve()``'s) and the place the kernel reaches as given: missing
names below the deepest existing folder, a ``..`` after one applied as text (as the guard's
``_landing`` does), and a link the kernel does not follow a missing name. A NUL is refused.
An allow check judges only the kernel's place as given: a row is refused when it is a link
(the core's rename names the new file beside it, RG5-1), when it has a second name (the kernel
names either for it, RG6-1), when it names a file by that file's own inode (the folder the
rename writes in, ``/.vol/<dev>``, lies in neither, RG7-1) or when it is not in the home or the
export folder; a saved ``transcripts_dir`` when it is not the scratch export folder (R29-7), or
when a ``..`` follows a missing name. Otherwise (a refusal, which matches by any spelling) a
spelling is refused when its text's place, or the kernel's place for it or for a link's
target, is, lies under or holds a protected folder (compared by path parts, case and Unicode
folded, as APFS compares names). Two kernel facts shape it, measured on
macOS 27: no link whose target starts with one of the prefixes, or passes through a missing
name before ``..``, is ever followed; and a prefix is put only in front of a path with no
link in it (after ``/.nofollow`` or ``/.resolve/1`` the kernel follows no link, so such a
path names no place), except the ``/.vol link up`` piece, whose link ``u<n>`` the kernel
follows from the inode (``/.vol/<dev>/<ino of qc>/u<n>``, judged by the kernel's place), and
a store row's ``row link`` (either kind, or ``own inode``), refused whatever spelling leads to
it. So a link in the walk is judged by the place its target names, and holds a protected
folder only when the kernel follows it into that place.

Pinned seeds and a fresh one, printed; each wrong case is printed with its seed. A listing
outside the test's folder, or of a protected folder, is a wrong case (``Listed``).
"""
import contextlib
import json
import os
import random
import sqlite3
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

from tests.test_run_scratch import LauncherCase, run_scratch

SEEDS = (0, 1, 2)
CASES = 300
SPACES = [chr(c) for c in range(0x110000) if chr(c).isspace()] + ["\r\n"]
FRAMES = ("ESCUCHITO_HOME", "ESCUCHITO_TRANSCRIPTS_DIR", "HF_HUB_CACHE", "--hf-cache", "saved transcripts_dir",
          "saved watch folder", "checked_output", "a link in the home", "a store row")
PREFIXES = ("/.vol", "/.vol climb", "/.nofollow", "/.resolve/1")
UPS = ("/.vol up", "/.vol link up", "missing climb")  # RG4-1's three forms
PIECES = (*PREFIXES, *UPS, "..", ".", "//", "trailing /", "symlink", "child", "space", "NUL", "row link")
ROW_LINKS = ("a home file", "an export file", "a V1 file", "nowhere",  # what a store row's own link names (RG5-1)
             "hard: a V1 file", "hard: an export file", "hard: a scratch file",  # or a second name of (RG6-1)
             "own inode")  # or a plain file there, the row then spelt by its inode, its folder ``/.vol/<dev>`` (RG7-1)
ROW_TAILS = ("", "/", "/.", "//")  # after it: ``Path(row)``, as the core takes the row, drops each


class Listed(Exception):
    """A check listed a folder it must not (not an ``OSError``, so nothing turns it into a refusal)."""


def fold(path) -> list:
    return [unicodedata.normalize("NFD", unicodedata.normalize("NFD", part).casefold()) for part in Path(path).parts]


def under(path, folder) -> bool:
    mine, theirs = fold(path), fold(folder)
    return mine[:len(theirs)] == theirs


def _identity(path):
    info = os.stat(path)
    return info.st_dev, info.st_ino


class Spelling:
    """A spelling being built: its text, the place it names, and how it may be read."""

    def __init__(self, place: Path):
        self.place, self.text, self.nul = place, str(place), False
        self.given, self.climbs = place, False  # where the kernel goes as given; a ``..`` after a missing name
        self.named = [place]  # the places a refusal counts: the text's, and the kernel's for a link's target
        self.prefixed, self.linked, self.followed, self.fixed = False, False, True, 0
        self.row_link, self.tail, self.row_linked = None, "", False  # a store row that is a link (RG5-1, RG6-1)
        # or that names a file by its own inode (RG7-1)


class PathSweepCase(LauncherCase):
    def setUp(self):
        super().setUp()
        self.account, home_var = self.tmp / "account", self.tmp / "homevar"
        for patch in (mock.patch.dict(os.environ, {"HOME": str(home_var)}),
                      mock.patch.object(run_scratch, "_account", lambda: self.account)):
            patch.start()
            self.addCleanup(patch.stop)
        self.caches = [base / ".cache" / "huggingface" / "hub" for base in (home_var, self.account)]
        self.protected = [self.default_home, self.default_transcripts, self.v1_home, *self.caches]
        for folder in (*self.protected, self.default_home / "logs", self.default_transcripts / "inbox", self.v1_home / "sub",
                       *(cache / "models--x" for cache in self.caches), self.home, self.transcripts, self.hf_copy,
                       self.tmp / "scratch" / "fresh", self.tmp / "links"):
            folder.mkdir(parents=True, exist_ok=True)
        self.ups = [self.tmp / "up", self.v1_home, self.default_home, self.caches[1]]  # no walk lists tmp/up
        for folder in self.ups:
            (folder / "qa" / "qb" / "qc").mkdir(parents=True, exist_ok=True)
        self.links = 0
        inside, guarded, recorded = _identity(self.tmp), {_identity(p) for p in self.protected}, os.scandir

        def scandir(path):
            chain, here = set(), os.fspath(path)
            for _ in range(256):
                try:
                    found = _identity(here)
                except (OSError, ValueError):
                    break
                if found in chain:
                    break
                chain.add(found)
                here = here.rstrip("/") + "/.."
            if inside not in chain or chain & guarded:
                raise Listed(f"listed {path}")
            return recorded(path)
        patch = mock.patch.object(os, "scandir", scandir)
        patch.start()
        self.addCleanup(patch.stop)

    def places(self) -> list:
        out = [self.tmp, self.tmp / "scratch", self.home, self.transcripts, self.hf_copy,
               self.tmp / "scratch" / "fresh", self.default_home / "logs"]
        for folder in self.protected:
            out += [folder, folder / "deeper", folder.parent, folder.parent / f"{folder.name}-scratch"]
        return out + [self.transcripts, self.home, self.transcripts / "2026"] * 4  # the allow checks' own folders

    # The pieces. Each returns False when it does not apply to the spelling so far.
    def piece(self, rng, name, s: Spelling) -> bool:
        if name in PREFIXES:
            if s.prefixed or s.linked or s.nul or s.text != str(s.place):
                return False
            if name.startswith("/.vol"):
                base = s.place
                while not base.is_dir():
                    base = base.parent
                info, climb = os.stat(base), ""
                if name == "/.vol climb":  # the inode of a folder in it, then ``..``
                    inner = sorted(p for p in base.iterdir() if p.is_dir() and not p.is_symlink())
                    if not inner:
                        return False
                    info, climb = os.stat(rng.choice(inner)), "/.."
                s.fixed = len(f"/.vol/{info.st_dev}/{info.st_ino}{climb}")
                s.text = f"/.vol/{info.st_dev}/{info.st_ino}{climb}" + s.text[len(str(base)):]
            else:
                s.text = name + s.text
                s.fixed = len(name) + len(str(self.tmp))
            s.prefixed, s.followed = True, False
        elif name in UPS:
            if s.prefixed or s.linked or s.nul or s.text != str(s.place):
                return False
            up = rng.choice(self.ups)
            inner = up / "qa" / "qb" / "qc"
            info = os.stat(inner)
            if name == "missing climb":
                head = f"{up}/zz" + "/.." * (len(up.relative_to(self.tmp).parts) + 1)
                s.text, s.climbs = head + str(s.place)[len(str(self.tmp)):], True
            elif name == "/.vol up":
                head = f"/.vol/{info.st_dev}/{info.st_ino}/../../.."
                s.text, s.given = head + str(s.place), up.joinpath(*s.place.parts[1:])
            else:
                self.links += 1
                link = inner / f"u{self.links}"
                link.symlink_to("../../.." + str(s.place))
                s.text = head = f"/.vol/{info.st_dev}/{info.st_ino}/{link.name}"
                s.given = up.joinpath(*s.place.parts[1:]) if os.path.exists(link) else link
            s.fixed, s.prefixed, s.followed, s.named = len(head), True, False, [s.place, s.given]
        elif name in ("child", "space"):
            if s.text != str(s.place) or s.nul:
                return False
            parts = list(s.place.relative_to(self.tmp).parts) or [""]
            if name == "child":
                s.place = s.place / "made"
            else:
                i = rng.randrange(len(parts))
                at = rng.randrange(len(parts[i]) + 1)
                parts[i] = parts[i][:at] + rng.choice(SPACES) + parts[i][at:]
                s.place = self.tmp.joinpath(*parts)
            s.text, s.given, s.named = str(s.place), s.place, [s.place]
        elif name == "symlink":
            if s.nul:
                return False
            self.links += 1
            link = self.tmp / "links" / f"l{self.links}"
            link.symlink_to(s.text)
            s.text, s.linked, s.fixed = str(link), True, 0
            s.given = s.given if os.path.exists(link) else link  # a link the kernel cannot follow is a name
        elif name == "NUL":
            at = rng.randrange(1, len(s.text) + 1)
            s.text, s.nul = s.text[:at] + "\0" + s.text[at:], True
        elif name == "trailing /":
            s.text += "/"
        elif name == "row link":  # a store row only: its last name a link (planted by ``outcome``)
            s.row_link, s.tail = rng.choice(ROW_LINKS), rng.choice(ROW_TAILS)
        else:  # "..", "." or "//": inside the part after the prefix's own names
            start = s.fixed or len(str(self.tmp))
            cuts = [i for i, c in enumerate(s.text) if c == "/" and i >= start] or [len(s.text)]
            at = rng.choice(cuts)
            s.text = s.text[:at] + {"..": "/zz/..", ".": "/.", "//": "/"}[name] + s.text[at:]
            s.followed = s.followed and name != ".."  # the kernel stops at the missing zz
            s.climbs = s.climbs or name == ".."
        return True

    def spell(self, rng) -> Spelling:
        s = Spelling(rng.choice(self.places()))
        wanted = [rng.choice(PIECES) for _ in range(rng.choice((2, 3)))]
        order = {"child": 0, "space": 0, **{p: 1 for p in (*PREFIXES, *UPS)}, "NUL": 3}
        for name in sorted(wanted, key=lambda n: order.get(n, 2)):
            self.piece(rng, name, s)
        return s

    def expected(self, frame, s: Spelling) -> bool:
        if s.nul:
            return True
        if frame == "a store row":  # an allow: no link, second name or own inode; where the kernel goes as given
            return s.row_linked or not (under(s.given, self.home) or under(s.given, self.transcripts))
        if frame == "saved transcripts_dir":  # R29-7, an allow: the kernel takes it to the export folder
            return s.climbs or fold(s.given) != fold(self.transcripts)
        if any(under(place, p) for place in s.named for p in self.protected):
            return True
        holds = any(under(p, place) for place in s.named for p in self.protected)
        if frame == "a link in the home":
            return holds and s.followed
        return holds

    def outcome(self, frame, s: Spelling) -> str:
        env = self.env()
        settings, link, store = self.home / "settings.json", self.home / "link", self.home / "escuchito.sqlite3"
        planted = []
        try:
            if frame in ("ESCUCHITO_HOME", "ESCUCHITO_TRANSCRIPTS_DIR", "HF_HUB_CACHE"):
                run_scratch.scratch_env({**env, frame: s.text})
            elif frame == "--hf-cache":
                env.pop("HF_HUB_CACHE")
                run_scratch.scratch_env(env, hf_cache=s.text)
            elif frame == "checked_output":
                run_scratch.checked_output("--out", s.text)
            else:
                if frame == "a link in the home":
                    link.symlink_to(s.text)
                elif frame == "a store row":
                    with contextlib.closing(sqlite3.connect(store)) as conn, conn:
                        conn.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY, transcript_path TEXT)")
                        row = s.text.rstrip("/") + "/t.md"
                        if s.row_link and not s.nul:
                            s.row_linked, planted = self.plant(row, s.row_link)
                            if s.row_linked and s.row_link == "own inode":
                                info = os.stat(row)
                                row = f"/.vol/{info.st_dev}/{info.st_ino}"
                        conn.execute("INSERT INTO sessions (transcript_path) VALUES (?)", (row + s.tail,))
                else:
                    key = "transcripts_dir" if frame == "saved transcripts_dir" else "watch_folders"
                    settings.write_text(json.dumps({key: s.text if key == "transcripts_dir" else [s.text]}))
                run_scratch.scratch_env(env)
            return "accepted"
        except run_scratch.Refused:
            return "refused"
        except Exception as exc:  # noqa: BLE001 - any other end (a traceback, a listing) is wrong
            return f"crashed ({type(exc).__name__}: {exc})"
        finally:
            for made in (settings, link, store, *planted):
                if made.is_symlink() or made.exists():
                    made.unlink()

    def plant(self, row: str, names: str) -> tuple:
        """A link at ``row`` (made where the kernel takes it as given) to what ``names`` names, a
        hard one for ``hard: ``, or a plain file for ``own inode``: whether the kernel made it,
        and the files made, to remove."""
        if names == "own inode":
            try:
                Path(row).write_text("t")
            except OSError:
                return False, []
            return True, [Path(row)]
        hard, names = names.startswith("hard: "), names.removeprefix("hard: ")
        target = {"a home file": self.home / "linked.md", "an export file": self.transcripts / "linked.md",
                  "a V1 file": self.v1_home / "sub" / "linked.md", "nowhere": self.home / "gone.md",
                  "a scratch file": self.tmp / "scratch" / "fresh" / "linked.md"}[names]
        made = [] if names == "nowhere" else [target]
        for file in made:
            file.write_text("t")
        try:
            (os.link if hard else os.symlink)(target, row)
        except OSError:
            return False, made
        return True, [Path(row), *made]

    def case(self, rng) -> tuple:
        """One generated case: ``(frame, spelling, want, got)``. The outcome comes first: it plants
        a store row's own link, and the oracle counts the link only if the kernel made it."""
        s = self.spell(rng)
        frame = rng.choice([f for f in FRAMES if not (s.nul and f == "a link in the home")])
        got = self.outcome(frame, s)
        return frame, s, "refused" if self.expected(frame, s) else "accepted", got

    def sweep(self, seed) -> tuple:
        rng, wrong, count = random.Random(seed), [], 0
        for _ in range(CASES):
            frame, s, want, got = self.case(rng)
            count += 1
            if got != want:
                row = f", row link to {s.row_link}{' (made)' if s.row_linked else ''}, tail {s.tail!r}" if s.row_link else ""
                wrong.append(f"seed {seed}: {frame} {s.text!r} (place {str(s.place)!r}{row}): want {want}, got {got}")
        return count, wrong


class PathSweepTest(PathSweepCase):
    def test_a_generated_sweep_of_path_spellings_from_every_frame(self):
        fresh = random.SystemRandom().randrange(2 ** 32)
        print(f"path sweep seeds {SEEDS} and fresh {fresh}")
        wrong, total = [], 0
        for seed in (*SEEDS, fresh):
            count, found = self.sweep(seed)
            total += count
            wrong += found
            print(f"path sweep seed {seed}: cases {count} wrong {len(found)}")
        for line in wrong:
            print(line)
        print(f"path sweep total: cases {total} wrong {len(wrong)}")
        self.assertEqual(wrong, [])


if __name__ == "__main__":
    unittest.main()
