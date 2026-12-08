"""The path family of the real-home sweep (``tests._home_sweep``): the guard function,
``real_home_guard.refuse_real_home``, on generated spellings of protected and allowed paths.

Two worlds per seed: a scratch account (``pwd`` patched, everything made on disk, so the
filesystem can check the oracle's answer) and the true account (never written: only the
guard function, which creates nothing, ever sees it). The oracle is ``_home_sweep``'s.
"""
import os
import random
import unicodedata
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

try:
    from . import _home_sweep as hs
except ImportError:  # the child runs the sweep as a script, with this folder on its path
    import _home_sweep as hs

PATH_CASES = 500


def on_disk_inside(text, ids):
    """Containment as the filesystem sees it (inode walk up ``..``), None if absent."""
    try:
        here = os.stat(text)
        while (here.st_dev, here.st_ino) not in ids:
            text += "/.."
            up = os.stat(text)
            if (up.st_dev, up.st_ino) == (here.st_dev, here.st_ino):
                return False
            here = up
        return True
    except OSError:
        return None


class PathWorld:
    """One world of the path family. ``account`` is the account home the guard sees: a
    scratch one (``pwd`` patched, everything made on disk) or the true one (never written:
    only the guard function, which creates nothing, ever sees it)."""

    def __init__(self, root, account, scratch, rng):
        self.root, self.scratch = root, scratch
        self.firm = hs.firm_spelling_works(root)
        self.seams = (root / "s" / "Hogár" / "escuchito", root / "s" / "Docs" / "Escuchíto")
        fixed = (account.joinpath(*hs.APP_SUPPORT), account.joinpath(*hs.DOCUMENTS))
        for p in self.seams + (fixed if scratch else ()):
            for folder in (p / "sub", p.parent / (p.name + "-old"), p.parent / (p.name + "2")):
                folder.mkdir(parents=True, exist_ok=True)
        # The home seam is injected through a symlinked parent, so the guard must resolve
        # the protected side as well as the candidate; a scratch account is sometimes named
        # in its firmlink spelling, so the guard must fold that on the protected side too.
        (root / "alias").symlink_to(self.seams[0].parent)
        self.injected = (root / "alias" / "escuchito", self.seams[1])
        self.pw_dir = str(account)
        if scratch and self.firm and rng.random() < 0.5:
            self.pw_dir = hs.DATA + os.path.realpath(account)
        self.protected = self.injected + fixed
        (root / "ln").mkdir()
        self.links = []
        for i, p in enumerate(self.protected):
            (root / "ln" / f"to{i}").symlink_to(p)
            (root / "ln" / f"up{i}").symlink_to(p.parent)
            self.links.append((str(p), str(root / "ln" / f"to{i}"), str(root / "ln" / f"up{i}")))
        self.homes = (str(account), str(root / "otra"))
        self.cwds = tuple(os.path.realpath(d) for d in (root, root / "s", self.seams[0].parent))
        self.bases = ["~/" + "/".join(hs.APP_SUPPORT), "~/" + "/".join(hs.DOCUMENTS), str(root / "otra")]
        for p in self.protected:
            self.bases += [str(p), str(p / "sub"), str(p / "escuchito.sqlite3"), str(p.parent),
                           str(p.parent / (p.name + "-old")), str(p.parent / (p.name + "2") / "sub")]
        self.ids = {(s.st_dev, s.st_ino) for s in (os.stat(p) for p in self.protected if scratch)}
        # Row 10: the special spellings, and a hard link of each home's store (scratch only).
        self.special = scratch and all(os.path.lexists(p) for p in ("/.vol", "/.nofollow", "/.resolve"))
        self.file_ids = set()
        if scratch:
            (root / "hard").mkdir()
            for i, home in enumerate((self.seams[0], fixed[0])):
                (home / "escuchito.sqlite3").write_bytes(b"synthetic")
                os.link(home / "escuchito.sqlite3", root / "hard" / f"store{i}")
                st = os.stat(home / "escuchito.sqlite3")
                self.file_ids.add((st.st_dev, st.st_ino))
                self.bases.append(str(root / "hard" / f"store{i}"))
            self.ids |= self.file_ids


def _boundary(rng, text):
    return hs.pick(rng, [i for i, ch in enumerate(text) if ch == "/"] + [len(text)])


def _op_case(rng, s, c, w):
    parts = s.split("/")
    names = [i for i, p in enumerate(parts) if p not in ("", ".", "..", "~")]
    if names:
        i = hs.pick(rng, names)
        parts[i] = hs.pick(rng, (str.upper, str.lower, str.swapcase))(parts[i])
    return "/".join(parts)


def _op_insert(piece):
    def op(rng, s, c, w):
        at = _boundary(rng, s)
        return s[:at] + piece(rng) + s[at:]
    return op


def _op_link(rng, s, c, w):
    for target, to_folder, to_parent in rng.sample(w.links, len(w.links)):
        if s == target or s.startswith(target + "/"):
            return to_folder + s[len(target):]
        parent = os.path.dirname(target)
        if s.startswith(parent + "/"):
            return to_parent + s[len(parent):]
    return s


def _op_tilde(rng, s, c, w):
    home = c["home"]
    return "~" + s[len(home):] if s.startswith(home + "/") else s


def _op_relative(rng, s, c, w):
    if not s.startswith("/"):
        return s
    c["cwd"] = hs.pick(rng, w.cwds)
    return os.path.relpath(s, c["cwd"])


def _op_firmlink(rng, s, c, w):
    """The ``/System/Volumes/Data`` spelling (B6): the same folder, which ``resolve()``
    does not fold because a firmlink is not a symlink."""
    text = hs.expand(c, s)
    return hs.DATA + os.path.realpath(text) if w.firm and s.startswith(("/", "~")) else s


def _op_spelling(rng, s, c, w):
    """A spelling ``resolve()`` keeps as written (row 10): the whole path under
    ``/.nofollow`` or ``/.resolve/1``, or its deepest existing prefix as ``/.vol/<dev>/<ino>``.
    Made from the path with its links resolved, since ``/.nofollow`` refuses a link."""
    if not w.special:
        return s
    text = os.path.realpath(hs.expand(c, s))
    kind = hs.pick(rng, ("/.vol", "/.nofollow", "/.resolve/1"))
    if kind != "/.vol":
        return kind + text
    parts = text.split("/")
    for i in range(len(parts), 1, -1):
        try:
            st = os.stat("/".join(parts[:i]))
        except OSError:
            continue
        return f"/.vol/{st.st_dev}/{st.st_ino}" + "".join("/" + p for p in parts[i:])
    return s


def linked(text, file_ids):
    """True when ``text`` is a hard link of a protected home's file."""
    try:
        st = os.stat(text)
    except OSError:
        return False
    return (st.st_dev, st.st_ino) in file_ids


PATH_OPS = (_op_case, _op_link, _op_tilde, _op_relative,
            lambda rng, s, c, w: s + "/",
            lambda rng, s, c, w: unicodedata.normalize(hs.pick(rng, ("NFC", "NFD")), s),
            _op_insert(lambda rng: "/."), _op_insert(lambda rng: "/"),
            _op_insert(lambda rng: "/" + hs.pick(rng, ("zz", "sub", "Escuchito")) + "/.."),
            _op_firmlink, _op_spelling)


def path_family(ns, seed, root):
    """Every path case of one seed, both worlds: records of (want, got)."""
    records = []
    for scratch in (True, False):
        rng = random.Random(f"{seed}/path/{scratch}")
        world_root = root / f"path-{int(scratch)}"
        world_root.mkdir()
        account = world_root / "cuentá" if scratch else Path(ns.pwd.getpwuid(os.getuid()).pw_dir)
        w = PathWorld(world_root, account, scratch, rng)
        records += _path_cases(ns, seed, rng, w, scratch)
    return records


def _path_cases(ns, seed, rng, w, scratch):
    out = []
    guard = ns.guard
    patches = [mock.patch.multiple(ns.config, _DEFAULT_HOME=w.injected[0],
                                   _DEFAULT_TRANSCRIPTS=w.injected[1]),
               mock.patch.dict(os.environ)]
    entry = SimpleNamespace(pw_dir=w.pw_dir)
    cwd = os.getcwd()
    with patches[0], patches[1]:
        try:
            for n in range(PATH_CASES):
                c = {"home": hs.pick(rng, w.homes), "cwd": hs.pick(rng, w.cwds),
                     "version": hs.pick(rng, hs.VERSIONS), "frozen": hs.pick(rng, hs.FROZEN)}
                pwd_fails = scratch and rng.random() < 0.02
                s = hs.pick(rng, w.bases)
                for op in rng.sample(PATH_OPS, hs.pick(rng, (2, 3))):
                    s = op(rng, s, c, w)
                c["path"] = s
                os.environ["HOME"] = c["home"]
                os.chdir(c["cwd"])
                text = hs.expand(c, s)
                inside = (hs.within(hs.canon(text), [hs.canon(str(p)) for p in w.protected])
                          or linked(hs.landing(text), w.file_ids))
                disk = on_disk_inside(text, w.ids) if scratch else None
                want = {"refuse": (inside or pwd_fails) and not hs.released(c), "inside": inside,
                        "disk": disk}
                look = (mock.patch("pwd.getpwuid", side_effect=KeyError("uid")) if pwd_fails
                        else mock.patch("pwd.getpwuid", return_value=entry) if scratch
                        else nullcontext())
                with hs.release_as(ns.core, c["version"], c["frozen"]), look:
                    got = ("ok" if guard is None else
                           hs.outcome_of(lambda: guard.refuse_real_home(s, what="sweep path")))
                out.append({"id": f"path:{int(scratch)}:{n}", "family": "path",
                            "want": want, "got": got, "case": {**c, "pwd_fails": pwd_fails}})
        finally:
            os.chdir(cwd)
    return out


def right_path(want, got):
    """2 right, 0 wrong (a path case has no tolerated error)."""
    if want["disk"] is not None and want["disk"] != want["inside"]:
        return 0  # the oracle disagrees with the filesystem: a harness fault, never passed
    return 2 if got == ("refused" if want["refuse"] else "ok") else 0


FAMILIES = (path_family,)
SCORES = {"path": right_path}
