"""The nested-link family of the real-home sweep (``tests._home_sweep``): B7 of lane L02's
re-gate 1. The route family's world and generator (``_home_sweep_routes``), with links one
level inside the allowed home's ``locks/`` and ``logs/`` added, and the routes that write
there.

THE VOCABULARY, the route family's (entry links, home spellings, transcripts folder,
``HOME``, release conditions) plus, one to three at a time: a link at a role's lock name
(``supervisor.lock``, ``worker.lock``, ``app.lock``), a role's log name (``app``,
``supervisor``, ``worker``, ``record``, ``claim``) or an unknown name, inside ``locks/`` or
``logs/``, to a protected home's store, its ``-wal``, its ``settings.json`` or a missing name
there, or to an allowed file (another home's store or settings, or a missing name there);
the link's text absolute, relative, in the firmlink spelling or through a second link; and,
sometimes, a regular file at another of those names. A folder that the route family's
vocabulary links at the entry level holds no nested link. So that the nested links decide
most cases, four in five use the allowed home with only its entry links to allowed targets;
the rest keep the route family's whole draw.

THE ROUTES, each a write of the core's into ``locks/`` or ``logs/``: ``record --seconds 0``
then ``AppService()`` (the route family's role route; ``logsetup`` opens ``logs/record.log``);
a hand-built ``Paths`` with ``ensure_dirs`` and ``logsetup.install``; the real
``startup.role_startup`` of the supervisor or the worker on the paths ``load`` gives, which
takes the role's lock through ``runtime.single_instance_lock`` and opens the store; and
``AppService()``, its ``run`` as far as the app lock (the step after it raises), then
``_start_child`` of the worker or the supervisor, whose stand-in child writes a line to the
log it is given and starts nothing.

THE ORACLE is the route family's, with every entry one level inside the resolved home's
``locks/`` and ``logs/`` among the destinations, whatever its name: PD-5 as ruled for B7
checks each of them. A route is refused exactly when a destination, resolved and folded, is
or lies under a protected path, unless the run is a frozen build at a plain version; outside
such a run nothing under a protected path changes, refused or not.
"""
import os
import random
import shutil
from types import SimpleNamespace
from unittest import mock

try:
    from . import _home_sweep as hs
    from . import _home_sweep_routes as rt
except ImportError:  # the child runs the sweep as a script, with this folder on its path
    import _home_sweep as hs
    import _home_sweep_routes as rt

NESTED_CASES = 160
NAMES = {"locks": ("supervisor.lock", "worker.lock", "app.lock", "zz.lock"),
         "logs": ("app.log", "supervisor.log", "worker.log", "record.log", "claim.log",
                  "notes.txt")}
TARGETS = [[home, name] for home in ("seam", "fixed")
           for name in (rt.STORE, rt.STORE + "-wal", "settings.json", "gone")]
TARGETS += [["x", rt.STORE], ["x", "settings.json"], ["neighbour", rt.STORE], ["x", "gone"]]
TEXTS = ("plain", "relative", "firm", "chain")
ENV_ROUTES = ("role", "startup", "service")  # the routes that read their paths from ``load``


class _Stop(Exception):
    """Raised by the step after the app lock, so ``run`` goes no further."""


def generate(rng):
    """A route-family case of a route that builds ``Paths`` from the environment (redrawn
    among the routes that write into ``locks/`` or ``logs/``) or by hand, with its nested
    links."""
    case = rt.generate(rng)
    while case["route"] not in ("role", "paths"):
        case = rt.generate(rng)
    if case["route"] == "role":
        case["route"] = hs.pick(rng, ENV_ROUTES)
    if rng.random() < 0.8:  # the nested links decide: the allowed home, entry links out only
        case.update(home_kind="h", outward=False,
                    links=[link for link in case["links"] if link[1] in ("x", "neighbour")])
    case["role"] = hs.pick(rng, ("supervisor", "worker"))
    linked = {name for name, _, _ in case["links"]}
    free = [f for f in NAMES if f not in linked] if case["home_kind"] == "h" else []
    slots = [[folder, name] for folder in free for name in NAMES[folder]]
    chosen = rng.sample(slots, min(len(slots), hs.pick(rng, (1, 2, 3)) + 1)) if slots else []
    case["nested"] = [slot + [hs.pick(rng, TARGETS), hs.pick(rng, TEXTS)] for slot in chosen[:-1]]
    case["regular"] = chosen[-1] if chosen and rng.random() < 0.4 else None
    return case


def _link(w, entry, target, text):
    if text == "relative":
        entry.symlink_to(os.path.relpath(target, entry.parent))
    elif text == "firm" and w.firm:
        entry.symlink_to(hs.DATA + os.path.realpath(target))
    elif text == "chain":
        hop = w.root / "ln" / f"hop-{len(os.listdir(w.root / 'ln'))}"
        hop.symlink_to(target)
        entry.symlink_to(hop)
    else:
        entry.symlink_to(target)


def build(w, case, template):
    home_text, tx_text = rt.build(w, case, template)
    for folder, name, (owner, file), text in case["nested"]:
        (w.h / folder).mkdir(exist_ok=True)
        target = w.targets[owner] / (name + ".gone" if file == "gone" else file)
        if file.endswith("-wal") and not target.exists():
            target.write_bytes(b"synthetic wal\n")
        _link(w, w.h / folder / name, target, text)
    if case["regular"]:
        folder, name = case["regular"]
        (w.h / folder).mkdir(exist_ok=True)
        (w.h / folder / name).write_text("4242\n", encoding="utf-8")
    return home_text, tx_text


def destinations(w, case, home_text, tx_text):
    """The route family's destinations for a role, and each entry inside ``locks/`` and
    ``logs/`` of the home the route resolves."""
    home = home_text if case["env_home"] or case["route"] == "paths" else str(w.seam_home)
    found = [home] + [home.rstrip("/") + "/" + e for e in rt.ENTRIES] + [tx_text or str(w.seam_tx)]
    for folder in NAMES:
        inside = hs.expand(case, home.rstrip("/") + "/" + folder)
        if os.path.isdir(inside):
            found += [home.rstrip("/") + f"/{folder}/{name}" for name in os.listdir(inside)]
    return found


def _child_writes(argv, *, stderr, **kwargs):
    stderr.write("synthetic child line\n")
    stderr.flush()
    return SimpleNamespace(poll=lambda: None, pid=0)


def run_route(ns, case, home_text, tx_text):
    if case["route"] in ("role", "paths"):
        return rt.run_route(ns, case, home_text, tx_text)
    if case["route"] == "startup":
        def startup_route():
            with ns.startup.role_startup(case["role"], ns.config.load()):
                pass
        return hs.outcome_of(startup_route)

    def service_route():
        service = ns.app_service.AppService(popen_factory=_child_writes)
        with mock.patch.object(service, "_register", side_effect=_Stop):
            try:
                service.run(None)
            except _Stop:
                pass
        service._spawn_child(case["role"])
    return hs.outcome_of(service_route)


def _observe(ns, w, case, home_text, tx_text):
    env = {"HOME": case["home"], ns.config.ENV_HOME: "", ns.config.ENV_TRANSCRIPTS: ""}
    if case["route"] != "paths":
        env[ns.config.ENV_TRANSCRIPTS] = tx_text or ""
        env[ns.config.ENV_HOME] = home_text if case["env_home"] else ""
    entry = SimpleNamespace(pw_dir=str(w.acct))
    with mock.patch.multiple(ns.config, _DEFAULT_HOME=w.seam_home, _DEFAULT_TRANSCRIPTS=w.seam_tx), \
            mock.patch.dict(os.environ, env), mock.patch("pwd.getpwuid", return_value=entry), \
            mock.patch.object(ns.worker, "role_startup", rt._no_spawn), \
            hs.release_as(ns.core, case["version"], case["frozen"]):
        for key in (ns.config.ENV_HOME, ns.config.ENV_TRANSCRIPTS):
            if not os.environ.get(key):
                os.environ.pop(key, None)
        before = rt.snapshot(w.protected)
        outcome = run_route(ns, case, home_text, tx_text)
        changed = rt.snapshot(w.protected) != before
    return {"outcome": outcome, "changed": changed}


def nested_family(ns, seed, root):
    rt._load_tree(ns)
    template = root / "nested-template.sqlite3"
    with mock.patch.object(ns.migrations, "SCHEMA_VERSION", 5):
        ns.migrations.open_db(template).close()
    rng = random.Random(f"{seed}/nested")
    records = []
    for n in range(NESTED_CASES):
        case = generate(rng)
        folder = root / "nested" / str(n)
        w = rt.RouteWorld(folder, template)
        home_text, tx_text = build(w, case, template)
        dests = destinations(w, case, home_text, tx_text)
        rt._assert_contained(w, case, dests + [home_text, tx_text])
        protected = [hs.canon(str(p)) for p in w.protected]
        inside = any(hs.within(hs.canon(hs.expand(case, d)), protected) for d in dests)
        want = {"refuse": inside and not hs.released(case), "release": hs.released(case)}
        got = _observe(ns, w, case, home_text, tx_text)
        records.append({"id": f"nested:{n}", "family": "nested", "want": want, "got": got,
                        "case": {**case, "home_text": home_text, "tx_text": tx_text}})
        shutil.rmtree(folder)
    return records


FAMILIES = (nested_family,)
SCORES = {"nested": rt.score_route}
