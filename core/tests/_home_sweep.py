"""The differential sweep of PD-5's guard and MIG-1's backup (lane L02's done-check).

THE TREES. The sweep judges code trees, not this process: each tree (a folder holding
``escuchito_core``) is run in a child process of its own (``observe``), on the same cases,
so the head, ``main`` (which has no guard) and the last gated head are judged side by
side. ``tests.test_real_home_sweep`` runs the head alone in the suite; the done-check runs

    python -m tests._home_sweep --tree head=. --tree main=<main>/core --tree gated=<gated>/core

THE ORACLE, written apart from the code it judges:

* path family (the guard function): refused exactly when the path, resolved (``~`` from
  ``HOME``, relative to the working folder, links followed, the ``/System/Volumes/Data``
  firmlink spelling folded), equals or lies under a protected path (the injected defaults
  and the fixed real defaults under the account's ``pwd`` home), compared as folded text on
  a ``/`` boundary, unless the run is frozen and at a plain ``N.N.N`` version. A path in
  one of macOS's spellings that ``realpath`` keeps as written (``/.vol/<dev>/<ino>``,
  ``/.nofollow``, ``/.resolve/N``) is placed where the kernel names its deepest existing
  prefix (``F_GETPATH``), and a hard link of a protected home's file counts as inside it
  (lane L35, deferred row 10). Where the path exists the filesystem judges containment too
  (inode walk), so the folding is checked against APFS, not assumed.
* the families, each in a module of its own with its world and its cases: the path family
  in ``_home_sweep_paths``, the others in ``_home_sweep_routes``, ``_home_sweep_nested`` and
  ``_home_sweep_backup``.

THE JUDGE. A case fails when the head gets it wrong, or handles it worse than a baseline
tree: wrong where that tree is right, or (against the gated tree only) right through an
error where that tree is right without one. With no gated tree, right through an error
where a refusal is wanted fails too (lane L35, deferred row 12). ``main`` has no version 6
step, so an error the head meets in that step is not set against ``main``'s silence. A
case a row of ``DEFERRED - db-v6.md`` covers (``DEFERRED_ROWS``) is a known failure only
while the head's outcome is the one that row records; any other wrong outcome fails, and a
known one still fails when the head handles it worse than the gated tree. Every failure
prints its seed. Seeds: the pinned ones and one fresh one per run.
"""
import argparse
import fcntl
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
# 2794045729: route case 160, a link on the store's -shm beside a backups link (L37).
PINNED_SEEDS = (0, 1, 2, 20261119, 2794045729)
DATA = "/System/Volumes/Data"
PRE_RELEASES = ("1.0.0-dev", "2.0.0-dev", "1.0.0rc1", "1.0.0.dev0", "1.0.0+local")
ODD_VERSIONS = ("1.0.0\n", " 1.0.0", "v1.0.0", "1.0", "1.0.0.0", "١.٠.٠", "")
VERSIONS = ("1.0.0", "10.20.30") + PRE_RELEASES + ODD_VERSIONS
FROZEN = (None, True, False, "macosx_app")
# The fixed real defaults, relative to an account home, as path parts.
APP_SUPPORT = ("Library", "Application Support", "escuchito")
DOCUMENTS = ("Documents", "Escuchito")
# Deferred rows whose inputs the generator makes, each with the one head outcome it records
# (row 3's ``error:KeyError`` went with its fix in lane L35: a failed lookup now refuses).
DEFERRED_ROWS = {}
_MISSING = object()


# ---- the oracle's pieces -------------------------------------------------------------

def fold(text):
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", text).casefold())


_DATA_FOLDED = fold(DATA)


SPECIAL = ("/.vol/", "/.nofollow/", "/.resolve/")  # only at the very start, as written


def landing(text):
    """Where the filesystem takes ``text``, under the oracle's one convention: ``.`` and
    ``..`` collapse as text where no link is in the way (``realpath``'s rule). A special
    spelling is placed at the kernel's name for its deepest prefix that opens, the rest
    collapsed and placed again."""
    for _ in range(16):
        if not text.startswith(SPECIAL):
            text = os.path.realpath(text)
            if not text.startswith(SPECIAL):
                return text
        parts = text.split("/")
        for i in range(len(parts), 0, -1):
            try:
                fd = os.open("/".join(parts[:i]) or "/", os.O_RDONLY)
            except OSError:
                continue
            try:
                name = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0")[0].decode()
            finally:
                os.close(fd)
            break
        else:
            return text
        placed = os.path.normpath("/".join([name] + parts[i:]))
        if placed == text:
            return text  # nothing under the special spelling opens: it lands nowhere
        text = placed
    return text


def canon(text):
    """A path as the oracle compares it: links resolved, folded, firmlink spelling dropped."""
    folded = fold(landing(text))
    while folded == _DATA_FOLDED or folded.startswith(_DATA_FOLDED + "/"):
        folded = folded[len(_DATA_FOLDED):] or "/"
    return folded


def within(text, protected):
    """True when ``text`` (already through ``canon``) is or lies under a protected path."""
    return any(text == q or text.startswith(q.rstrip("/") + "/") for q in protected)


def plain(version):
    parts = version.split(".") if isinstance(version, str) else ()
    return len(parts) == 3 and all(p and set(p) <= set("0123456789") for p in parts)


def released(case):
    return bool(case["frozen"]) and plain(case["version"])


def expand(case, text):
    """``~`` from the case's ``HOME``, a relative path from its working folder."""
    if text == "~" or text.startswith("~/"):
        text = case["home"] + text[1:]
    if not text.startswith("/"):
        text = case["cwd"] + "/" + text
    return text


def firm_spelling_works(path):
    try:
        return os.path.samefile(DATA + os.path.realpath(path), path)
    except OSError:
        return False


def pick(rng, items):
    """One draw per pick whatever the length, so a seed repeats its choices under any
    scratch folder depth (``rng.choice`` would not)."""
    items = list(items)
    return items[int(rng.random() * len(items))]


@contextmanager
def release_as(core, version, frozen):
    """Patch the release conditions; ``frozen=None`` is a run from source."""
    old = getattr(sys, "frozen", _MISSING)
    with mock.patch.object(core, "__version__", version):
        try:
            if frozen is None:
                if old is not _MISSING:
                    del sys.frozen
            else:
                sys.frozen = frozen
            yield
        finally:
            if old is not _MISSING:
                sys.frozen = old
            elif hasattr(sys, "frozen"):
                del sys.frozen


def outcome_of(call):
    """Run ``call``: "ok", "refused" (the guard's own refusal) or "error:<type>"."""
    try:
        call()
        return "ok"
    except Exception as exc:  # noqa: BLE001 - every outcome is recorded, none hidden
        return "refused" if type(exc).__name__ == "RealHomeRefused" else f"error:{type(exc).__name__}"


# ---- the child: observe one tree -----------------------------------------------------

def observe(tree, seed, out):
    """Run every family of ``seed`` against the tree at ``tree`` and write the records."""
    sys.path[:0] = [str(Path(tree).resolve()), str(HERE)]
    import pwd

    import escuchito_core
    from escuchito_core import config
    try:
        from escuchito_core import real_home_guard as guard
    except ImportError:  # main: no guard at all
        guard = None
    modules = _family_modules()
    ns = SimpleNamespace(core=escuchito_core, config=config, guard=guard, pwd=pwd)
    with tempfile.TemporaryDirectory(prefix="home-sweep-") as tmp:
        root = Path(tmp)
        records = []
        for module in modules:
            for family in module.FAMILIES:
                records += family(ns, seed, root)
    Path(out).write_text(json.dumps(records), encoding="utf-8")


# ---- the parent: run the trees and judge ---------------------------------------------

FAMILY_MODULES = ("_home_sweep_paths", "_home_sweep_routes", "_home_sweep_nested", "_home_sweep_backup")


def _family_modules():
    """The other families' modules: package modules in the parent, top-level ones in the
    child (which runs this file as a script, with the tree first on its path)."""
    import importlib
    return [importlib.import_module(("." if __package__ else "") + name, __package__ or None)
            for name in FAMILY_MODULES]


def run_tree(name, tree, seed, workdir):
    out = Path(workdir) / f"{name}-{seed}.json"
    done = subprocess.run([sys.executable, "-I", str(Path(__file__).resolve()), "observe",
                           str(tree), str(seed), str(out)], capture_output=True, text=True,
                          timeout=3000, stdin=subprocess.DEVNULL)
    if done.returncode != 0:
        raise RuntimeError(f"observing {tree} at seed {seed} failed:\n{done.stderr[-4000:]}")
    return {r["id"]: r for r in json.loads(out.read_text(encoding="utf-8"))}


def score(record):
    for module in _family_modules():
        if record["family"] in module.SCORES:
            return module.SCORES[record["family"]](record["want"], record["got"])
    raise KeyError(record["family"])


def judge(seed, by_tree, head="head", gated="gated"):
    """Failures of the head at one seed (wrong, or worse than a baseline tree), and each
    tree's wrong cases by family, with the head's known (deferred) ones under "known"."""
    failures, counts = [], {name: {} for name in by_tree}
    ids = by_tree[head].keys()
    for name, records in by_tree.items():
        if records.keys() != ids:
            failures.append(f"seed={seed} tree {name} produced other cases than {head}")
    for cid in ids:
        mine = by_tree[head][cid]
        wants = {json.dumps(r[cid]["want"], sort_keys=True) for r in by_tree.values() if cid in r}
        if len(wants) > 1:
            failures.append(f"seed={seed} case={cid} the oracle differs between trees")
            continue
        scores = {name: score(r[cid]) for name, r in by_tree.items() if cid in r}
        family = mine["family"]
        for name, s in scores.items():
            counts[name][family] = counts[name].get(family, 0) + (s == 0)
        row = mine["want"].get("row")
        known = row is not None and scores[head] == 0 and mine["got"] == DEFERRED_ROWS.get(row)
        counts[head]["known"] = counts[head].get("known", 0) + known
        if known:
            worse = gated in scores and scores[head] < scores[gated]
        elif gated not in scores and scores[head] == 1 and mine["want"].get("refuse"):
            worse = True  # right only through an error, and no gated tree to set it against
        else:
            worse = scores[head] == 0 or any(
                scores[head] < s if name == gated else scores[head] == 0 < s
                for name, s in scores.items())
        if worse:
            failures.append(f"seed={seed} case={cid} head={mine['got']!r} want={mine['want']!r} "
                            f"trees={ {n: by_tree[n][cid]['got'] for n in scores} } "
                            f"case={mine['case']!r}")
    return failures, counts


def sweep(trees, seeds, log=sys.stderr):
    """Observe every tree at every seed (trees in parallel) and judge. Returns failures."""
    failures = []
    with tempfile.TemporaryDirectory(prefix="home-sweep-out-") as workdir:
        for seed in seeds:
            with ThreadPoolExecutor(len(trees)) as pool:
                futures = {name: pool.submit(run_tree, name, path, seed, workdir)
                           for name, path in trees.items()}
                by_tree = {name: f.result() for name, f in futures.items()}
            found, counts = judge(seed, by_tree, head=next(iter(trees)))
            failures += found
            wrong = " ".join(f"{n}_wrong=" + "/".join(f"{f}:{k}" for f, k in c.items())
                             for n, c in counts.items())
            families = {}
            for r in by_tree[next(iter(trees))].values():
                families[r["family"]] = families.get(r["family"], 0) + 1
            print(f"home sweep seed={seed} cases={families} {wrong} failures={len(found)}", file=log)
    for line in failures[:60]:
        print(line, file=log)
    return failures


def seeds_for_run():
    return PINNED_SEEDS + (random.SystemRandom().randrange(2 ** 32),)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m tests._home_sweep")
    sub = parser.add_subparsers(dest="cmd")
    obs = sub.add_parser("observe")
    obs.add_argument("tree")
    obs.add_argument("seed")
    obs.add_argument("out")
    parser.add_argument("--tree", action="append", default=[], metavar="NAME=CORE_DIR",
                        help="the first is the head; name a baseline 'gated' for deferred rows")
    parser.add_argument("--seed", action="append", type=int, default=[])
    args = parser.parse_args(argv)
    if args.cmd == "observe":
        observe(args.tree, args.seed, args.out)
        return 0
    trees = dict(t.split("=", 1) for t in args.tree) or {"head": str(HERE.parent)}
    seeds = tuple(args.seed) or seeds_for_run()
    print(f"home sweep trees={trees} seeds={seeds}", file=sys.stderr)
    failures = sweep({n: Path(p).resolve() for n, p in trees.items()}, seeds)
    print(f"home sweep {'FAILED' if failures else 'OK'}: {len(failures)} failure(s); seeds {seeds}",
          file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
