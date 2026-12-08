"""The route family of the real-home sweep (``tests._home_sweep``): Appendix D's routes,
run on generated homes, judged by what they write.

THE WORLD, one per case under the case's own folder: two protected homes (the injected
default and the fixed real default under a scratch account, which ``pwd`` names) and two
protected transcripts folders, each home filled as a real one is (a version 5 store,
``settings.json`` and every folder the core writes into); an allowed scratch home ``h``; an
allowed outside home ``x`` and a neighbour beside the injected home, filled the same way.

THE VOCABULARY, combined in chains of two and three: a link at one to three of ``h``'s
entries (each write destination B1 names, and the other entries the core writes through)
to a protected home's entry, to the home itself, to that entry's firmlink spelling, to a
missing name there, or to an allowed home; in one in two ``open`` cases on ``h`` whose
links name none of the store's side files, a link at one of them (``-wal``, ``-shm`` or
``-journal``, which SQLite opens beside the store) drawn the same way; after the drawn
cases, ``open`` and ``migrate`` cases on ``h`` whose existing store is not at version 5 (a
zero-byte file, or stamped at 6 or 7), from a stream of their own; the home spelled
with a trailing ``/``, a ``.``, another case, through a link to it or to its parent,
through ``~`` or in its firmlink spelling; the transcripts folder allowed, protected or unset; ``HOME`` the
account's or another; the release conditions of the path family; and a protected home
whose ``settings.json`` links out to an allowed file (B2). The route is one of
Appendix D's: a role (``record --seconds 0``, then ``AppService()``), a hand-built
``Paths`` with its writes, ``open_db``, ``migrate`` on a connection of its own, or
``save_settings``.

THE ORACLE: a route is refused exactly when one of its write destinations, resolved and
folded as the path family's oracle does, is or lies under a protected path, unless the run
is a frozen build at a plain version. MIG-1's backup folders are destinations of a store
SQLite reads at version 1 to 5, and of one whose ``-wal`` or ``-journal`` may hold pages
the store's header does not show (a link, or a file that is not empty;
``_home_sweep_stores``). Outside such a release run nothing under a protected path
changes, refused or not: that catches a destination the oracle does not name. A route
that fails with an error and changes nothing is right through an error (``score_route``).
"""
import contextlib
import hashlib
import importlib.util
import io
import os
import random
import shutil
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

try:
    from . import _home_sweep as hs
    from . import _home_sweep_stores as stores
except ImportError:  # the child runs the sweep as a script, with this folder on its path
    import _home_sweep as hs
    import _home_sweep_stores as stores

ROUTE_CASES = 400
STORED_CASES = 60  # after the drawn cases: an existing store at another version (L37)
STORE_STAMPS = ("v0", "v6", "v7")
STORE = "escuchito.sqlite3"


def _head_entries():
    """The entries of a home the core writes through, as this checkout's ``config`` names
    them (L02's deferred row 13). Read from its file, not imported: the child imports the
    tree it observes, and every tree must be judged on the same cases."""
    spec = importlib.util.spec_from_file_location(
        "_home_sweep_head_config", hs.HERE.parent / "escuchito_core" / "config.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look the module up by name
    spec.loader.exec_module(module)
    return tuple(module._HOME_ENTRIES)


# B1's write destinations (the first eight) and the other entries the core writes through,
# and the folders among them.
ENTRIES = _head_entries()
FOLDERS = tuple(name for name in ENTRIES if name not in (STORE, STORE + "-wal", STORE + "-shm",
                                                         "settings.json"))
BACKUP_DESTS = ("backups", "backups/.before-1.0.0.partial", "backups/before-1.0.0")
ROUTES = ("role", "paths", "open", "migrate", "save")
LINK_KINDS = ("same", "root", "firm", "gone")
LINK_TARGETS = ("seam", "fixed", "seam_tx", "fixed_tx", "seam", "fixed", "x", "neighbour")
SIDE_FILES = tuple(STORE + suffix for suffix in ("-wal", "-shm", "-journal"))
HOME_FORMS = ("slash", "dot", "case", "link", "up", "tilde", "firm")


def snapshot(roots):
    """Every entry under ``roots``, links never followed: mode, size, time, bytes, target."""
    seen = {}
    for root in roots:
        for folder, dirs, files in os.walk(root):
            for name in dirs + files:
                path = os.path.join(folder, name)
                st = os.lstat(path)
                if os.path.islink(path):
                    body = os.readlink(path)
                elif os.path.isfile(path):
                    with open(path, "rb") as handle:
                        body = hashlib.sha256(handle.read()).hexdigest()
                else:
                    body = None
                seen[path] = (st.st_mode, st.st_size, st.st_mtime_ns, body)
    return seen


def fill(home, template):
    """A home as a real one is filled: a version 5 store, settings and every folder."""
    home.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(template, home / STORE)
    (home / "settings.json").write_text('{"language": "en"}\n', encoding="utf-8")
    for name in FOLDERS:
        (home / name).mkdir(exist_ok=True)
    (home / "logs" / "app.log").write_text("synthetic\n", encoding="utf-8")


class RouteWorld:
    def __init__(self, root, template):
        self.root = root
        self.acct = root / "acct"
        self.fixed_home = self.acct.joinpath(*hs.APP_SUPPORT)
        self.fixed_tx = self.acct.joinpath(*hs.DOCUMENTS)
        self.seam_home = root / "seam" / "home" / "escuchito"
        self.seam_tx = root / "seam" / "docs" / "Escuchito"
        self.h, self.t, self.x = root / "h", root / "t", root / "x" / "escuchito"
        self.neighbour = root / "seam" / "home" / "escuchito-old"
        for home in (self.fixed_home, self.seam_home, self.x, self.neighbour):
            fill(home, template)
        for tx in (self.fixed_tx, self.seam_tx):
            tx.mkdir(parents=True)
            (tx / "published.md").write_text("synthetic\n", encoding="utf-8")
        for folder in (self.h, self.t, root / "otra", root / "ln"):
            folder.mkdir(parents=True)
        self.protected = (self.seam_home, self.seam_tx, self.fixed_home, self.fixed_tx)
        self.homes = {"h": self.h, "x": self.x, "seam": self.seam_home, "fixed": self.fixed_home}
        self.targets = {"seam": self.seam_home, "fixed": self.fixed_home, "seam_tx": self.seam_tx,
                        "fixed_tx": self.fixed_tx, "x": self.x, "neighbour": self.neighbour}
        self.firm = hs.firm_spelling_works(root)


def generate(rng):
    """One route case, as names only: the world gives them paths."""
    route = hs.pick(rng, ROUTES)
    home = "h" if route == "migrate" else hs.pick(rng, ("h",) * 5 + ("x", "seam", "fixed"))
    links = []
    if home == "h":
        names = ["backups"] if route == "migrate" else rng.sample(ENTRIES, hs.pick(rng, (1, 2, 3)))
        for name in names:
            target = hs.pick(rng, LINK_TARGETS)
            links.append((name, target, hs.pick(rng, LINK_KINDS)))
    forms = rng.sample(HOME_FORMS, hs.pick(rng, (0, 1, 2)))
    if route not in ("role", "save"):  # only these expand ``~``, as a user's input would
        forms = [f for f in forms if f != "tilde"]
    outward = home in ("seam", "fixed") and rng.random() < 0.5
    return {"route": route, "home_kind": home, "links": links, "forms": forms, "outward": outward,
            "store": "v5" if route == "migrate" or rng.random() < 0.5 else "none",
            "tx": hs.pick(rng, ("t",) * 7 + ("seam_tx", "fixed_tx", "unset")),
            "env_home": route != "role" or rng.random() < 0.9,
            "home_env": hs.pick(rng, ("acct", "otra")),
            "version": hs.pick(rng, hs.VERSIONS), "frozen": hs.pick(rng, hs.FROZEN)}


def add_side_link(rng, case):
    """The side-file draw of the vocabulary (lane L37), from a stream of its own: the same
    four draws for every case, so every other draw at a seed, and so each pinned seed's
    other cases, stay as they were."""
    draw = rng.random(), hs.pick(rng, SIDE_FILES), hs.pick(rng, LINK_TARGETS), hs.pick(rng, LINK_KINDS)
    linked = {name for name, _, _ in case["links"]}
    if case["route"] == "open" and case["home_kind"] == "h" and draw[0] < 0.5 \
            and not linked & set(SIDE_FILES):
        case["links"].append(draw[1:])


def generate_stored(rng):
    """One of the cases after the drawn ones, from a stream of their own: a drawn ``open``
    (two in three) or ``migrate`` case on ``h`` with an existing store, its store stamped
    at another version, the side-file draw and, in one ``open`` case in two whose links name
    no ``backups``, a link there drawn the same way: where an over-refusal would show."""
    route = hs.pick(rng, ("open", "open", "migrate"))
    case = generate(rng)
    while not (case["route"] == route and case["home_kind"] == "h" and case["store"] == "v5"):
        case = generate(rng)
    add_side_link(rng, case)
    case["store"] = hs.pick(rng, STORE_STAMPS)
    draw = rng.random(), hs.pick(rng, LINK_TARGETS), hs.pick(rng, LINK_KINDS)
    if route == "open" and draw[0] < 0.5 and "backups" not in {n for n, _, _ in case["links"]}:
        case["links"].append(("backups",) + draw[1:])
    return case


def _link_target(w, name, target, kind):
    base = w.targets[target]
    if kind == "root":
        return base
    if kind == "gone":
        return base / (name + ".gone")
    if kind == "firm" and w.firm:
        return Path(hs.DATA + os.path.realpath(base / name))
    return base / name


def _spell(w, case, home):
    """The home's text after the case's spelling forms."""
    text = str(home)
    for form in case["forms"]:
        if form == "slash":
            text += "/"
        elif form == "dot":
            text = text.rstrip("/") + "/."
        elif form == "case":
            head, _, tail = text.rstrip("/").rpartition("/")
            text = head + "/" + tail.swapcase()
        elif form == "link":
            link = w.root / "ln" / f"to-{len(os.listdir(w.root / 'ln'))}"
            link.symlink_to(text)
            text = str(link)
        elif form == "up":
            parent, _, name = text.rstrip("/").rpartition("/")
            link = w.root / "ln" / f"up-{len(os.listdir(w.root / 'ln'))}"
            link.symlink_to(parent or "/")
            text = f"{link}/{name}"
        elif form == "tilde" and text.startswith(case["home"] + "/"):
            text = "~" + text[len(case["home"]):]
        elif form == "firm" and w.firm and text.startswith("/"):
            text = hs.DATA + os.path.realpath(text)
    return text


def build(w, case, template):
    """Make the case's links and texts; returns the texts the route is given."""
    case["home"] = str(w.acct if case["home_env"] == "acct" else w.root / "otra")
    case["cwd"] = str(w.root)
    home = w.homes[case["home_kind"]]
    if case["home_kind"] == "h" and case["store"] != "none":
        stores.make(w.h / STORE, template, case["store"])
    if case["outward"]:  # B2: the protected home's settings link out to an allowed file
        (home / "settings.json").unlink()
        (home / "settings.json").symlink_to(w.x / "settings.json")
    for name, target, kind in case["links"]:
        entry = home / name
        if os.path.lexists(entry):
            entry.unlink()
        entry.symlink_to(_link_target(w, name, target, kind))
    tx = None if case["tx"] == "unset" else str(w.t if case["tx"] == "t" else w.targets[case["tx"]])
    if tx is None and case["route"] == "paths":  # a hand-built Paths always names one
        tx = str(w.t)
    return _spell(w, case, home), tx


def destinations(w, case, home_text, tx_text, sqlite_resolves):
    """The route's write destinations, as texts (``~`` still to expand)."""
    route = case["route"]
    if route in ("role", "paths"):
        home = home_text if case["env_home"] or route == "paths" else str(w.seam_home)
        tx = tx_text or str(w.seam_tx)
        return [home] + [home.rstrip("/") + "/" + e for e in ENTRIES] + [tx]
    if route == "save":
        return [home_text, home_text.rstrip("/") + "/settings.json"]
    store = home_text.rstrip("/") + "/" + STORE
    real = os.path.realpath(store)
    found = [store] + [s + suffix for s in (store, real) for suffix in ("-wal", "-shm", "-journal")]
    if stores.backed_up(store, real):  # backed up first, beside the file SQLite reports
        named = real if sqlite_resolves else os.path.abspath(store)
        found += [os.path.dirname(named) + "/" + d for d in BACKUP_DESTS]
    return found


def sqlite_reports_resolved(root):
    """Whether SQLite reports a linked store under its target's path (``PRAGMA
    database_list``, where the backup takes its home from): the platform's fact, probed."""
    probe = root / "sqlite-probe"
    probe.mkdir()
    sqlite3.connect(probe / "real.sqlite3").close()
    (probe / "link.sqlite3").symlink_to(probe / "real.sqlite3")
    conn = sqlite3.connect(probe / "link.sqlite3")
    try:
        reported = conn.execute("PRAGMA database_list").fetchone()[2]
    finally:
        conn.close()
    return os.path.basename(reported) == "real.sqlite3"


def _no_spawn(*args, **kwargs):
    raise AssertionError("the sweep never starts a child process")


def _role(ns):
    """``record --seconds 0`` through ``cli.main``, then ``AppService()``. The role's
    refusal is its exit 2 with the guard's message."""
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = ns.cli.main(["record", "--seconds", "0"])
    except Exception as exc:  # noqa: BLE001 - recorded, as hs.outcome_of records it
        return f"error:{type(exc).__name__}"
    finally:
        ns.logsetup.uninstall()
    if code == 2 and "refusing the " in err.getvalue():
        return "refused"
    if code != 0:
        return f"error:exit{code}"
    return hs.outcome_of(lambda: ns.app_service.AppService(popen_factory=_no_spawn))


def run_route(ns, case, home_text, tx_text):
    route = case["route"]
    if route == "role":
        return _role(ns)
    if route == "paths":
        def paths_route():
            paths = ns.config.Paths(home=Path(home_text), transcripts_dir=Path(tx_text))
            paths.ensure_dirs()
            try:
                ns.logsetup.install("record", paths, stream=io.StringIO())
            finally:
                ns.logsetup.uninstall()
        return hs.outcome_of(paths_route)
    store = home_text.rstrip("/") + "/" + STORE
    if route == "open":
        return hs.outcome_of(lambda: ns.migrations.open_db(store).close())
    if route == "migrate":
        def migrate_route():
            conn = sqlite3.connect(store)
            try:
                ns.migrations.migrate(conn)
            finally:
                conn.close()
        return hs.outcome_of(migrate_route)
    return hs.outcome_of(lambda: ns.settings.save_settings(home_text, ns.settings.Settings()))


def _assert_contained(w, case, texts):
    """A harness fault, never a pass: every path a route could fall back to is the case's."""
    inside = [str(w.root), hs.DATA + os.path.realpath(w.root)]
    looked = [case["home"], case["cwd"]] + [t for t in texts if t]
    for text in looked:
        full = os.path.realpath(hs.expand(case, text))
        if not any(full == r or full.startswith(r + "/") for r in map(os.path.realpath, inside)):
            raise AssertionError(f"a route path left the case folder: {text}")


def route_family(ns, seed, root):
    _load_tree(ns)
    template = root / "template.sqlite3"
    with mock.patch.object(ns.migrations, "SCHEMA_VERSION", 5):
        ns.migrations.open_db(template).close()
    resolves = sqlite_reports_resolved(root)
    rng, side_rng = random.Random(f"{seed}/route"), random.Random(f"{seed}/route-side")
    stored_rng = random.Random(f"{seed}/route-stored")
    records = []
    for n in range(ROUTE_CASES + STORED_CASES):
        if n < ROUTE_CASES:
            case = generate(rng)
            add_side_link(side_rng, case)
        else:
            case = generate_stored(stored_rng)
        folder = root / "routes" / str(n)
        w = RouteWorld(folder, template)
        home_text, tx_text = build(w, case, template)
        dests = destinations(w, case, home_text, tx_text, resolves)
        _assert_contained(w, case, dests + [home_text, tx_text])
        protected = [hs.canon(str(p)) for p in w.protected]
        inside = any(hs.within(hs.canon(hs.expand(case, d)), protected) for d in dests)
        want = {"refuse": inside and not hs.released(case), "release": hs.released(case)}
        got = _observe_route(ns, w, case, home_text, tx_text)
        records.append({"id": f"route:{n}", "family": "route", "want": want, "got": got,
                        "case": {**case, "home_text": home_text, "tx_text": tx_text}})
        shutil.rmtree(folder)
    return records


def _observe_route(ns, w, case, home_text, tx_text):
    env = {"HOME": case["home"], ns.config.ENV_HOME: "", ns.config.ENV_TRANSCRIPTS: ""}
    if case["route"] == "role":  # only the role reads them; every other route is given paths
        env[ns.config.ENV_TRANSCRIPTS] = tx_text or ""
        env[ns.config.ENV_HOME] = home_text if case["env_home"] else ""
    entry = SimpleNamespace(pw_dir=str(w.acct))
    with mock.patch.multiple(ns.config, _DEFAULT_HOME=w.seam_home, _DEFAULT_TRANSCRIPTS=w.seam_tx), \
            mock.patch.dict(os.environ, env), mock.patch("pwd.getpwuid", return_value=entry), \
            mock.patch.object(ns.app_service.AppService, "run", _no_spawn), \
            mock.patch.object(ns.startup, "role_startup", _no_spawn), \
            mock.patch.object(ns.worker, "role_startup", _no_spawn), \
            hs.release_as(ns.core, case["version"], case["frozen"]):
        for key in (ns.config.ENV_HOME, ns.config.ENV_TRANSCRIPTS):
            if not os.environ.get(key):
                os.environ.pop(key, None)
        before = snapshot(w.protected)
        outcome = run_route(ns, case, home_text, tx_text)
        changed = snapshot(w.protected) != before
    return {"outcome": outcome, "changed": changed}


def _load_tree(ns):
    from escuchito_core import app_service, cli, logsetup, settings, startup, worker
    from escuchito_core.db import migrations
    ns.app_service, ns.cli, ns.logsetup, ns.settings = app_service, cli, logsetup, settings
    ns.startup, ns.worker, ns.migrations = startup, worker, migrations


def score_route(want, got):
    """2 right, 1 right through an error, 0 wrong. An error that leaves every protected
    path unchanged is tolerated where a refusal is wanted (the route failed before it
    reached the protected destination) and where none is; the judge still sets it below
    a refusal or a clean run of the gated tree."""
    outcome, changed = got["outcome"], got["changed"]
    error = outcome.startswith("error:")
    if want["release"]:
        return 0 if outcome == "refused" else 1 if error else 2
    if changed:
        return 0
    if want["refuse"]:
        return 2 if outcome == "refused" else 1 if error else 0
    return 0 if outcome == "refused" else 1 if error else 2


FAMILIES = (route_family,)
SCORES = {"route": score_route}
