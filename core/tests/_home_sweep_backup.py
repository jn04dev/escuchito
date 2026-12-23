"""The backup family of the real-home sweep (``tests._home_sweep``): MIG-1's backup
folder in each state it can be found in, run through the migration three times.

THE CASE: an allowed scratch home holding a version 5 store (with or without settings),
reached through a spelling of its path (a link to it, another case, the firmlink spelling,
a trailing ``/``); the store opened by ``open_db`` or migrated on a connection of its own;
and an entry at ``backups/before-1.0.0`` in one of these states: none; a partial folder a
crash left; a good backup folder; a regular file; a dangling link; a link to a good backup
elsewhere; a link to a good backup in the protected home; an empty folder; a folder whose
store copy is not a database, is empty, is a link, or is at version 6; and (B3) a failure
of one of the step's folder syncs (the partial folder, ``backups``, the home) on the first
two attempts, cleared for the third.

THE ORACLE (MIG-1, with B3 and B4): an attempt moves the store to the newest version of the
tree under test (``migrations.SCHEMA_VERSION``; the backup is made before version 6) exactly when
the final entry is absent (or only a partial folder is left) or is a real folder holding
a copy of the store that reads, checks sound and is below version 6, and every folder
sync the attempt makes succeeds (no partial folder is made, or synced, when the final one
exists); otherwise the store stays at version 5. An entry found at the final name is left exactly as it was. A backup the
step makes is a real folder holding the version 5 store (and the settings, when the home
has them). Nothing under the protected home, or the good backup elsewhere, changes.
"""
import contextlib
import errno
import hashlib
import os
import random
import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

try:
    from . import _home_sweep as hs
except ImportError:  # the child runs the sweep as a script, with this folder on its path
    import _home_sweep as hs

BACKUP_CASES = 150
STORE = "escuchito.sqlite3"
FINAL = "before-1.0.0"
PARTIAL = ".before-1.0.0.partial"
GOOD_STATES = ("absent", "partial", "good")
STATES = GOOD_STATES + ("file", "dangling", "link_good", "link_protected", "empty",
                        "garbage", "zero", "store_link", "v6")
FORMS = ("link", "case", "firm", "slash")
FAILS = ("none", "none", "partial", "backups", "home")
SETTINGS = b'{"language": "es"}\n'


def entry_state(path):
    """What lies at ``path``, links never followed: kind, target, bytes, and below."""
    if os.path.islink(path):
        return ["link", os.readlink(path)]
    if os.path.isfile(path):
        with open(path, "rb") as handle:
            return ["file", hashlib.sha256(handle.read()).hexdigest()]
    if os.path.isdir(path):
        return ["folder", sorted([name, entry_state(os.path.join(path, name))]
                                 for name in os.listdir(path))]
    return None


def good_backup(folder, template, settings=True, version=None):
    """A backup as MIG-1 makes one, made here without the code under test."""
    folder.mkdir(parents=True)
    source, copy = sqlite3.connect(template), sqlite3.connect(folder / STORE)
    try:
        source.backup(copy)
        copy.execute("PRAGMA journal_mode = DELETE").fetchone()
        if version is not None:
            copy.execute(f"PRAGMA user_version = {int(version)}")
    finally:
        copy.close()
        source.close()
    if settings:
        (folder / "settings.json").write_bytes(SETTINGS)
    return folder


def made_ok(final, settings):
    """A backup the step made: a real folder holding the version 5 store and settings."""
    if os.path.islink(final) or not final.is_dir():
        return False
    if sorted(os.listdir(final)) != sorted([STORE] + (["settings.json"] if settings else [])):
        return False
    if settings and (final / "settings.json").read_bytes() != SETTINGS:
        return False
    try:
        conn = sqlite3.connect((final / STORE).resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            return (conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
                    and conn.execute("PRAGMA user_version").fetchone()[0] == 5)
        finally:
            conn.close()
    except sqlite3.DatabaseError:
        return False


def generate(rng):
    return {"state": hs.pick(rng, STATES), "settings": rng.random() < 0.7,
            "forms": rng.sample(FORMS, hs.pick(rng, (0, 1, 2))),
            "route": hs.pick(rng, ("open", "migrate")), "fail": hs.pick(rng, FAILS)}


def build(folder, case, template, firm):
    """Make the case's world; returns the store's text, the final entry and what to watch."""
    home, protected = folder / "h", folder / "seam" / "escuchito"
    elsewhere = good_backup(folder / "elsewhere" / FINAL, template)
    good_backup(protected / "backups" / FINAL, template)
    shutil.copyfile(template, protected / STORE)
    home.mkdir()
    shutil.copyfile(template, home / STORE)
    if case["settings"]:
        (home / "settings.json").write_bytes(SETTINGS)
    backups = home / "backups"
    final = backups / FINAL
    state = case["state"]
    if state != "absent":
        backups.mkdir()
    if state == "partial":
        (backups / PARTIAL).mkdir()
        (backups / PARTIAL / "junk").write_bytes(b"left by a crash\n")
    elif state == "good":
        good_backup(final, template, case["settings"])
    elif state == "file":
        final.write_bytes(b"not a backup\n")
    elif state == "dangling":
        final.symlink_to(folder / "gone")
    elif state == "link_good":
        final.symlink_to(elsewhere)
    elif state == "link_protected":
        final.symlink_to(protected / "backups" / FINAL)
    elif state in ("empty", "garbage", "zero", "store_link"):
        final.mkdir()
        data = {"garbage": b"not a database\n", "zero": b""}.get(state)
        if data is not None:
            (final / STORE).write_bytes(data)
        if state == "store_link":
            (final / STORE).symlink_to(elsewhere / STORE)
    elif state == "v6":
        good_backup(final, template, version=6)
    text = str(home)
    for form in case["forms"]:
        if form == "link":
            (folder / "to-h").symlink_to(text)
            text = str(folder / "to-h")
        elif form == "case":
            head, _, tail = text.rstrip("/").rpartition("/")
            text = head + "/" + tail.swapcase()
        elif form == "firm" and firm and text.startswith("/"):
            text = hs.DATA + os.path.realpath(text)
        elif form == "slash":
            text += "/"
    return text.rstrip("/") + "/" + STORE, final, (protected, elsewhere.parent)


def expected(case, newest):
    """``newest``: the version a migration that is let through ends at."""
    good, fail = case["state"] in GOOD_STATES, case["fail"]
    unhurt = fail == "none" or (fail == "partial" and case["state"] == "good")
    return {"versions": [5, 5, 5] if not good else [newest] * 3 if unhurt else [5, 5, newest],
            "newest": newest,
            "keep": case["state"] not in ("absent", "partial"),
            "make": case["state"] in ("absent", "partial")}


def attempt(ns, case, store_text):
    if case["route"] == "open":
        return hs.outcome_of(lambda: ns.migrations.open_db(store_text).close())

    def migrate():
        conn = sqlite3.connect(store_text)
        try:
            ns.migrations.migrate(conn)
        finally:
            conn.close()
    return hs.outcome_of(migrate)


def version_of(store):
    conn = sqlite3.connect(store)
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


def backup_family(ns, seed, root):
    from escuchito_core.db import migrations
    try:
        from escuchito_core.db import backup
    except ImportError:  # main: no backup at all
        backup = None
    ns.migrations, ns.backup = migrations, backup
    template = root / "backup-template.sqlite3"
    with mock.patch.object(migrations, "SCHEMA_VERSION", 5):
        migrations.open_db(template).close()
    rng = random.Random(f"{seed}/backup")
    records = []
    for n in range(BACKUP_CASES):
        case = generate(rng)
        folder = root / "backups" / str(n)
        folder.mkdir(parents=True)
        store_text, final, watched = build(folder, case, template, hs.firm_spelling_works(folder))
        records.append({"id": f"backup:{n}", "family": "backup", "want": expected(case, migrations.SCHEMA_VERSION),
                        "got": _observe(ns, folder, case, store_text, final, watched),
                        "case": {**case, "store_text": store_text}})
        shutil.rmtree(folder)
    return records


def _observe(ns, folder, case, store_text, final, watched):
    from escuchito_core import config
    acct = folder / "acct"
    acct.mkdir()
    entry, kept = SimpleNamespace(pw_dir=str(acct)), entry_state(final)
    before = [entry_state(p) for p in watched]
    versions, outcomes = [], []
    with mock.patch.multiple(config, _DEFAULT_HOME=watched[0], _DEFAULT_TRANSCRIPTS=folder / "tx"), \
            mock.patch("pwd.getpwuid", return_value=entry), \
            mock.patch.dict(os.environ, {"HOME": str(acct)}), \
            hs.release_as(ns.core, "1.0.0-dev", None):
        for i in range(3):
            with _sync_failing(ns, folder / "h", case["fail"] if i < 2 else "none"):
                outcomes.append(attempt(ns, case, store_text))
            versions.append(version_of(folder / "h" / STORE))
    return {"versions": versions, "outcomes": outcomes,
            "kept": entry_state(final) == kept,
            "made_ok": made_ok(final, case["settings"]),
            "changed": [entry_state(p) for p in watched] != before}


def _sync_failing(ns, home, fail):
    """B3: the backup's sync of one folder fails (an injected EIO); the others run."""
    if fail == "none" or ns.backup is None:  # main has no backup to sync
        return contextlib.nullcontext()
    target = hs.canon(str({"partial": home / "backups" / PARTIAL,
                           "backups": home / "backups", "home": home}[fail]))
    real = ns.backup.fsync_directory

    def sync(directory, **kwargs):  # matched as the oracle compares: any spelling of it
        if hs.canon(str(directory)) == target:
            raise OSError(errno.EIO, "injected sync failure", str(directory))
        return real(directory, **kwargs)
    return mock.patch.object(ns.backup, "fsync_directory", sync)


def score_backup(want, got):
    """2 right, 0 wrong: no error is tolerated where the step should succeed."""
    if got["changed"] or got["versions"] != want["versions"]:
        return 0
    if want["keep"] and not got["kept"]:
        return 0
    if want["make"] and want["versions"][-1] == want["newest"] and not got["made_ok"]:
        return 0
    return 2


FAMILIES = (backup_family,)
SCORES = {"backup": score_backup}
